"""集成测试：FakeClipboard 双端模拟（单机模拟本地与无影云），MD5 校验。"""

from __future__ import annotations

import hashlib
import os
import time
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from clip_transfer.clipboard import FakeClipboard
from clip_transfer.receiver import ReceiverStateMachine
from clip_transfer.sender import SendPhase, SenderStateMachine
from clip_transfer.storage import ReceiveSession, ReceiveStorage, SendStorage


@dataclass
class Harness:
    """一端发送、若干端接收（本地过滤 + 远端），pump 驱动。"""

    clip: FakeClipboard
    sender: SenderStateMachine
    receivers: list[ReceiverStateMachine]
    events: list = field(default_factory=list)
    received_paths: list = field(default_factory=list)

    def pump(self, max_steps: int = 20_000, step_sleep: float = 0.02) -> None:
        for _ in range(max_steps):
            if self.sender.state in (SendPhase.DONE, SendPhase.FAILED, SendPhase.CANCELLED):
                return
            self.sender.tick()          # 写块 / 读ACK / 超时重发
            time.sleep(step_sleep)
            for r in self.receivers:    # 每端等价于"dataChanged + 兜底轮询"
                r.on_clipboard_changed()

    def wait_done(self, timeout: float = 30.0) -> None:
        self.pump()
        if self.sender.state is not SendPhase.DONE:
            raise AssertionError(f"发送未完成: {self.sender.state.name}, events={self.events[-5:]}")


def make_harness(
    tmp_path,
    payload: bytes,
    filename: str = "payload.bin",
    rule_id: int = 1,
    local_filter: bool = False,
    ack_timeout: float = 0.5,
    delay: float = 0.0,
    password: str | None = None,
) -> Harness:
    clip = FakeClipboard(delay=delay)
    sender = SenderStateMachine(
        clip, payload, filename, rule_id=rule_id, ack_timeout=ack_timeout,
        password=password,
        on_event=lambda ev: harness.events.append(f"{ev.name}:{ev.seq}"),
    )
    remote = ReceiverStateMachine(
        clip, ReceiveStorage(tmp_path / "state_remote"), tmp_path / "received",
        password=password,
        on_event=lambda ev: harness.received_paths.append(ev.path) if ev.name == "received" else None,
    )
    receivers = [remote]
    if local_filter:
        local = ReceiverStateMachine(
            clip, ReceiveStorage(tmp_path / "state_local"), tmp_path / "local_received",
            local_sender_sids=lambda: {sender.sid},
        )
        receivers.insert(0, local)
    harness = Harness(clip=clip, sender=sender, receivers=receivers)
    return harness


def md5(path) -> str:
    return hashlib.md5(open(path, "rb").read()).hexdigest()


def run_and_verify(harness: Harness, payload: bytes, filename: str) -> str:
    harness.sender.start()
    harness.wait_done()
    assert harness.received_paths, f"未收到文件, events={harness.events}"
    out_path = harness.received_paths[-1]
    assert out_path.endswith(filename)
    assert md5(out_path) == hashlib.md5(payload).hexdigest()
    return out_path


# ── 用例 ──────────────────────────────────────────────────────────────

def test_full_transfer_md5(tmp_path) -> None:
    """100KB 随机数据端到端传输，MD5 一致（多条规则）。"""
    payload = os.urandom(100_000)
    for rule_id in (0, 1, 2, 3):
        harness = make_harness(tmp_path / f"r{rule_id}", payload, "数据包.zip", rule_id=rule_id)
        run_and_verify(harness, payload, "数据包.zip")


def test_png_like_binary(tmp_path) -> None:
    payload = bytes(range(256)) * 400  # 覆盖全部字节值
    harness = make_harness(tmp_path, payload, "image.png")
    run_and_verify(harness, payload, "image.png")


def test_empty_file(tmp_path) -> None:
    harness = make_harness(tmp_path, b"", "empty.txt")
    run_and_verify(harness, b"", "empty.txt")


