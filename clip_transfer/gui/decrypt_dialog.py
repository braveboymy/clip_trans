"""解密对话框：把 .enc 加密文件（或任意协议文件）还原为原始文件。

支持多个文件批量；口令错误的文件留在列表里可改口令重试。
"""

from __future__ import annotations

import logging
from pathlib import Path

from PySide6.QtWidgets import (
    QDialog, QFileDialog, QHBoxLayout, QLabel, QLineEdit, QMessageBox,
    QPushButton, QVBoxLayout,
)

from ..common import peel_filename, unique_path, unpack_payload

log = logging.getLogger("clip_transfer")


class DecryptDialog(QDialog):
    def __init__(self, paths: list[str | Path], default_password: str = "",
                 default_dir: str | Path = "received", parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("解密文件")
        self.resize(520, 220)
        self._paths = [Path(p) for p in paths]
        self._default_dir = Path(default_dir)

        root = QVBoxLayout(self)
        names = "\n".join(f"· {p.name}" for p in self._paths[:8])
        if len(self._paths) > 8:
            names += f"\n· …共 {len(self._paths)} 个文件"
        root.addWidget(QLabel("待解密文件："))
        info = QLabel(names)
        info.setWordWrap(True)
        info.setStyleSheet("color:#555;")
        root.addWidget(info)

        root.addWidget(QLabel("口令："))
        pwd_row = QHBoxLayout()
        self._pwd_edit = QLineEdit(default_password)
        self._pwd_edit.setEchoMode(QLineEdit.EchoMode.Password)
        pwd_row.addWidget(self._pwd_edit, 1)
        self._toggle_btn = QPushButton("显示")
        self._toggle_btn.setFixedWidth(56)
        self._toggle_btn.clicked.connect(self._toggle_pwd)
        pwd_row.addWidget(self._toggle_btn)
        root.addLayout(pwd_row)

        hint = QLabel("解密产物（UTF-8 文件名与原文件一致）将保存到所选目录。非加密传输的文件无需口令。")
        hint.setWordWrap(True)
        hint.setStyleSheet("color:#888; font-size:11px;")
        root.addWidget(hint)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        self._go_btn = QPushButton("解密并保存…")
        self._go_btn.setDefault(True)
        self._go_btn.clicked.connect(self._on_decrypt)
        cancel_btn = QPushButton("取消")
        cancel_btn.clicked.connect(self.reject)
        btn_row.addWidget(self._go_btn)
        btn_row.addWidget(cancel_btn)
        root.addLayout(btn_row)

    def _toggle_pwd(self) -> None:
        showing = self._pwd_edit.echoMode() == QLineEdit.EchoMode.Normal
        self._pwd_edit.setEchoMode(
            QLineEdit.EchoMode.Normal if not showing else QLineEdit.EchoMode.Password
        )
        self._toggle_btn.setText("隐藏" if not showing else "显示")

    def _on_decrypt(self) -> None:
        save_dir = QFileDialog.getExistingDirectory(self, "选择解密保存目录", str(self._default_dir))
        if not save_dir:
            return
        password = self._pwd_edit.text().strip() or None
        saved, failed = [], []
        for path in self._paths:
            try:
                packed = path.read_bytes()
                filename, _, data = unpack_payload(packed, password=password)
            except ValueError as exc:
                failed.append(f"· {path.name}：{exc}")
                continue
            out = unique_path(Path(save_dir) / filename)
            out.write_bytes(data)
            saved.append(str(out))
            log.info("解密成功：%s → %s", path.name, out)
        if failed and not saved:
            QMessageBox.warning(self, "解密失败",
                                "以下文件未能解密：\n\n" + "\n".join(failed) +
                                "\n\n请核对口令后重试（口令错误时保持口令栏原样即可）。")
            return  # 留在对话框，改口令重试
        msg = f"成功还原 {len(saved)} 个文件：\n" + "\n".join(f"· {s}" for s in saved[:10])
        if len(saved) > 10:
            msg += f"\n· …共 {len(saved)} 个"
        if failed:
            msg += f"\n\n失败 {len(failed)} 个（口令错误的文件请在重新解密时处理）：\n" + "\n".join(failed[:5])
        QMessageBox.information(self, "解密完成", msg)
        self.accept()