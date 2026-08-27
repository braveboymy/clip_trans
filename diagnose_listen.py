"""诊断脚本：本机剪贴板抓包 + 完整接收服务（复用 clipboard.py 的 Win32 直读）。

用法：uv run python diagnose_listen.py
- 轮询剪贴板，打印每次内容变化：长度、格式识别、内容前 60 字符
- 识别到数据块 [sid/seq/total]... → 缓存 + 自动回 ACK（模拟接收端）
- 收齐 → 还原文件到 received_diag/
- 每块原始内容存档到 diag_chunks/<sid>_<seq>.txt（用于分析是否被截断）
"""

from __future__ import annotations

import base64
import hashlib
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from clip_transfer.clipboard import win32_read_text, win32_write_text  # noqa: E402

if sys.stdout.encoding and sys.stdout.encoding.lower() != "utf-8":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

POLL_INTERVAL = 0.3

BLOCK_RE = re.compile(r"^\[([0-9a-fA-F]{8})/(\d+)/(\d+)\](.*)$", re.DOTALL)
ACK_RE = re.compile(r"^\[ACK:([0-9a-fA-F]{8}):(\d+)\]$")
RETRY_RE = re.compile(r"^\[RETRY:([0-9a-fA-F]{8}):(\d+)\]$")


def line(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


class DiagReceiver:
    def __init__(self) -> None:
        self.chunks_dir = Path("diag_chunks")
        self.out_dir = Path("received_diag")
        self.chunks_dir.mkdir(exist_ok=True)
        self.out_dir.mkdir(exist_ok=True)
        self.sessions: dict[str, dict] = {}
        self.last_text: str | None = None

    def handle(self, text: str) -> None:
        m = BLOCK_RE.match(text.strip())
        if m:
            sid, seq, total, data = m.group(1).lower(), int(m.group(2)), int(m.group(3)), m.group(4)
            line(f"BLOCK  sid={sid} {seq}/{total} len={len(text)} chars, base64={len(data)}, "
                 f"prefix={text[:60]!r}")
            (self.chunks_dir / f"{sid}_{seq}.txt").write_text(text, encoding="utf-8")
            self._on_block(sid, seq, total, data)
            return
        a = ACK_RE.match(text.strip())
        if a:
            line(f"ACK    sid={a.group(1).lower()} seq={a.group(2)} len={len(text)}")
            return
        r = RETRY_RE.match(text.strip())
        if r:
            line(f"RETRY  sid={r.group(1).lower()} seq={r.group(2)}")
            return
        if text:
            line(f"OTHER  len={len(text)} prefix={text[:60]!r}")

    def _on_block(self, sid: str, seq: int, total: int, data: str) -> None:
        sess = self.sessions.setdefault(sid, {"total": total, "blocks": {}})
        sess["total"] = total
        if seq in sess["blocks"]:
            line(f"  -> 重复块 {seq}，仅重发 ACK")
        sess["blocks"][seq] = data
        for attempt in range(3):
            try:
                win32_write_text(f"[ACK:{sid}:{seq}]")
                line(f"  -> ACK 已写入剪贴板 [ACK:{sid}:{seq}] (attempt {attempt + 1})")
                break
            except OSError:
                time.sleep(0.5)
        else:
            line("  -> !! ACK 写入失败 3 次（剪贴板被占用？）")
        if len(sess["blocks"]) >= total:
            self._assemble(sid, sess)

    def _assemble(self, sid: str, sess: dict) -> None:
        b64 = "".join(sess["blocks"][i] for i in range(1, sess["total"] + 1))
        line(f"COMPLETE sid={sid} 全部 {sess['total']} 块收齐，base64 总长 {len(b64)}")
        try:
            packed = base64.b64decode(b64)
            if packed[:4] != b"AC1F":
                line(f"  -> !! 魔数错误，头部={packed[:16]!r}")
                return
            fn_len = int.from_bytes(packed[6:8], "big")
            filename = packed[8 : 8 + fn_len].decode("utf-8", errors="replace")
            out = self.out_dir / filename
            out.write_bytes(packed[8 + fn_len + 8 :])
            sha = hashlib.sha256(packed).hexdigest()[:12]
            line(f"RESULT 已还原: {out} ({out.stat().st_size} 字节, sha256={sha})")
        except Exception as exc:  # noqa: BLE001
            line(f"  -> !! 还原失败: {exc}")

    def run(self) -> None:
        line(f"=== 诊断监听启动: 轮询 {POLL_INTERVAL}s，本机剪贴板直读 ===")
        line(f"=== 输出目录: {self.out_dir.resolve()}，块存档: {self.chunks_dir.resolve()} ===")
        while True:
            text = win32_read_text()
            if text != self.last_text:
                self.last_text = text
                self.handle(text)
            time.sleep(POLL_INTERVAL)


if __name__ == "__main__":
    DiagReceiver().run()