def test_ack_loss_self_heal(tmp_path) -> None:
    """接收端第一次 ACK 被用户复制覆盖 → 发送端超时重发 → 接收端去重重发 ACK → 自愈。"""
    payload = os.urandom(50_000)
    clip = FakeClipboard()
    sender = SenderStateMachine(clip, payload, "doc.docx", ack_timeout=0.5)
    receiver = ReceiverStateMachine(
        clip, ReceiveStorage(tmp_path / "state"), tmp_path / "received",
    )
    sender.start()
    saw_put = False
    for _ in range(20_000):
        if sender.state in (SendPhase.DONE, SendPhase.FAILED, SendPhase.CANCELLED):
            break
        sender.tick()
        receiver.on_clipboard_changed()
        if not saw_put and clip.write_log[-1:][0].startswith("[ACK:"):
            saw_put = True
            clip.set_text("用户同时复制了别的内容")  # 覆盖掉第一个 ACK
        time.sleep(0.02)
    assert saw_put, "接收端未产生 ACK"
    assert sender.state is SendPhase.DONE, f"未自愈: {sender.state.name}"
    assert sender._retries >= 1  # noqa: SLF001 - 证明确实走了重发
    out = (tmp_path / "received" / "doc.docx")
    assert md5(out) == hashlib.md5(payload).hexdigest()


def test_duplicate_block_reacknowledged(tmp_path) -> None:
    """回归：发送端超时重发的是相同内容的块，接收端必须重新 ACK（去抖不能吞掉重发）。
    无影场景：ACK 同步失败 → 剪贴板被镜像回块文本本身（内容与上次完全相同）→ 必须自愈。"""
    clip = FakeClipboard()
    sender = SenderStateMachine(clip, b"hello world", "a.txt", ack_timeout=0.5)
    receiver = ReceiverStateMachine(clip, ReceiveStorage(tmp_path / "state"), tmp_path / "received")
    sender.start()

    sender.tick()  # 写块1
    block_text = clip.text()
    receiver.on_clipboard_changed()  # 缓存 + 写 ACK1
    assert clip.write_log[-1].startswith("[ACK:")

    # 模拟 ACK 从未传回本地、远端剪贴板被同步回相同块文本
    clip.set_text(block_text)
    receiver.on_clipboard_changed()
    # 修复前：被去抖吞掉；修复后：dedupe 分支重新 ACK
    assert clip.write_log[-1].startswith("[ACK:"), f"重发块未被重新确认, log={clip.write_log}"
    assert clip.write_log.count(block_text) == clip.write_log.count(f"[ACK:{sender.sid}:1]")

    # 随后发送端能读到该 ACK 并完成传输
    for _ in range(100):
        if sender.state in (SendPhase.DONE, SendPhase.FAILED, SendPhase.CANCELLED):
            break
        sender.tick()
        receiver.on_clipboard_changed()
        time.sleep(0.02)
    assert sender.state is SendPhase.DONE
    assert md5(tmp_path / "received" / "a.txt") == hashlib.md5(b"hello world").hexdigest()


def test_definitive_failure_after_max_retries(tmp_path) -> None:
    """远端完全无响应 → 重试耗尽 → FAILED。"""
    clip = FakeClipboard()
    sender = SenderStateMachine(clip, b"x" * 20_000, "a.bin", ack_timeout=0.2, max_retries=2)
    sender.start()
    for _ in range(200):
        sender.tick()
        time.sleep(0.02)
    assert sender.state is SendPhase.FAILED


def test_self_interference_filtered(tmp_path) -> None:
    """收发一体自干扰防护：本机接收器忽略自己发送的会话，不缓存、不 ACK。"""
    payload = os.urandom(30_000)
    harness = make_harness(tmp_path, payload, local_filter=True)
    harness.sender.start()
    harness.wait_done()
    # 远端收到
    out = harness.received_paths[-1]
    assert md5(out) == hashlib.md5(payload).hexdigest()
    # 本机接收器从未写 ACK、未缓存
    acks = [w for w in harness.clip.write_log if w.startswith("[ACK:")]
    assert len(acks) == len(harness.sender._blocks)  # 全部来自远端  # noqa: SLF001
    local_state = tmp_path / "state_local"
    assert not list(local_state.glob("receive_*.json"))


