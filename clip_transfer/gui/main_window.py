"""主窗口：发送 Tab + 接收 Tab + 日志 Dock + 状态栏。"""

from __future__ import annotations

import logging

from pathlib import Path

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import QDockWidget, QLabel, QMainWindow, QTabWidget

from ..clipboard import ClipboardBackend, Win32ClipboardBackend
from ..storage import ReceiveStorage, SendStorage
from .log_panel import LogPanel
from .receive_tab import ReceiveTab
from .send_tab import SendTab

log = logging.getLogger("clip_transfer")


class MainWindow(QMainWindow):
    def __init__(self, backend: ClipboardBackend | None = None,
                 state_dir: str | Path = "state") -> None:
        super().__init__()
        self.setWindowTitle("剪贴板文件传输")
        self.resize(780, 560)

        # 默认 Win32 直读后端：QClipboard 在无影客户端竞争下会静默丢失写入（见 clipboard.py 说明）
        self._backend = backend or Win32ClipboardBackend()
        send_storage = SendStorage(state_dir)
        receive_storage = ReceiveStorage(state_dir)
        receive_storage.prune()  # 启动清理过期会话

        self.send_tab = SendTab(self._backend, send_storage)
        self.receive_tab = ReceiveTab(
            self._backend, receive_storage,
            local_sender_sids=self.send_tab.active_sids,
        )

        tabs = QTabWidget()
        tabs.addTab(self.send_tab, "发送")
        tabs.addTab(self.receive_tab, "接收")
        tabs.setCurrentIndex(0)
        self.setCentralWidget(tabs)

        log_dock = QDockWidget("日志", self)
        log_dock.setWidget(LogPanel())
        log_dock.setFeatures(QDockWidget.DockWidgetFeature.NoDockWidgetFeatures)
        self.addDockWidget(Qt.DockWidgetArea.BottomDockWidgetArea, log_dock)

        self._listen_label = QLabel()
        self.statusBar().addPermanentWidget(self._listen_label)
        self.receive_tab._toggle_btn.clicked.connect(self._sync_listen_state)  # noqa: SLF001
        self._sync_listen_state()
        self.statusBar().showMessage("就绪")

        # 窗口显示并稳定后，再询问续传（避免启动即弹窗）
        QTimer.singleShot(300, self.send_tab.check_resume)

    def _sync_listen_state(self) -> None:
        self._listen_label.setText(f" 监听: {'开' if self.receive_tab._listening else '关'} ")  # noqa: SLF001
        self._listen_label.setStyleSheet(
            f"color:{'#27ae60' if self.receive_tab._listening else '#555'};"  # noqa: SLF001
        )