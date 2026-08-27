"""发送端状态机：QTimer tick 驱动，全程在主线程（无锁）。"""

from __future__ import annotations

import base64
import time
from dataclasses import dataclass
from enum import Enum, auto
from typing import Callable, Optional

from .clipboard import ClipboardBackend, write_with_retry
from .common import (
    DEFAULT_CHUNK_SIZE,
    make_block,
    new_session_id,
    pack_payload,
    parse_ack,
    split_b64,
)


class SendPhase(Enum):
    IDLE = auto()
    SENDING = auto()
    WAIT_ACK = auto()
    DONE = auto()
    FAILED = auto()
    CANCELLED = auto()


@dataclass
class SendEvent:
    name: str  # started | block_sent | retry | ack_received | done | failed | cancelled
    sid: str = ""
    seq: int = 0
    total: int = 0
    retries: int = 0
    message: str = ""
    filename: str = ""


class SenderStateMachine:
    """发送状态机。

    SENDING   → 写当前块，进入 WAIT_ACK（记下 deadline）
    WAIT_ACK  → 读到 [ACK:sid:当前seq] → 下一块（SENDING）或完成（DONE）
                deadline 超时 → 重发当前块（SENDING），超过 max_retries → FAILED
    """

    def __init__(
        self,
        backend: ClipboardBackend,
        data: bytes,
        filename: str,
        rule_id: int = 1,
        chunk_size: int = DEFAULT_CHUNK_SIZE,
        sid: Optional[str] = None,
        start_seq: int = 1,
        password: Optional[str] = None,
        ack_timeout: float = 5.0,
        max_retries: int = 3,
        write_retries: int = 3,
        write_retry_delay: float = 0.5,
        restore_clipboard: bool = True,
        on_event: Optional[Callable[[SendEvent], None]] = None,
    ) -> None:
        self.backend = backend
        self.rule_id = rule_id
        self.chunk_size = chunk_size
        self.ack_timeout = ack_timeout
        self.max_retries = max_retries
        self.write_retries = write_retries
        self.write_retry_delay = write_retry_delay
        self.restore_clipboard = restore_clipboard
        self.on_event = on_event
        self.filename = filename

        packed = pack_payload(filename, data, rule_id, password)
        self._b64 = base64.b64encode(packed).decode("ascii")
        self._blocks = split_b64(self._b64, chunk_size)
        self.total = len(self._blocks)

        self.sid = sid or new_session_id()
        if not 1 <= start_seq <= self.total:
            raise ValueError(f"start_seq 越界: {start_seq}")
        self._cur = start_seq - 1  # 0-based 下一块下标
        self._retries = 0
        self._deadline = 0.0
        self._original = ""
        self._state = SendPhase.IDLE
        self._finished = False

    # ── 对外 ──────────────────────────────────────────────────────────

    @property
    def state(self) -> SendPhase:
        return self._state

    @property
    def is_active(self) -> bool:
        return self._state in (SendPhase.SENDING, SendPhase.WAIT_ACK)

    def start(self) -> None:
        if self._state is not SendPhase.IDLE:
            raise RuntimeError("状态机已启动")
        self._original = self.backend.text()  # 备份，结束恢复
        self._state = SendPhase.SENDING
        self._emit("started", seq=self._cur + 1)

    def tick(self) -> None:
        if self._finished:
            return
        if self._state is SendPhase.SENDING:
            self._write_block()
            if self._state is SendPhase.WAIT_ACK:
                self._deadline = time.monotonic() + self.ack_timeout
        elif self._state is SendPhase.WAIT_ACK:
            ack = parse_ack(self.backend.text())
            if ack is not None and ack[0] == self.sid and ack[1] == self._cur + 1:
                self._emit("ack_received", seq=self._cur + 1)
                self._cur += 1
                if self._cur >= self.total:
                    self._finish(SendPhase.DONE, "全部块已确认")
                else:
                    self._state = SendPhase.SENDING
            elif time.monotonic() >= self._deadline:
                self._retries += 1
                if self._retries > self.max_retries:
                    self._finish(SendPhase.FAILED, f"第 {self._cur + 1} 块 ACK 超时（重试 {self.max_retries} 次仍失败）")
                else:
                    self._state = SendPhase.SENDING  # 重发当前块，接收端去重后重发 ACK
                    self._emit("retry", seq=self._cur + 1, retries=self._retries)

    def cancel(self) -> None:
        self._finish(SendPhase.CANCELLED, "用户取消")

    # ── 内部 ──────────────────────────────────────────────────────────

    def _write_block(self) -> None:
        block_text = make_block(self.sid, self._cur + 1, self.total, self._blocks[self._cur])
        try:
            write_with_retry(self.backend, block_text,
                             self.write_retries, self.write_retry_delay)
        except Exception as exc:  # noqa: BLE001
            self._finish(SendPhase.FAILED, f"剪贴板写入失败: {exc}")
            return
        self._state = SendPhase.WAIT_ACK
        self._emit("block_sent", seq=self._cur + 1)

    def _finish(self, phase: SendPhase, message: str) -> None:
        if self._finished:
            return
        self._state = phase
        self._finished = True
        if self.restore_clipboard and self._original is not None:
            try:
                self.backend.set_text(self._original)  # 剪贴板礼仪：恢复用户原文
            except Exception:  # noqa: BLE001
                pass
        self._emit(phase.name.lower(), total=self.total, message=message)

    def _emit(self, name: str, seq: int = 0, total: int = 0, retries: int = 0, message: str = "") -> None:
        if self.on_event is not None:
            self.on_event(SendEvent(
                name=name, sid=self.sid, seq=seq, total=total or self.total,
                retries=retries, message=message, filename=self.filename,
            ))