def test_receiver_resume_after_crash(tmp_path) -> None:
    """接收端（无影）崩溃重启：缓存落盘 → 新实例续收剩余块 → MD5 一致。"""
    payload = os.urandom(120_000)
    clip = FakeClipboard()
    sender = SenderStateMachine(clip, payload, "big.zip", ack_timeout=0.5)
    state_dir = tmp_path / "state"
    receiver = ReceiverStateMachine(clip, ReceiveStorage(state_dir), tmp_path / "received")
    sender.start()

    sent_before_crash = 0
    for _ in range(20_000):
        if sender.state in (SendPhase.DONE, SendPhase.FAILED, SendPhase.CANCELLED):
            break
        sender.tick()
        receiver.on_clipboard_changed()
        if sender._state is SendPhase.WAIT_ACK:  # noqa: SLF001
            sent_before_crash = max(sent_before_crash, sender._cur + 1)
        if sent_before_crash >= 2:
            break  # 收到 2 块后"崩溃"
        time.sleep(0.02)
    assert sent_before_crash >= 2
    # 重启接收端（新实例，同一 state 目录；旧实例丢弃）
    receiver = ReceiverStateMachine(clip, ReceiveStorage(state_dir), tmp_path / "received")
    for _ in range(20_000):
        if sender.state in (SendPhase.DONE, SendPhase.FAILED, SendPhase.CANCELLED):
            break
        sender.tick()
        receiver.on_clipboard_changed()
        time.sleep(0.02)
    assert sender.state is SendPhase.DONE
    assert md5(tmp_path / "received" / "big.zip") == hashlib.md5(payload).hexdigest()


def test_sender_resume_from_state(tmp_path) -> None:
    """发送端续传：接收端已有前 2 块缓存，发送端从第 3 块续发 → 完整还原。"""
    payload = os.urandom(80_000)
    sid = "aabbccdd"
    chunk_size = 9000
    clip = FakeClipboard()
    state_dir = tmp_path / "state"

    # 预填充接收端前 2 块（模拟上一轮已收，来自同一文件、同一规则）
    pre = SenderStateMachine(clip, payload, "resume.docx", rule_id=1, chunk_size=chunk_size, sid=sid)
    session = ReceiveSession(
        sid=sid, total=pre.total, rule_id=1, filename="resume.docx", size=len(payload),
        blocks={1: pre._blocks[0], 2: pre._blocks[1]},  # noqa: SLF001
        created_at=time.time(), updated_at=time.time(),
    )
    ReceiveStorage(state_dir).save(session)

    # 发送端从第 3 块续发
    sender = SenderStateMachine(
        clip, payload, "resume.docx", rule_id=1, chunk_size=chunk_size,
        sid=sid, start_seq=3, ack_timeout=0.5,
    )
    receiver = ReceiverStateMachine(clip, ReceiveStorage(state_dir), tmp_path / "received")
    sender.start()
    for _ in range(20_000):
        if sender.state in (SendPhase.DONE, SendPhase.FAILED, SendPhase.CANCELLED):
            break
        sender.tick()
        receiver.on_clipboard_changed()
        time.sleep(0.02)
    assert sender.state is SendPhase.DONE
    assert md5(tmp_path / "received" / "resume.docx") == hashlib.md5(payload).hexdigest()


