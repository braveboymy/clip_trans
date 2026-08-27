"""把 Python logging 转发到 Qt 信号（GUI 线程内 emit，安全）。"""

from __future__ import annotations

import logging

from PySide6.QtCore import QObject, Signal


class QtLogHandler(QObject, logging.Handler):
    message = Signal(str, int)  # (格式化文本, levelno)

    def __init__(self, level: int = logging.NOTSET) -> None:
        QObject.__init__(self)
        logging.Handler.__init__(self, level)

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.message.emit(self.format(record), int(record.levelno))
        except Exception:  # noqa: BLE001
            self.handleError(record)