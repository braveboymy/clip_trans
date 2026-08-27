"""断点续传：会话状态持久化（JSON 落盘）与清理。"""

from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path


@dataclass
class ReceiveSession:
    """接收端一个会话（按 sid 隔离）的已收块缓存。"""

    sid: str
    total: int
    rule_id: int
    filename: str
    size: int
    blocks: dict[int, str] = field(default_factory=dict)  # seq -> base64 片段
    created_at: float = 0.0
    updated_at: float = 0.0

    def received_count(self) -> int:
        return len(self.blocks)

    def is_complete(self) -> bool:
        return len(self.blocks) >= self.total


@dataclass
class SendState:
    """发送端续传点：文件/规则/已发到的下一块序号。"""

    sid: str
    file_path: str
    rule_id: int
    chunk_size: int
    next_seq: int
    total: int
    created_at: float = 0.0


class ReceiveStorage:
    """state/receive_<sid>.json：每收一块即落盘，重启后自动续收。"""

    def __init__(self, state_dir: str | Path = "state") -> None:
        self.state_dir = Path(state_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True)

    def _path_for(self, sid: str) -> Path:
        return self.state_dir / f"receive_{sid}.json"

    def load(self, sid: str) -> ReceiveSession | None:
        path = self._path_for(sid)
        if not path.exists():
            return None
        try:
            d = json.loads(path.read_text(encoding="utf-8"))
            d["blocks"] = {int(k): v for k, v in d["blocks"].items()}
            return ReceiveSession(**d)
        except (json.JSONDecodeError, TypeError, KeyError, ValueError):
            return None  # 状态损坏视为无状态，重新收

    def save(self, session: ReceiveSession) -> None:
        session.updated_at = time.time()
        self._path_for(session.sid).write_text(
            json.dumps(asdict(session), ensure_ascii=False), encoding="utf-8"
        )

    def delete(self, sid: str) -> None:
        self._path_for(sid).unlink(missing_ok=True)

    def scan_sessions(self) -> list[ReceiveSession]:
        """列出 state 目录下所有会话（损坏的跳过）。用于启动恢复。"""
        sessions = []
        for path in self.state_dir.glob("receive_*.json"):
            session = self.load(path.stem[len("receive_") :])
            if session is not None:
                sessions.append(session)
        return sessions

    def prune(self, ttl_seconds: float = 24 * 3600) -> int:
        """清理超过 ttl 未活跃的会话文件，返回清理数。"""
        now = time.time()
        removed = 0
        for path in self.state_dir.glob("receive_*.json"):
            try:
                d = json.loads(path.read_text(encoding="utf-8"))
                if now - float(d.get("updated_at", 0)) > ttl_seconds:
                    path.unlink(missing_ok=True)
                    removed += 1
            except (json.JSONDecodeError, OSError):
                path.unlink(missing_ok=True)
                removed += 1
        return removed


class SendStorage:
    """state/send_latest.json：发送端断点。"""

    def __init__(self, state_dir: str | Path = "state") -> None:
        self.path = Path(state_dir) / "send_latest.json"
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def save(self, state: SendState) -> None:
        self.path.write_text(json.dumps(asdict(state), ensure_ascii=False), encoding="utf-8")

    def load(self) -> SendState | None:
        if not self.path.exists():
            return None
        try:
            return SendState(**json.loads(self.path.read_text(encoding="utf-8")))
        except (json.JSONDecodeError, TypeError, KeyError):
            return None

    def clear(self) -> None:
        self.path.unlink(missing_ok=True)