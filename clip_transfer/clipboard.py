"""传输层：剪贴板读写抽象。全项目唯一与剪贴板打交道的模块。

【重要】关于后端选择（2026-08-27 实测决策）：
Windows 剪贴板同一时刻只允许一个进程 OpenClipboard；无影云客户端在两端机器上
持续镜像剪贴板，竞争非常频繁。Qt 的 QClipboard.setText() 在 OpenClipboard 失败时
会【静默丢弃写入、不报错、无重试】——表现为"接收端能读到块、能看到会话ID，
但 ACK 从未真正写入，发送端永远超时"（曾用诊断脚本抓包证实：脚本用 Win32 API+重试
写 ACK 一次成功，同一发送端立即继续发下一块）。
因此默认后端为 Win32 直读实现，配合上层 write_with_retry 重试。
"""

from __future__ import annotations

import ctypes
import time
from abc import ABC, abstractmethod
from ctypes import wintypes
from typing import Callable

_CF_UNICODETEXT = 13
_GMEM_MOVEABLE = 0x0002

_user32 = ctypes.windll.user32
_kernel32 = ctypes.windll.kernel32

# 明确 Win32 签名，防止 64 位指针被 32 位默认截断
_user32.OpenClipboard.argtypes = [wintypes.HWND]
_user32.OpenClipboard.restype = wintypes.BOOL
_user32.EmptyClipboard.restype = wintypes.BOOL
_user32.CloseClipboard.restype = wintypes.BOOL
_user32.GetClipboardData.argtypes = [wintypes.UINT]
_user32.GetClipboardData.restype = wintypes.HANDLE
_user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
_user32.SetClipboardData.restype = wintypes.HANDLE
_kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
_kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
_kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
_kernel32.GlobalLock.restype = wintypes.LPVOID
_kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
_kernel32.GlobalUnlock.restype = wintypes.BOOL
_kernel32.GlobalSize.argtypes = [wintypes.HGLOBAL]
_kernel32.GlobalSize.restype = ctypes.c_size_t
_kernel32.GlobalFree.argtypes = [wintypes.HGLOBAL]
_kernel32.GlobalFree.restype = wintypes.HGLOBAL


def win32_read_text() -> str:
    """读剪贴板 UTF-16 文本。剪贴板被占用时返回空串（由轮询兜底）。"""
    if not _user32.OpenClipboard(None):
        return ""
    try:
        h = _user32.GetClipboardData(_CF_UNICODETEXT)
        if not h:
            return ""
        ptr = _kernel32.GlobalLock(h)
        try:
            if not ptr:
                return ""
            size = _kernel32.GlobalSize(h)
            buf = ctypes.create_unicode_buffer(size // 2)
            ctypes.memmove(buf, ptr, size)
            return buf.value or ""
        finally:
            _kernel32.GlobalUnlock(h)
    finally:
        _user32.CloseClipboard()


def win32_write_text(text: str) -> None:
    """写剪贴板 UTF-16 文本。被占用时抛 OSError（由上层重试）。"""
    data = (text + "\0").encode("utf-16-le")
    h = None
    if not _user32.OpenClipboard(None):
        raise OSError("OpenClipboard 失败（被其他进程占用）")
    try:
        _user32.EmptyClipboard()
        h = _kernel32.GlobalAlloc(_GMEM_MOVEABLE, len(data))
        if not h:
            raise OSError("GlobalAlloc 失败")
        ptr = _kernel32.GlobalLock(h)
        if not ptr:
            raise OSError("GlobalLock 失败")
        ctypes.memmove(ptr, data, len(data))
        _kernel32.GlobalUnlock(h)
        if not _user32.SetClipboardData(_CF_UNICODETEXT, h):
            raise OSError("SetClipboardData 失败")
        h = None  # 所有权已移交系统
    finally:
        if h is not None:
            _kernel32.GlobalFree(h)
        _user32.CloseClipboard()


class ClipboardBackend(ABC):
    """剪贴板后端接口。GUI 主线程内使用。"""

    @abstractmethod
    def text(self) -> str:
        """读取剪贴板文本，无内容/暂不可用时返回空串。"""

    @abstractmethod
    def set_text(self, value: str) -> None:
        """写入剪贴板文本，失败抛异常（由调用方重试）。"""

    def register_change(self, callback: Callable[[], None]) -> None:
        """注册内容变化通知（可选实现；无信号能力的后端由 GUI 轮询驱动）。"""


class Win32ClipboardBackend(ClipboardBackend):
    """默认后端：Win32 直读。已实测：在无影客户端高频竞争下可靠（配合重试）。"""

    def text(self) -> str:
        return win32_read_text()

    def set_text(self, value: str) -> None:
        win32_write_text(value)

    def register_change(self, callback: Callable[[], None]) -> None:
        pass  # 无事件通知，由 GUI 的 QTimer 轮询调用


class QtClipboardBackend(ClipboardBackend):
    """基于 QClipboard 的后端（已弃用为默认）。

    缺陷（2026-08-27 实测）：OpenClipboard 竞争失败时 Qt 静默丢弃写入、不报错、
    无重试，在无影客户端持续镜像剪贴板的环境下会导致 ACK 永远写不进去。
    仅保留作参考；新代码请用 Win32ClipboardBackend。
    """

    def __init__(self) -> None:
        from PySide6.QtGui import QClipboard, QGuiApplication

        self._clipboard = QGuiApplication.clipboard()
        self._mode = QClipboard.Mode.Clipboard

    def text(self) -> str:
        return self._clipboard.text(self._mode) or ""

    def set_text(self, value: str) -> None:
        self._clipboard.setText(value, self._mode)

    def register_change(self, callback: Callable[[], None]) -> None:
        self._clipboard.dataChanged.connect(callback)


class FakeClipboard(ClipboardBackend):
    """内存剪贴板（测试用）：可模拟同步延迟、记录写历史、自动触发回调。"""

    def __init__(self, delay: float = 0.0) -> None:
        self.delay = delay
        self._text = ""
        self.write_log: list[str] = []
        self._callbacks: list[Callable[[], None]] = []

    def register_change(self, callback: Callable[[], None]) -> None:
        self._callbacks.append(callback)

    def _notify(self) -> None:
        for cb in list(self._callbacks):
            cb()

    def text(self) -> str:
        if self.delay:
            time.sleep(self.delay)
        return self._text

    def set_text(self, value: str) -> None:
        if self.delay:
            time.sleep(self.delay)
        self._text = value
        self.write_log.append(value)
        self._notify()


def write_with_retry(backend: ClipboardBackend, value: str,
                     retries: int = 3, delay: float = 0.5) -> None:
    """写入剪贴板，被占用/异常时重试（spec §8）。失败抛最后一次异常。"""
    last_exc: Exception | None = None
    for attempt in range(retries):
        try:
            backend.set_text(value)
            return
        except Exception as exc:  # noqa: BLE001 - 剪贴板后端异常不可控
            last_exc = exc
            if attempt < retries - 1:
                time.sleep(delay)
    assert last_exc is not None
    raise last_exc