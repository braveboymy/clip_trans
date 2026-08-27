"""GUI 冒烟测试（offscreen 平台，无需显示器）。"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication

from clip_transfer.clipboard import FakeClipboard
from clip_transfer.gui.main_window import MainWindow


@pytest.fixture(scope="session")
def qapp():
    app = QApplication.instance() or QApplication([])
    return app


def test_main_window_smoke(qapp, tmp_path) -> None:
    window = MainWindow(
        backend=FakeClipboard(),
        state_dir=tmp_path / "state",
    )
    assert "剪贴板" in window.windowTitle()
    tabs = window.findChild(type(window.centralWidget()))
    assert tabs is not None
    assert tabs.count() == 2
    assert tabs.tabText(0) == "发送"
    assert tabs.tabText(1) == "接收"
    window.close()