def test_parallel_transfers_isolated(tmp_path) -> None:
    """两个发送端同时发不同文件：会话隔离，互不串扰。"""
    clip = FakeClipboard()
    payload_a, payload_b = os.urandom(40_000), os.urandom(40_000)
    sender_a = SenderStateMachine(clip, payload_a, "a.png", ack_timeout=1.0)
    sender_b = SenderStateMachine(clip, payload_b, "b.pdf", ack_timeout=1.0)
    receiver = ReceiverStateMachine(clip, ReceiveStorage(tmp_path / "state"), tmp_path / "received")
    sender_a.start()
    sender_b.start()
    for _ in range(40_000):
        if sender_a.state in (SendPhase.DONE, SendPhase.FAILED, SendPhase.CANCELLED) and \
           sender_b.state in (SendPhase.DONE, SendPhase.FAILED, SendPhase.CANCELLED):
            break
        sender_a.tick()
        sender_b.tick()
        receiver.on_clipboard_changed()
        time.sleep(0.01)
    assert sender_a.state is SendPhase.DONE and sender_b.state is SendPhase.DONE
    assert md5(tmp_path / "received" / "a.png") == hashlib.md5(payload_a).hexdigest()
    assert md5(tmp_path / "received" / "b.pdf") == hashlib.md5(payload_b).hexdigest()


# ── AES-256-GCM 传输 ──────────────────────────────────────────────────────

def test_aes_full_transfer(tmp_path) -> None:
    """AES 加密端到端传输，MD5 一致（口令合格）。"""
    payload = os.urandom(60_000)
    harness = make_harness(tmp_path, payload, "机密报告.docx", rule_id=10, password="机密口令")
    run_and_verify(harness, payload, "机密报告.docx")


def test_aes_missing_password_then_fill(tmp_path) -> None:
    """接收端未填口令：收齐后提示需要口令；补填口令后自动重试解密成功（无需重传）。"""
    clip = FakeClipboard()
    payload = os.urandom(30_000)
    sender = SenderStateMachine(clip, payload, "secret.pdf", rule_id=10, password="pw-123")
    receiver = ReceiverStateMachine(clip, ReceiveStorage(tmp_path / "state"), tmp_path / "received")
    corrupt_msgs: list[str] = []
    received_paths: list[str] = []
    receiver.on_event = lambda ev: (
        corrupt_msgs.append(ev.message) if ev.name == "corrupt" else
        received_paths.append(ev.path) if ev.name == "received" else None
    )
    sender.start()
    for _ in range(20_000):
        if sender.state in (SendPhase.DONE, SendPhase.FAILED, SendPhase.CANCELLED):
            break
        sender.tick()
        receiver.on_clipboard_changed()
        time.sleep(0.02)
    assert sender.state is SendPhase.DONE
    assert corrupt_msgs and "口令" in corrupt_msgs[0], f"缺口令应有提示, {corrupt_msgs}"
    assert not received_paths
    # 兜底密文已落盘（不会丢数据）
    enc = tmp_path / "received" / "secret.pdf.enc"
    assert enc.exists(), "缺口令时必须保存完整密文文件"
    # 补填口令 → 自动重试（块已缓存，无需重传）→ 还原成功且清理密文
    receiver.password = "pw-123"
    assert len(received_paths) == 1
    assert md5(received_paths[0]) == hashlib.md5(payload).hexdigest()
    assert not enc.exists(), "auto 还原成功后应删除 .enc 密文"


def test_aes_wrong_password_then_fix(tmp_path) -> None:
    """口令错误：提示口令错误；改正后自动重试成功。"""
    clip = FakeClipboard()
    payload = os.urandom(30_000)
    sender = SenderStateMachine(clip, payload, "secret.docx", rule_id=10, password="right-one")
    receiver = ReceiverStateMachine(clip, ReceiveStorage(tmp_path / "state"), tmp_path / "received")
    corrupt_msgs: list[str] = []
    received_paths: list[str] = []
    receiver.on_event = lambda ev: (
        corrupt_msgs.append(ev.message) if ev.name == "corrupt" else
        received_paths.append(ev.path) if ev.name == "received" else None
    )
    receiver.password = "wrong-one"
    sender.start()
    for _ in range(20_000):
        if sender.state in (SendPhase.DONE, SendPhase.FAILED, SendPhase.CANCELLED):
            break
        sender.tick()
        receiver.on_clipboard_changed()
        time.sleep(0.02)
    assert sender.state is SendPhase.DONE
    assert "口令" in corrupt_msgs[0]
    enc = tmp_path / "received" / "secret.docx.enc"
    assert enc.exists()
    receiver.password = "right-one"
    assert len(received_paths) == 1
    assert md5(received_paths[0]) == hashlib.md5(payload).hexdigest()
    assert not enc.exists()


