"""协议层单元测试：混淆可逆性、头部编解码、块/ACK 格式、非法输入。"""

from __future__ import annotations

import os

import pytest

from clip_transfer.common import (
    AES_RULE_ID, RULES, make_ack, make_block, make_retry, new_session_id,
    pack_payload, parse_ack, parse_block, parse_retry, peel_rule_id,
    split_b64, unpack_payload,
)

# 无需口令的规则（AES 单独测）
PLAIN_RULES = [r.rule_id for r in RULES.values() if r.rule_id != AES_RULE_ID]


@pytest.mark.parametrize("rule_id", PLAIN_RULES)
@pytest.mark.parametrize("size", [0, 1, 47, 100_000])
def test_obfuscation_reversible(rule_id: int, size: int) -> None:
    data = os.urandom(size)
    rule = RULES[rule_id]
    assert rule.decode(rule.encode(data), None) == data


@pytest.mark.parametrize("rule_id", PLAIN_RULES)
def test_pack_unpack_roundtrip(rule_id: int) -> None:
    data = os.urandom(20_000)
    filename = "测试文档-副本 (2).docx"
    packed = pack_payload(filename, data, rule_id)
    got_name, got_rule, got_data = unpack_payload(packed)
    assert got_name == filename
    assert got_rule == rule_id
    assert got_data == data


# ── AES-256-GCM ────────────────────────────────────────────────────────────

def test_aes_roundtrip() -> None:
    data = os.urandom(50_000)
    packed = pack_payload("机密.xlsx", data, AES_RULE_ID, password="p@ssw0rd")
    assert peel_rule_id(packed) == AES_RULE_ID
    got_name, got_rule, got_data = unpack_payload(packed, password="p@ssw0rd")
    assert got_name == "机密.xlsx" and got_rule == AES_RULE_ID
    assert got_data == data


def test_aes_requires_password() -> None:
    with pytest.raises(ValueError):
        pack_payload("a.bin", b"x" * 100, AES_RULE_ID)
    with pytest.raises(ValueError):
        unpack_payload(pack_payload("a.bin", b"x" * 100, AES_RULE_ID, password="pw"), password=None)


def test_aes_wrong_password_rejected() -> None:
    packed = pack_payload("a.bin", os.urandom(1000), AES_RULE_ID, password="correct")
    with pytest.raises(ValueError, match="口令"):
        unpack_payload(packed, password="wrong")


def test_aes_tamper_detected() -> None:
    """密文被篡改（剪贴板被改）必须被 GCM 认证标签拒绝。"""
    packed = bytearray(pack_payload("a.bin", os.urandom(2000), AES_RULE_ID, password="pw"))
    packed[-1] ^= 0xFF  # 翻转密文最后一个字节
    with pytest.raises(ValueError, match="口令"):
        unpack_payload(bytes(packed), password="pw")


def test_aes_randomized_per_session() -> None:
    """同一文件同一口令，每次发送的密文不同（盐+随机 nonce）。"""
    data = b"same content" * 100
    a = pack_payload("a.bin", data, AES_RULE_ID, password="pw")
    b = pack_payload("a.bin", data, AES_RULE_ID, password="pw")
    assert a != b
    assert unpack_payload(a, password="pw") == unpack_payload(b, password="pw")


def test_unpack_rejects_bad_input() -> None:
    with pytest.raises(ValueError):
        unpack_payload(b"short")
    with pytest.raises(ValueError):
        unpack_payload(b"XXXX" + b"\x00" * 20)  # 魔数错误
    ok = pack_payload("a.txt", b"hello", 1)
    with pytest.raises(ValueError):
        unpack_payload(ok[:-3])  # 截断
    bad_rule = bytes(ok[:4]) + bytes([1, 99]) + ok[6:]  # 未知规则ID
    with pytest.raises(ValueError):
        unpack_payload(bad_rule)
    bad_size = pack_payload("a.txt", b"hello", 2)[:-2]  # 长度不符
    with pytest.raises(ValueError):
        unpack_payload(bad_size)


def test_block_roundtrip() -> None:
    sid = new_session_id()
    text = make_block(sid, 12, 99, "SGVsbG8=")
    block = parse_block(text)
    assert block is not None
    assert block.sid == sid and block.seq == 12 and block.total == 99
    assert block.data == "SGVsbG8="


def test_parse_block_invalid() -> None:
    cases = [
        "", "随便复制的内容", "[x/2]abc", "[1/2]", "[1/0]abc", "[0/2]abc",
        "[3/2]abc", "[ack:123]", "[12345678/2/1]abc",  # seq>total
    ]
    for text in cases:
        assert parse_block(text) is None, text
    # 大小写会话ID / 带首尾空白
    assert parse_block("  [ABCDEF12/1/1]zz  ").sid == "abcdef12"


def test_ack_retry_parse() -> None:
    sid = new_session_id()
    assert parse_ack(make_ack(sid, 7)) == (sid, 7)
    assert parse_retry(make_retry(sid, 7)) == (sid, 7)
    assert parse_ack("普通文本") is None
    assert parse_ack("[ACK:123]") is None
    assert parse_ack(make_ack(sid, 0)) is None  # 序号从1开始
    assert parse_retry("[RETRY:zzzzzzzzzz/1]") is None


def test_session_id() -> None:
    ids = {new_session_id() for _ in range(1000)}
    assert len(ids) == 1000  # 无碰撞
    assert all(len(i) == 8 and i.isalnum() for i in ids)


def test_split_b64() -> None:
    b64 = "A" * 18_000
    blocks = split_b64(b64, 9000)
    assert len(blocks) == 2
    assert "".join(blocks) == b64
    assert split_b64("") == [""]  # 空文件也保留一块