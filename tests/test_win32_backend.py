"""Win32 后端真机测试：真实剪贴板读写往返（备份-写入-读回-恢复）。"""

from __future__ import annotations

import os
import time

import pytest

from clip_transfer.clipboard import Win32ClipboardBackend, write_with_retry

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Win32 剪贴板仅 Windows 可用")


def _read_with_poll(backend, expected: str, tries: int = 30, delay: float = 0.1) -> str:
    """生产同款轮询读回：剪贴板在无影客户端竞争下可能瞬时读空。"""
    for _ in range(tries):
        text = backend.text()
        if text == expected:
            return text
        time.sleep(delay)
    return backend.text()


def _restore_clipboard(backend, original: str) -> None:
    """恢复原剪贴板（尽力而为，恢复失败不影响测试结论）。"""
    try:
        write_with_retry(backend, original, retries=5, delay=0.1)
    except OSError:
        pass


def test_win32_backend_roundtrip() -> None:
    backend = Win32ClipboardBackend()
    original = backend.text()
    try:
        text = "clip-transfer 往返测试 roundtrip-123"
        # 与生产一致：写入走重试（无影客户端会抢占剪贴板）
        write_with_retry(backend, text, retries=5, delay=0.1)
        assert _read_with_poll(backend, text) == text
    finally:
        _restore_clipboard(backend, original)


def test_win32_backend_unicode_and_long() -> None:
    backend = Win32ClipboardBackend()
    original = backend.text()
    try:
        long_text = "测" * 2000 + "END"
        write_with_retry(backend, long_text, retries=15, delay=0.1)
        assert _read_with_poll(backend, long_text) == long_text
    finally:
        _restore_clipboard(backend, original)