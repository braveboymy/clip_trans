"""剪贴板文件传输系统入口：uv run python main.py"""

from __future__ import annotations

import logging
import sys
from pathlib import Path


def setup_file_logging() -> None:
    log = logging.getLogger("clip_transfer")
    log.setLevel(logging.DEBUG)
    try:
        logs_dir = Path.cwd() / "logs"
        logs_dir.mkdir(exist_ok=True)
        fh = logging.FileHandler(logs_dir / "clip.log", encoding="utf-8")
        fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        log.addHandler(fh)
    except OSError:
        pass  # 文件日志不可用不影响运行


def main() -> int:
    setup_file_logging()
    from PySide6.QtWidgets import QApplication

    from clip_transfer.gui import MainWindow

    app = QApplication(sys.argv)
    app.setApplicationName("ClipTransfer")
    app.setOrganizationName("aotu")

    window = MainWindow()
    window.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())