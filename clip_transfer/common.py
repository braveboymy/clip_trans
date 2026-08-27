"""剪贴板文件传输系统：协议层（纯函数、零 IO、零 Qt 依赖）。"""

from __future__ import annotations

import base64
import hashlib
import re
import secrets
import struct
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Callable, Optional

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

MAGIC = b"AC1F"
VERSION = 1
DEFAULT_CHUNK_SIZE = 9000  # Base64 字符数，保证单次剪贴板文本 < 10KB

AES_RULE_ID = 10

# ── 混淆规则 ────────────────────────────────────────────────────────────────

_XOR_KEY = bytes([0xA5, 0x3C, 0x59, 0x2D, 0xE7, 0x80, 0x11, 0xF0])


def _xor(data: bytes, password: Optional[str] = None) -> bytes:
    return bytes(b ^ _XOR_KEY[i % len(_XOR_KEY)] for i, b in enumerate(data))


def _bitrev(data: bytes, password: Optional[str] = None) -> bytes:
    return bytes(int(f"{b:08b}"[::-1], 2) for b in data)


def _xor_then_bitrev(data: bytes, password: Optional[str] = None) -> bytes:
    return _bitrev(_xor(data))


def _bitrev_then_xor(data: bytes, password: Optional[str] = None) -> bytes:
    return _xor(_bitrev(data))


# ── AES-256-GCM 规则 ─────────────────────────────────────────────────────────

_AES_SALT_LEN = 16
_AES_NONCE_LEN = 12
_AES_TAG_LEN = 16
_PBKDF2_ITERATIONS = 100_000  # 派生密钥，每会话只算一次（有缓存）


def _aes_encode(data: bytes, password: Optional[str]) -> bytes:
    """混淆后数据 = SALT(16) | NONCE(12) | CIPHERTEXT||TAG。
    口令不进数据本身，由两端预共享；每会话盐相同（密钥缓存一次派生）。"""
    if not password:
        raise ValueError("AES-GCM 规则需要口令")
    salt = secrets.token_bytes(_AES_SALT_LEN)
    key = _derive_aes_key(password, salt)
    nonce = secrets.token_bytes(_AES_NONCE_LEN)
    return salt + nonce + AESGCM(key).encrypt(nonce, data, None)


def _aes_decode(payload: bytes, password: Optional[str]) -> bytes:
    if not password:
        raise ValueError("AES-GCM 规则需要口令")
    if len(payload) < _AES_SALT_LEN + _AES_NONCE_LEN + _AES_TAG_LEN:
        raise ValueError("AES 数据不完整")
    salt, nonce = payload[:_AES_SALT_LEN], payload[_AES_SALT_LEN : _AES_SALT_LEN + _AES_NONCE_LEN]
    ct = payload[_AES_SALT_LEN + _AES_NONCE_LEN :]
    key = _derive_aes_key(password, salt)
    try:
        return AESGCM(key).decrypt(nonce, ct, None)
    except InvalidTag as exc:
        raise ValueError("AES 解密失败：口令错误或数据被篡改") from exc


@lru_cache(maxsize=128)
def _derive_aes_key(password: str, salt: bytes) -> bytes:
    return hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt, _PBKDF2_ITERATIONS, 32
    )


@dataclass(frozen=True)
class ObfuscationRule:
    rule_id: int
    name: str
    encode: Callable[[bytes, Optional[str]], bytes]
    decode: Callable[[bytes, Optional[str]], bytes]


RULES: dict[int, ObfuscationRule] = {
    0: ObfuscationRule(0, "无混淆（调试）", lambda d, p=None: d, lambda d, p=None: d),
    1: ObfuscationRule(1, "滚动XOR", _xor, _xor),
    2: ObfuscationRule(2, "位反转", _bitrev, _bitrev),
    3: ObfuscationRule(3, "XOR+位反转", _xor_then_bitrev, _bitrev_then_xor),
    10: ObfuscationRule(10, "AES-256-GCM（口令加密）", _aes_encode, _aes_decode),
}

# ── 二进制头部 ───────────────────────────────────────────────────────────────

HEADER_FIXED_LEN = 4 + 1 + 1 + 2  # MAGIC + VERSION + RULE_ID + FN_LEN


def pack_payload(filename: str, data: bytes, rule_id: int, password: Optional[str] = None) -> bytes:
    """混淆 + 打包：头部（magic/version/rule/fn_len/filename/size）在前，混淆数据在后。
    AES 规则（rule_id=10）必须传 password。"""
    rule = RULES[rule_id]
    raw_name = filename.encode("utf-8")
    if len(raw_name) > 0xFFFF:
        raise ValueError("文件名过长（>65535 字节）")
    header = (
        MAGIC
        + bytes([VERSION, rule_id])
        + struct.pack(">H", len(raw_name))
        + raw_name
        + struct.pack(">Q", len(data))
    )
    return header + rule.encode(data, password)


