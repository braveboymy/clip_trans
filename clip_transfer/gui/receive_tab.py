"""接收 Tab：保存目录、监听开关、会话进度、已接收文件列表。"""

from __future__ import annotations

import logging
from pathlib import Path

from PySide6.QtCore import QTimer, Qt
from PySide6.QtGui import QDesktopServices
from PySide6.QtCore import QUrl
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QFileDialog, QGroupBox, QHBoxLayout, QLabel, QLineEdit,
    QListWidget, QListWidgetItem, QProgressBar, QPushButton, QVBoxLayout, QWidget,
)

from ..clipboard import ClipboardBackend
from ..receiver import ReceiveEvent, ReceiverStateMachine
from ..storage import ReceiveStorage
from .decrypt_dialog import DecryptDialog

log = logging.getLogger("clip_transfer")


class ReceiveTab(QWidget):
    def __init__(
        self,
        backend: ClipboardBackend,
        storage: ReceiveStorage,
        local_sender_sids,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._backend = backend
        self._storage = storage
        self._listening = True  # 接收端定位是常驻监听，默认开启
        self._self_test_mode = False  # 单机自测：允许接收本机自己发送的内容
        self._local_sender_sids = local_sender_sids

        self._receiver = ReceiverStateMachine(
            backend, storage, output_dir=self._default_output_dir(),
            local_sender_sids=lambda: set() if self._self_test_mode else self._local_sender_sids(),
            on_event=self._on_receive_event,
        )
        backend.register_change(self._on_clipboard_changed)

        self._poll_timer = QTimer(self)  # 兜底轮询：防 dataChanged 漏事件
        self._poll_timer.setInterval(500)
        self._poll_timer.timeout.connect(self._on_clipboard_changed)

        self._current_sid = ""
        self._current_total = 0
        self._warned_sids: set[str] = set()  # corrupt 弹窗去重（避免反复弹）

        self._build_ui()

    # ── UI ──────────────────────────────────────────────────────────

    @staticmethod
    def _default_output_dir() -> Path:
        return (Path.cwd() / "received").resolve()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)

        dir_row = QHBoxLayout()
        self._dir_edit = QLineEdit(str(self._receiver.output_dir))
        browse_btn = QPushButton("浏览…")
        browse_btn.clicked.connect(self._browse_dir)
        open_dir_btn = QPushButton("打开目录")
        open_dir_btn.clicked.connect(self._open_dir)
        dir_row.addWidget(QLabel("保存目录:"))
        dir_row.addWidget(self._dir_edit, 1)
        dir_row.addWidget(browse_btn)
        dir_row.addWidget(open_dir_btn)

        root.addLayout(dir_row)

        pwd_row = QHBoxLayout()
        pwd_row.addWidget(QLabel("解密口令(可选):"))
        self._pwd_edit = QLineEdit()
        self._pwd_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self._pwd_edit.setPlaceholderText("接收 AES 加密传输时填写，与发送端一致（不落盘）")
        self._pwd_edit.textChanged.connect(self._on_password_changed)
        pwd_row.addWidget(self._pwd_edit, 1)
        self._pwd_toggle = QPushButton("显示")
        self._pwd_toggle.setFixedWidth(56)
        self._pwd_toggle.clicked.connect(self._toggle_pwd_visible)
        pwd_row.addWidget(self._pwd_toggle)
        pwd_row.addWidget(QLabel("还原方式:"))
        self._mode_combo = QComboBox()
        self._mode_combo.addItem("自动还原", "auto")
        self._mode_combo.addItem("手动（只收密文 .enc）", "manual")
        self._mode_combo.currentIndexChanged.connect(self._on_mode_changed)
        pwd_row.addWidget(self._mode_combo)

        ctrl_row = QHBoxLayout()
        self._toggle_btn = QPushButton()
        self._toggle_btn.clicked.connect(self._toggle_listening)
        self._indicator = QLabel("●")
        self._set_indicator(self._listening)
        ctrl_row.addWidget(self._toggle_btn)
        ctrl_row.addWidget(self._indicator)
        ctrl_row.addSpacing(8)
        self._listen_state_label = QLabel()
        ctrl_row.addWidget(self._listen_state_label)
        ctrl_row.addStretch(1)
        self._self_test_check = QCheckBox("单机自测（接收本机发送的内容）")
        self._self_test_check.setToolTip("在只有一台电脑时勾选：本机自发自收，用于验证功能。\n生产中两端分离使用时请保持不勾选。")
        self._self_test_check.toggled.connect(self._on_self_test_toggled)
        ctrl_row.addWidget(self._self_test_check)
        self._sync_listening_ui()

        session_group = QGroupBox("当前会话")
        session_layout = QVBoxLayout(session_group)
        self._session_info = QLabel("等待数据块…")
        self._session_progress = QProgressBar()
        self._session_progress.setRange(0, 1)
        session_layout.addWidget(self._session_info)
        session_layout.addWidget(self._session_progress)

        list_group = QGroupBox("已接收文件（可将 .enc 加密文件拖入此处解密）")
        list_layout = QVBoxLayout(list_group)
        self._file_list = QListWidget()
        self._file_list.setAcceptDrops(True)
        self._file_list.setDragDropMode(QListWidget.DragDropMode.DropOnly)
        self._file_list.viewport().setAcceptDrops(True)
        self._file_list.dragEnterEvent = self._on_drag_enter
        self._file_list.dragMoveEvent = self._on_drag_move
        self._file_list.dropEvent = self._on_drop
        self._file_list.setToolTip("双击：打开文件（.enc 则弹出口令解密）；\n拖入 .enc：批量解密")
        self._file_list.itemDoubleClicked.connect(self._open_item)
        list_layout.addWidget(self._file_list, 1)

        root.addLayout(dir_row)
        root.addLayout(pwd_row)
        root.addLayout(ctrl_row)
        root.addWidget(session_group)
        root.addWidget(list_group, 1)

    def _set_indicator(self, on: bool) -> None:
        self._indicator.setStyleSheet(f"color:{'#27ae60' if on else '#bdc3c7'};")

    # ── 交互 ────────────────────────────────────────────────────────

    def _on_mode_changed(self) -> None:
        self._receiver.restore_mode = self._mode_combo.currentData()
        mode = self._receiver.restore_mode
        log.info("还原方式：%s", "自动还原" if mode == "auto" else "手动（只收密文 .enc）")

    def _toggle_pwd_visible(self) -> None:
        showing = self._pwd_edit.echoMode() == QLineEdit.EchoMode.Normal
        self._pwd_edit.setEchoMode(
            QLineEdit.EchoMode.Normal if not showing else QLineEdit.EchoMode.Password
        )
        self._pwd_toggle.setText("隐藏" if not showing else "显示")

    def _on_password_changed(self, text: str) -> None:
        # 填好口令立即写入接收器：等待口令的 AES 会话会自动重试解码
        self._receiver.password = text

    def _browse_dir(self) -> None:
        path = QFileDialog.getExistingDirectory(self, "选择保存目录", self._dir_edit.text())
        if path:
            self._dir_edit.setText(path)
            self._receiver.output_dir = Path(path)

    def _open_dir(self) -> None:
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(self._receiver.output_dir)))

    def _open_item(self, item: QListWidgetItem) -> None:
        path = item.data(Qt.ItemDataRole.UserRole)
        kind = item.data(Qt.ItemDataRole.UserRole + 1)
        if not path:
            return
        if kind == "enc":
            DecryptDialog([path], default_password=self._pwd_edit.text(),
                          default_dir=str(self._receiver.output_dir), parent=self).exec()
        else:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))

    # ── 拖入 .enc 解密 ───────────────────────────────────────────────

    def _on_drag_enter(self, event) -> None:
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

    def _on_drag_move(self, event) -> None:
        event.acceptProposedAction()

    def _on_drop(self, event) -> None:
        paths = [u.toLocalFile() for u in event.mimeData().urls() if u.isLocalFile()]
        event.acceptProposedAction()
        if not paths:
            return
        # 只收 .enc（其余忽略）；没有 .enc 就提示
        enc_paths = [p for p in paths if p.lower().endswith(".enc")]
        if not enc_paths:
            QMessageBox.information(self, "提示", "只能解密 .enc 加密文件。")
            return
        DecryptDialog(enc_paths, default_password=self._pwd_edit.text(),
                      default_dir=str(self._receiver.output_dir), parent=self).exec()
        self._refresh_after_decrypt()

    def _refresh_after_decrypt(self) -> None:
        """解密对话框保存产物后，把对应 .enc 列表项替换为普通文件项。"""
        for i in range(self._file_list.count()):
            item = self._file_list.item(i)
            if item.data(Qt.ItemDataRole.UserRole + 1) == "enc":
                path = Path(item.data(Qt.ItemDataRole.UserRole))
                if not path.exists():
                    self._file_list.takeItem(i)
                    log.info("删除已解密的列表项：%s", path.name)

    def _sync_listening_ui(self) -> None:
        self._toggle_btn.setText("停止监听" if self._listening else "开始监听")
        self._listen_state_label.setText("监听中（自动接收）" if self._listening else "未监听")
        self._set_indicator(self._listening)
        if self._listening:
            self._poll_timer.start()
            log.info("监听剪贴板，保存目录：%s", self._receiver.output_dir)
        else:
            self._poll_timer.stop()
            log.info("停止监听剪贴板")

    def _toggle_listening(self) -> None:
        self._listening = not self._listening
        self._sync_listening_ui()

    def _on_self_test_toggled(self, checked: bool) -> None:
        self._self_test_mode = checked
        log.info("单机自测模式：%s", "开" if checked else "关")

    def _on_clipboard_changed(self) -> None:
        if self._listening:
            self._receiver.on_clipboard_changed()

    # ── 事件 ────────────────────────────────────────────────────────

    def _on_receive_event(self, ev: ReceiveEvent) -> None:
        if ev.name == "block_received":
            self._current_sid = ev.sid
            self._current_total = ev.total
            self._session_info.setText(f"会话 {ev.sid}：{ev.total} 块（文件名将在收齐后显示）")
            self._session_progress.setRange(0, ev.total)
            self._session_progress.setValue(ev.seq)
        elif ev.name == "received_enc":
            """手动模式：密文已落盘，等待解密。"""
            size_kb = ev.size / 1024
            self._session_info.setText(f"已保存加密文件：{ev.filename}（{size_kb:.1f} KB）")
            self._session_progress.setValue(self._session_progress.maximum())
            self._add_list_item(f"🔒 {ev.filename}  ({size_kb:.1f} KB)  ← 会话 {ev.sid}（双击解密）",
                                ev.path, kind="enc")
            log.info("已保存密文：%s → %s", ev.filename, ev.path)
        elif ev.name == "received":
            size_kb = ev.size / 1024
            self._session_info.setText(f"完成：{ev.filename}（{size_kb:.1f} KB）")
            self._session_progress.setValue(self._session_progress.maximum())
            self._add_list_item(f"{ev.filename}  ({size_kb:.1f} KB)  ← 会话 {ev.sid}", ev.path)
            log.info("接收完成：%s（%d 字节）→ %s", ev.filename, ev.size, ev.path)
        elif ev.name == "corrupt":
            self._session_info.setText(f"未能还原：{ev.message}")
            log.error("会话 %s：%s（密文：%s）", ev.sid, ev.message, ev.path or "无")
            if ev.path:  # 密文已兜底落盘，展示在列表里供拖入/双击解密
                self._add_list_item(f"🔒 {Path(ev.path).name}  ← 会话 {ev.sid}（双击解密）",
                                    ev.path, kind="enc")
            if ev.sid not in self._warned_sids:
                self._warned_sids.add(ev.sid)
                QMessageBox.warning(self, "未能还原", ev.message)
        elif ev.name == "error":
            log.error("会话 %s：%s", ev.sid, ev.message)

    def _add_list_item(self, text: str, path: str, kind: str = "file") -> None:
        item = QListWidgetItem(text)
        item.setData(Qt.ItemDataRole.UserRole, path)
        item.setData(Qt.ItemDataRole.UserRole + 1, kind)
        self._file_list.insertItem(0, item)