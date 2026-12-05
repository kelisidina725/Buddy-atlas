"""官方扫码登录对话框 —— 系统浏览器打开登录页，纯 QWidget 轮询识别。

不依赖 QtWebEngine：打包体积与既有裁剪策略保持不变。
只在用户主动打开本对话框时联网；不自动写官方认证文件。
"""
from __future__ import annotations

import webbrowser

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import QDialog, QLabel, QPushButton, QVBoxLayout

from .. import official_login, vault


class OfficialLoginDialog(QDialog):
    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("官方扫码登录")
        self.setMinimumWidth(420)
        self.setModal(True)
        self._client = official_login.OfficialLogin()
        self._session: official_login.LoginSession | None = None
        self._credential: dict | None = None
        self._build()

    def _build(self) -> None:
        v = QVBoxLayout(self)
        self.lbl_status = QLabel("正在向官方申请登录…")
        self.lbl_status.setWordWrap(True)
        self.lbl_status.setAlignment(Qt.AlignmentFlag.AlignLeft)
        v.addWidget(self.lbl_status)
        self.lbl_hint = QLabel("登录页会在浏览器中打开；登录完成后本窗口会自动识别。")
        self.lbl_hint.setWordWrap(True)
        v.addWidget(self.lbl_hint)
        v.addStretch(1)
        self.btn_cancel = QPushButton("取消")
        self.btn_cancel.clicked.connect(self.reject)
        v.addWidget(self.btn_cancel)

    def start(self) -> bool:
        try:
            self._session = self._client.start()
        except RuntimeError as exc:
            self.lbl_status.setText(f"申请失败：{exc}")
            self.btn_cancel.setText("关闭")
            return False
        webbrowser.open(self._session.auth_url)
        self.lbl_status.setText("请在浏览器中扫码登录，本窗口会自动识别…")
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._poll)
        self._timer.start(2000)
        return True

    def _poll(self) -> None:
        if self._session is None:
            return
        result = self._client.poll(self._session)
        if not result.done:
            return
        self._timer.stop()
        if result.status == "success" and result.credential is not None:
            self._credential = result.credential
            try:
                self._save(result.credential)
            except (OSError, ValueError) as exc:
                self.lbl_status.setText(f"已识别，但写入凭据库失败：{exc}")
                self.btn_cancel.setText("关闭")
                return
            self.accept()
        else:
            self.lbl_status.setText(result.error or "登录未完成，可关闭后重试")
            self.btn_cancel.setText("关闭")

    @staticmethod
    def _save(credential: dict) -> None:
        store = vault.Vault.load()
        entry = vault.Credential(
            uid=str(credential.get("uid") or ""),
            nickname=str(credential.get("nickname") or ""),
            domain=str(credential.get("domain") or ""),
            account=credential.get("account") or {},
            auth=credential.get("auth") or {},
            captured_at=int(credential.get("capturedAt") or 0),
            source=vault.SOURCE_OAUTH,
        )
        if not entry.uid:
            raise ValueError("官方返回缺少 uid")
        store.entries[entry.uid] = entry
        store.save()

    def closeEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        timer = getattr(self, "_timer", None)
        if timer is not None:
            timer.stop()
        super().closeEvent(event)

    @property
    def credential(self) -> dict | None:
        return self._credential