def peel_rule_id(buf: bytes) -> Optional[int]:
    """轻量读取头部 RULE_ID（不校验/不解码），供错误提示分类。非法数据返回 None。"""
    if len(buf) < 6 or buf[:4] != MAGIC:
        return None
    return buf[5]


def peel_filename(buf: bytes) -> str:
    """轻量读取头部原始文件名（不解码载荷）。非法数据返回空串。"""
    if len(buf) < 8 or buf[:4] != MAGIC:
        return ""
    (fn_len,) = struct.unpack(">H", buf[6:8])
    if len(buf) < 8 + fn_len:
        return ""
    return buf[8 : 8 + fn_len].decode("utf-8", errors="replace")


def unique_path(path: Path) -> Path:
    """文件已存在时追加 (1)、(2)… 直到不冲突。"""
    if not path.exists():
        return path
    stem, suffix = path.stem, path.suffix
    for i in range(1, 1000):
        cand = path.with_name(f"{stem}({i}){suffix}")
        if not cand.exists():
            return cand
    raise FileExistsError(f"无法生成不冲突的文件名: {path}")


def unpack_payload(buf: bytes, password: Optional[str] = None) -> tuple[str, int, bytes]:
    """解包 + 反混淆 → (filename, rule_id, original_bytes)。任何不合法处抛 ValueError。"""
    if len(buf) < HEADER_FIXED_LEN + 8:
        raise ValueError("数据过短，头部不完整")
    if buf[:4] != MAGIC:
        raise ValueError("魔数不正确，非本协议数据")
    version = buf[4]
    if version != VERSION:
        raise ValueError(f"不支持的协议版本: {version}")
    rule_id = buf[5]
    if rule_id not in RULES:
        raise ValueError(f"未知混淆规则ID: {rule_id}")
    (fn_len,) = struct.unpack(">H", buf[6:8])
    name_end = 8 + fn_len
    if len(buf) < name_end + 8:
        raise ValueError("文件名长度越界")
    filename = buf[8:name_end].decode("utf-8")
    (size,) = struct.unpack(">Q", buf[name_end : name_end + 8])
    payload = buf[name_end + 8 :]
    raw = RULES[rule_id].decode(payload, password)
    # 校验必须放在解码之后：AES 等规则的混淆后数据长度 ≠ 原始长度（含参数区）
    if len(raw) != size:
        raise ValueError(f"数据长度不符: 期望 {size}，实际 {len(raw)}")
    return filename, rule_id, raw


# ── 文本块 / ACK / RETRY ─────────────────────────────────────────────────────

_BLOCK_RE = re.compile(r"^\[([0-9a-fA-F]{8})/(\d+)/(\d+)\](.*)$", re.DOTALL)
_ACK_RE = re.compile(r"^\[ACK:([0-9a-fA-F]{8}):(\d+)\]$")
_RETRY_RE = re.compile(r"^\[RETRY:([0-9a-fA-F]{8}):(\d+)\]$")
_SID_RE = re.compile(r"^[0-9a-fA-F]{8}$")


@dataclass(frozen=True)
class Block:
    sid: str
    seq: int
    total: int
    data: str  # Base64 片段


def new_session_id() -> str:
    return secrets.token_hex(4)


def make_block(sid: str, seq: int, total: int, data: str) -> str:
    return f"[{sid}/{seq}/{total}]{data}"


def parse_block(text: str) -> Optional[Block]:
    m = _BLOCK_RE.match(text.strip())
    if not m:
        return None
    seq, total = int(m.group(2)), int(m.group(3))
    if seq < 1 or total < 1 or seq > total:
        return None
    return Block(sid=m.group(1).lower(), seq=seq, total=total, data=m.group(4))


def make_ack(sid: str, seq: int) -> str:
    return f"[ACK:{sid}:{seq}]"


def parse_ack(text: str) -> Optional[tuple[str, int]]:
    m = _ACK_RE.match(text.strip())
    if not m:
        return None
    seq = int(m.group(2))
    return (m.group(1).lower(), seq) if seq >= 1 else None


def make_retry(sid: str, seq: int) -> str:
    return f"[RETRY:{sid}:{seq}]"


def parse_retry(text: str) -> Optional[tuple[str, int]]:
    m = _RETRY_RE.match(text.strip())
    if not m:
        return None
    seq = int(m.group(2))
    return (m.group(1).lower(), seq) if seq >= 1 else None


# ── 分块 ─────────────────────────────────────────────────────────────────────

def split_b64(b64: str, chunk_size: int = DEFAULT_CHUNK_SIZE) -> list[str]:
    blocks = [b64[i : i + chunk_size] for i in range(0, len(b64), chunk_size)]
    if not blocks:  # 空文件
        blocks = [""]
    return blocks