def test_aes_runtime_password_without_resend(tmp_path) -> None:
    """接收端全程无口令也在线收齐；
    重启接收端（缓存落盘）后填对口令，_retry_pending 从磁盘恢复会话并还原。"""
    clip = FakeClipboard()
    payload = os.urandom(40_000)
    state_dir = tmp_path / "state"
    sender = SenderStateMachine(clip, payload, "top.zip", rule_id=10, password="k")
    receiver = ReceiverStateMachine(clip, ReceiveStorage(state_dir), tmp_path / "received")
    corrupt_msgs: list[str] = []
    received_paths: list[str] = []
    receiver.on_event = lambda ev: (
        corrupt_msgs.append(ev.message) if ev.name == "corrupt" else
        received_paths.append(ev.path) if ev.name == "received" else None
    )
    sender.start()
    for _ in range(20_000):
        if sender.state in (SendPhase.DONE, SendPhase.FAILED, SendPhase.CANCELLED):
            break
        sender.tick()
        receiver.on_clipboard_changed()
        time.sleep(0.02)
    assert sender.state is SendPhase.DONE
    assert corrupt_msgs and not received_paths
    # “重启”：新接收端实例扫描磁盘上已收齐的会话，填口令后自动还原。
    # 注意：还原发生在构造内（on_event 必须走构造参数）
    received2: list[str] = []
    receiver2 = ReceiverStateMachine(
        clip, ReceiveStorage(state_dir), tmp_path / "received", password="k",
        on_event=lambda ev: received2.append(ev.path) if ev.name == "received" else None,
    )
    assert len(received2) == 1
    assert md5(received2[0]) == hashlib.md5(payload).hexdigest()
    # 状态文件与密文均已清理
    assert not list(state_dir.glob("receive_*.json"))
    assert not (tmp_path / "received" / "top.zip.enc").exists()


def test_aes_manual_mode_saves_encrypted_only(tmp_path) -> None:
    """手动还原：只保存 .enc 密文，不解密；随后可离线解密（等价拖入解密）。"""
    clip = FakeClipboard()
    payload = os.urandom(30_000)
    sender = SenderStateMachine(clip, payload, "报告.pdf", rule_id=10, password="pw-9")
    receiver = ReceiverStateMachine(clip, ReceiveStorage(tmp_path / "state"), tmp_path / "received")
    receiver.restore_mode = "manual"
    enc_paths: list[str] = []
    received: list[str] = []
    receiver.on_event = lambda ev: (
        enc_paths.append(ev.path) if ev.name == "received_enc" else
        received.append(ev.path) if ev.name == "received" else None
    )
    sender.start()
    for _ in range(20_000):
        if sender.state in (SendPhase.DONE, SendPhase.FAILED, SendPhase.CANCELLED):
            break
        sender.tick()
        receiver.on_clipboard_changed()
        time.sleep(0.02)
    assert sender.state is SendPhase.DONE
    assert len(enc_paths) == 1 and not received
    # 密文文件内容 == pack 原始字节（头部自带文件名/规则，可独立解密）
    from clip_transfer.common import unpack_payload
    enc = Path(enc_paths[0])
    assert enc.name == "报告.pdf.enc"
    name, rule, data = unpack_payload(enc.read_bytes(), password="pw-9")
    assert name == "报告.pdf" and rule == 10
    assert hashlib.md5(data).hexdigest() == hashlib.md5(payload).hexdigest()
    # 手动模式不自动解密：received/ 下没有明文
    assert not (tmp_path / "received" / "报告.pdf").exists()
    # 错误口令在离线解密时同样被拒
    with pytest.raises(ValueError):
        unpack_payload(enc.read_bytes(), password="wrong")
    # 会话状态已清理（块已消费为密文文件）
    assert not list((tmp_path / "state").glob("receive_*.json"))