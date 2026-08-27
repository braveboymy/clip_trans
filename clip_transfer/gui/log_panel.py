"""底部日志面板：只读 QPlainTextEdit，ERROR/WARN 红色，上限 1000 行。"""

from __future__ import annotations

import html
import logging

from PySide6.QtGui import QColor
from PySide6.QtWidgets import QPlainTextEdit, QVBoxLayout, QWidget

from .qt_log_handler import QtLogHandler

log = logging.getLogger("clip_transfer")


class LogPanel(QWidget):
    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._edit = QPlainTextEdit()
        self._edit.setReadOnly(True)
        self._edit.setMaximumBlockCount(1000)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self._edit)

        self._handler = QtLogHandler()
        self._handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s  %(message)s", "%H:%M:%S"))
        self._handler.message.connect(self._append)
        if not any(isinstance(h, QtLogHandler) for h in log.handlers):
            log.addHandler(self._handler)

    def _append(self, text: str, levelno: int) -> None:
        if levelno >= logging.WARNING:
            self._edit.appendHtml(f'<span style="color:{QColor("#c0392b").name()}">{html.escape(text)}</span>')
        else:
            self._edit.appendPlainText(text)