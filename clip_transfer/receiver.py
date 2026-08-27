"""接收端状态机：由剪贴板变化事件驱动（dataChanged 信号 + 轮询兜底，均在主线程）。"""

from __future__ import annotations

import base64
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from .clipboard import ClipboardBackend, write_with_retry
from .common import (
    AES_RULE_ID,
    make_ack,
    parse_block,
    parse_retry,
    peel_filename,
    peel_rule_id,
    unique_path,
    unpack_payload,
)
from .storage import ReceiveSession, ReceiveStorage


@dataclass
class ReceiveEvent:
    name: str  # block_received | received | corrupt | error
    sid: str = ""
    seq: int = 0
    total: int = 0
    filename: str = ""
    size: int = 0
    path: str = ""
    message: str = ""


class ReceiverStateMachine:
    """接收状态机（事件驱动，无循环）。

    on_clipboard_changed 处理流程：
    文本去抖 → 解析块 → 自干扰过滤 → 去重（重发 ACK）→ 缓存+落盘+ACK → 收齐则组装还原。
    """

    def __init__(
        self,
        backend: ClipboardBackend,
        storage: ReceiveStorage,
        output_dir: str | Path = "received",
        local_sender_sids: Optional[Callable[[], set[str]]] = None,
        write_retries: int = 3,
        write_retry_delay: float = 0.5,
        password: Optional[str] = None,
        on_event: Optional[Callable[[ReceiveEvent], None]] = None,
    ) -> None:
        self.backend = backend
        self.storage = storage
        self.output_dir = Path(output_dir)
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.local_sender_sids = local_sender_sids or (lambda: set())
        self.write_retries = write_retries
        self.write_retry_delay = write_retry_delay
        self.on_event = on_event
        self._password = password or None
        self._pending: dict[str, tuple[ReceiveSession, Path | None]] = {}  # AES 会话等口令重试（含已保存的密文文件）
        self._last_text: Optional[str] = None  # 非协议文本去抖（信号+轮询会重复触发）
        self.restore_mode = "auto"  # auto=收齐即解密；manual=只保存密文文件，解密交给用户
        # 启动恢复：上次已收齐但未还原（如 AES 等口令）的会话放入待重试
        for session in self.storage.scan_sessions():
            if session.is_complete():
                self._pending[session.sid] = (session, None)
        if self._password:
            self._retry_pending()

    # ── 对外 ──────────────────────────────────────────────────────────

    @property
    def password(self) -> Optional[str]:
        return self._password

    @password.setter
    def password(self, value: Optional[str]) -> None:
        """运行时更新解密口令；若有等待口令的 AES 会话，立即重试解密。"""
        new = (value or "").strip() or None
        if new != self._password:
            self._password = new
            if new:
                self._retry_pending()

    def on_clipboard_changed(self) -> None:
        text = self.backend.text()
        block = parse_block(text)
        if block is not None:
            # 块文本不做内容级去抖：发送端超时重发的是相同内容，
            # 必须走 _process_block 的“已缓存→重新 ACK”分支才能自愈。
            self._process_block(block)
            return
        if text == self._last_text:
            return
        self._last_text = text
        retry = parse_retry(text)
        if retry is not None:
            self._process_retry(*retry)

    # ── 内部 ──────────────────────────────────────────────────────────

    def _process_block(self, block) -> None:
        # 自干扰过滤：本机正在发送的会话，忽略（ACK 只允许来自远端）
        if block.sid in self.local_sender_sids():
            return
        session = self.storage.load(block.sid)
        if session is None:
            session = ReceiveSession(
                sid=block.sid, total=block.total, rule_id=0, filename="",
                size=0, created_at=time.time(), updated_at=time.time(),
            )
        # 重复块：不缓存，仅重发 ACK（超时重发自愈的关键）；若收齐则顺手重新组装（覆盖重启/等口令场景）
        if block.seq in session.blocks:
            self._ack(block.sid, block.seq)
            if session.is_complete():
                self._assemble(session)
            return
        session.blocks[block.seq] = block.data
        session.total = block.total
        self.storage.save(session)
        self._ack(block.sid, block.seq)
        self._emit("block_received", sid=block.sid, seq=block.seq, total=block.total)
        if session.is_complete():
            self._assemble(session)

    def _process_retry(self, sid: str, seq: int) -> None:
        session = self.storage.load(sid)
        if session is not None and seq in session.blocks:
            self._ack(sid, seq)

    def _ack(self, sid: str, seq: int) -> None:
        try:
            write_with_retry(self.backend, make_ack(sid, seq),
                             self.write_retries, self.write_retry_delay)
        except Exception as exc:  # noqa: BLE001
            self._emit("error", sid=sid, seq=seq, message=f"ACK 写入失败: {exc}")

    def _assemble(self, session: ReceiveSession) -> None:
        """收齐后的统一出口：AES 走密文落盘 + 自动/手动决策；非 AES 直接还原。"""
        try:
            b64 = "".join(session.blocks[i] for i in range(1, session.total + 1))
            packed = base64.b64decode(b64)
        except Exception as exc:  # noqa: BLE001
            self._emit("corrupt", sid=session.sid, total=session.total,
                       message=f"数据组装失败: {exc}")
            return  # 保留状态文件，等待重传覆盖
        if peel_rule_id(packed) == AES_RULE_ID:
            self._handle_aes_session(session, packed)
            return
        try:
            filename, _, data = unpack_payload(packed, password=self._password)
        except ValueError as exc:
            self._emit("corrupt", sid=session.sid, total=session.total,
                       message=f"数据损坏: {exc}")
            return
        out = self._write_output(session, filename, data)
        self._emit("received", sid=session.sid, total=session.total,
                   filename=filename, size=len(data), path=str(out))

    def _handle_aes_session(self, session: ReceiveSession, packed: bytes) -> None:
        """AES 会话：先落密文文件（任何失败路径都保证有完整密文），再按模式决策。"""
        existing = self._pending.get(session.sid)
        enc_path = existing[1] if existing and existing[1] else self._save_encrypted(session, packed)
        filename = peel_filename(packed)
        if self.restore_mode == "manual":
            # 手动：只收密文，解密交给用户（拖入/双击）
            self.storage.delete(session.sid)
            self._pending.pop(session.sid, None)
            self._emit("received_enc", sid=session.sid, total=session.total,
                       filename=f"{filename}.enc", size=len(packed), path=str(enc_path))
            return
        # 自动模式
        if not self._password:
            self._emit("corrupt", sid=session.sid, total=session.total,
                       path=str(enc_path),
                       message="这是一份 AES 加密传输：已保存加密文件。填写解密口令会自动还原，或把 .enc 文件拖入本页解密。")
            self._pending[session.sid] = (session, enc_path)
            return
        try:
            dec_filename, _, data = unpack_payload(packed, password=self._password)
        except ValueError:
            self._emit("corrupt", sid=session.sid, total=session.total,
                       path=str(enc_path),
                       message="口令错误或数据被篡改：已保存加密文件。可在口令栏更正后自动还原，或把 .enc 文件拖入本页解密。")
            self._pending[session.sid] = (session, enc_path)
            return
        out = self._write_output(session, dec_filename, data, drop_enc=enc_path)
        self._emit("received", sid=session.sid, total=session.total,
                   filename=dec_filename, size=len(data), path=str(out))

    def _save_encrypted(self, session: ReceiveSession, packed: bytes) -> Path:
        """密文文件 = pack 原始字节（头部自带文件名/规则/大小），保存为 <原名>.enc。
        重启恢复等重复保存场景：同名且内容一致时复用路径（避免孤儿副本）。"""
        filename = peel_filename(packed) or f"会话{session.sid}"
        cand = self.output_dir / f"{filename}.enc"
        if cand.exists():
            try:
                if cand.read_bytes() == packed:
                    return cand
            except OSError:
                pass
        enc = unique_path(cand)
        enc.write_bytes(packed)
        return enc

    def _write_output(self, session: ReceiveSession, filename: str, data: bytes,
                      drop_enc: Path | None = None) -> Path:
        """写还原文件 + 清理会话状态；auto 成功时顺手删除同名的 .enc 密文。"""
        out = unique_path(self.output_dir / filename)
        out.write_bytes(data)
        self.storage.delete(session.sid)
        self._pending.pop(session.sid, None)
        if drop_enc is not None:
            drop_enc.unlink(missing_ok=True)
        return out

    def _retry_pending(self) -> None:
        """口令更新后，重试所有等待解密的 AES 会话（成功会删密文并发出 received）。"""
        for sid in list(self._pending):
            self._assemble(self._pending[sid][0])

    def _emit(self, name: str, **kw) -> None:
        if self.on_event is not None:
            self.on_event(ReceiveEvent(name=name, **kw))