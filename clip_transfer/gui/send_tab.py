"""发送 Tab：选文件、选混淆规则、进度、取消、断点续传。"""

from __future__ import annotations

import logging
import os
from pathlib import Path

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import (
    QComboBox, QFileDialog, QFormLayout, QGroupBox, QHBoxLayout, QLabel,
    QLineEdit, QMessageBox, QProgressBar, QPushButton, QVBoxLayout, QWidget,
)

from ..clipboard import ClipboardBackend
from ..common import AES_RULE_ID, RULES, split_b64
from ..sender import SendEvent, SendPhase, SenderStateMachine
from ..storage import SendState, SendStorage

log = logging.getLogger("clip_transfer")


class SendTab(QWidget):
    def __init__(self, backend: ClipboardBackend, storage: SendStorage, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._backend = backend
        self._storage = storage
        self._scheduler: SenderStateMachine | None = None
        self._file_path = ""
        self._rule_id = 1
        self._chunk_size = 9000

        self._timer = QTimer(self)
        self._timer.setInterval(200)
        self._timer.timeout.connect(self._on_tick)

        self._build_ui()
        self._refresh_preview()
        self._refresh_resume_btn()

    # ── UI ──────────────────────────────────────────────────────────

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)

        file_row = QHBoxLayout()
        self._path_edit = QLineEdit()
        self._path_edit.setPlaceholderText("选择要发送的文件…")
        self._path_edit.textChanged.connect(self._on_file_changed)
        browse_btn = QPushButton("浏览…")
        browse_btn.clicked.connect(self._browse)
        file_row.addWidget(self._path_edit, 1)
        file_row.addWidget(browse_btn)

        rule_row = QHBoxLayout()
        rule_row.addWidget(QLabel("混淆规则:"))
        self._rule_combo = QComboBox()
        for rule in RULES.values():
            self._rule_combo.addItem(rule.name, rule.rule_id)
        self._rule_combo.setCurrentIndex(1)  # 默认滚动XOR
        self._rule_combo.currentIndexChanged.connect(self._on_rule_changed)
        rule_row.addWidget(self._rule_combo, 1)

        # 口令行：仅 AES 规则可见（口令不落盘、不进剪贴板）
        self._pwd_row = QWidget()
        pwd_layout = QHBoxLayout(self._pwd_row)
        pwd_layout.setContentsMargins(0, 0, 0, 0)
        pwd_layout.addWidget(QLabel("口令:"))
        self._pwd_edit = QLineEdit()
        self._pwd_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self._pwd_edit.setPlaceholderText("两端输入同一口令（不落盘）")
        pwd_layout.addWidget(self._pwd_edit, 1)
        self._pwd_toggle = QPushButton("显示")
        self._pwd_toggle.setFixedWidth(56)
        self._pwd_toggle.clicked.connect(self._toggle_pwd_visible)
        pwd_layout.addWidget(self._pwd_toggle)
        self._pwd_row.setVisible(False)

        info_group = QGroupBox("传输信息")
        info_form = QFormLayout(info_group)
        self._info_label = QLabel()
        self._info_label.setWordWrap(True)
        info_form.addRow(self._info_label)

        self._progress = QProgressBar()
        self._progress.setRange(0, 1)
        self._progress.setValue(0)
        self._status_label = QLabel("就绪")
        self._status_label.setStyleSheet("color:#555;")

        btn_row = QHBoxLayout()
        self._send_btn = QPushButton("发送")
        self._send_btn.setDefault(True)
        self._send_btn.clicked.connect(self._send)
        self._resume_btn = QPushButton("继续上次传输")
        self._resume_btn.clicked.connect(self._resume)
        self._cancel_btn = QPushButton("取消")
        self._cancel_btn.setEnabled(False)
        self._cancel_btn.clicked.connect(self._cancel)
        btn_row.addWidget(self._send_btn)
        btn_row.addWidget(self._resume_btn)
        btn_row.addStretch(1)
        btn_row.addWidget(self._cancel_btn)

        root.addLayout(file_row)
        root.addLayout(rule_row)
        root.addWidget(self._pwd_row)
        root.addWidget(info_group)
        root.addWidget(self._progress)
        root.addWidget(self._status_label)
        root.addLayout(btn_row)
        root.addStretch(1)

    # ── 交互 ────────────────────────────────────────────────────────

    def _browse(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "选择要发送的文件")
        if path:
            self._path_edit.setText(path)

    def _on_file_changed(self, text: str) -> None:
        self._file_path = text.strip()
        self._refresh_preview()

    def _on_rule_changed(self) -> None:
        self._rule_id = self._rule_combo.currentData()
        self._pwd_row.setVisible(self._rule_id == AES_RULE_ID)
        self._refresh_preview()

    def _toggle_pwd_visible(self) -> None:
        showing = self._pwd_edit.echoMode() == QLineEdit.EchoMode.Normal
        self._pwd_edit.setEchoMode(
            QLineEdit.EchoMode.Normal if not showing else QLineEdit.EchoMode.Password
        )
        self._pwd_toggle.setText("隐藏" if not showing else "显示")

    def _current_password(self) -> str | None:
        return (self._pwd_edit.text().strip() or None) if self._pwd_row.isVisible() else None

    def _refresh_preview(self) -> None:
        path = Path(self._file_path)
        if path.is_file():
            size = path.stat().st_size
            packed_len = 4 + 1 + 1 + 2 + len(path.name.encode("utf-8")) + 8 + size
            b64_len = ((packed_len + 2) // 3) * 4
            blocks = max(1, (b64_len + self._chunk_size - 1) // self._chunk_size)
            self._info_label.setText(
                f"文件: {path.name}\n大小: {size:,} 字节（{size / 1024:.1f} KB）"
                f"　约 {blocks} 块\n每块往返约 1~3 秒（取决于无影剪贴板同步延迟）"
            )
        else:
            self._info_label.setText("未选择文件")

    def _send(self) -> None:
        if self._scheduler is not None and self._scheduler.is_active:
            return
        path = Path(self._file_path)
        if not path.is_file():
            QMessageBox.warning(self, "无法发送", "请先选择一个存在的文件。")
            return
        password = self._current_password()
        if self._rule_id == AES_RULE_ID and not password:
            QMessageBox.warning(self, "缺少口令", "AES 加密需要口令：请在口令栏输入（两端保持一致），口令不会落盘。")
            return
        self._start_scheduler(
            data=path.read_bytes(), filename=path.name,
            rule_id=self._rule_id, chunk_size=self._chunk_size, password=password,
        )

    def _resume(self) -> None:
        state = self._storage.load()
        if state is None:
            return
        path = Path(state.file_path)
        if not path.is_file():
            QMessageBox.warning(self, "无法续传", f"原文件不存在:\n{path}")
            self._storage.clear()
            self._refresh_resume_btn()
            return
        self._file_path = str(path)
        password = self._current_password()
        if state.rule_id == AES_RULE_ID and not password:
            QMessageBox.warning(self, "缺少口令", "该续传任务使用 AES 加密：请在口令栏输入原口令后再点击“继续上次传输”。")
            return
        self._start_scheduler(
            data=path.read_bytes(), filename=path.name,
            rule_id=state.rule_id, chunk_size=state.chunk_size,
            sid=state.sid, start_seq=state.next_seq, password=password,
        )

    def _start_scheduler(self, data: bytes, filename: str, rule_id: int,
                         chunk_size: int, sid: str | None = None, start_seq: int = 1,
                         password: str | None = None) -> None:
        log.info("开始发送 %s（规则%d，口令=%s）", filename, rule_id, "有" if password else "无")
        self._rule_id = rule_id
        self._chunk_size = chunk_size
        # 强制同步下拉框（续传场景可能来自 state）
        idx = self._rule_combo.findData(rule_id)
        if idx >= 0:
            self._rule_combo.setCurrentIndex(idx)
        self._scheduler = SenderStateMachine(
            self._backend, data, filename,
            rule_id=rule_id, chunk_size=chunk_size, sid=sid, start_seq=start_seq,
            password=password,
            on_event=self._on_send_event,
        )
        self._scheduler.start()
        self._timer.start()
        self._send_btn.setEnabled(False)
        self._resume_btn.setEnabled(False)
        self._cancel_btn.setEnabled(True)
        self._status_label.setText("发送中…")
        self._progress.setRange(0, self._scheduler.total)
        self._progress.setValue(0)
        log.info("开始发送 %s（规则%d，%d块，会话 %s）", filename, rule_id, self._scheduler.total, self._scheduler.sid)

    def _cancel(self) -> None:
        if self._scheduler is not None:
            self._scheduler.cancel()

    def _on_tick(self) -> None:
        if self._scheduler is not None:
            self._scheduler.tick()

    # ── 事件 ────────────────────────────────────────────────────────

    def _on_send_event(self, ev: SendEvent) -> None:
        if ev.name == "block_sent":
            self._progress.setValue(ev.seq)
            self._status_label.setText(f"已发送 {ev.seq}/{ev.total} 块，等待确认…")
            self._storage.save(SendState(
                sid=ev.sid, file_path=self._file_path, rule_id=self._rule_id,
                chunk_size=self._chunk_size, next_seq=ev.seq + 1, total=ev.total,
            ))
        elif ev.name == "ack_received":
            pass  # 进度已由 block_sent 反映
        elif ev.name == "retry":
            self._status_label.setText(f"第 {ev.seq} 块 ACK 超时，重发（{ev.retries}/{self._scheduler.max_retries} 次）…")
            log.warning("块 %d ACK 超时，第 %d 次重发", ev.seq, ev.retries)
        elif ev.name in ("done", "failed", "cancelled"):
            self._finish_send(ev)

    def _finish_send(self, ev: SendEvent) -> None:
        self._timer.stop()
        self._scheduler = None
        self._send_btn.setEnabled(True)
        self._cancel_btn.setEnabled(False)
        self._progress.setValue(ev.total if ev.name == "done" else self._progress.value())
        self._refresh_resume_btn()
        if ev.name == "done":
            self._status_label.setText(f"完成：{ev.filename} 已发送")
            self._progress.setValue(self._progress.maximum())
            self._storage.clear()
            log.info("发送完成：%s（%d块）", ev.filename, ev.total)
            QMessageBox.information(self, "发送完成", f"{ev.filename} 已发送完毕（{ev.total} 块）。")
        elif ev.name == "failed":
            self._status_label.setText(f"发送失败：{ev.message}")
            log.error("发送失败：%s", ev.message)
            QMessageBox.warning(self, "发送失败", ev.message)
        else:
            self._status_label.setText("已取消")
            log.info("发送已取消")

    # ── 对外 ────────────────────────────────────────────────────────

    def active_sids(self) -> set[str]:
        """本 Tab 正在发送的会话集合（接收端用于自干扰过滤）。"""
        if self._scheduler is not None and self._scheduler.is_active:
            return {self._scheduler.sid}
        return set()

    def check_resume(self) -> None:
        """启动时若存在未完成发送会话，询问是否续传。"""
        state = self._storage.load()
        if state is None:
            self._refresh_resume_btn()
            return
        ret = QMessageBox.question(
            self, "发现未完成的发送",
            f"上次发送 {os.path.basename(state.file_path)} 中断于第 {state.next_seq - 1}/{state.total} 块。\n是否继续发送？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if ret == QMessageBox.StandardButton.Yes:
            self._resume()
        else:
            self._storage.clear()
            self._refresh_resume_btn()

    def _refresh_resume_btn(self) -> None:
        self._resume_btn.setEnabled(self._storage.load() is not None)