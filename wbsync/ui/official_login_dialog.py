"""官方 OAuth 登录对话框 —— 系统浏览器打开授权页，纯 QWidget 轮询识别。

不依赖 QtWebEngine：打包体积与既有裁剪策略保持不变。
只在用户主动打开本对话框时联网；不自动写官方认证文件。

## 定位

「添加账号」抽屉的第一张卡（官方 OAuth 登录）与切换向导底部入口打开本对话框。
浏览器完成授权后，凭据由 `official_login` 轮询取回并以 `source=oauth` 写入本机
凭据库；同 uid 以新凭据覆盖旧记录并清除失效标记（对齐参考项目）。

浏览器没自动弹出或用户关了页面时，对话框里的「重新打开登录页」可再次打开。
"""
from __future__ import annotations

import webbrowser

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import QDialog, QHBoxLayout, QLabel, QPushButton, QVBoxLayout

from .. import official_login, vault


class OfficialLoginDialog(QDialog):
    def __init__(self, parent=None, base=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("官方 OAuth 登录")
        self.setMinimumWidth(440)
        self.setModal(True)
        self._base = base
        self._client = official_login.OfficialLogin()
        self._session: official_login.LoginSession | None = None
        self._credential: dict | None = None
        self._save_result = ""
        self._start_error = ""
        self._build()

    def _build(self) -> None:
        v = QVBoxLayout(self)
        v.setContentsMargins(18, 16, 18, 14)
        v.setSpacing(10)
        self.lbl_status = QLabel("正在向官方申请登录…")
        self.lbl_status.setWordWrap(True)
        self.lbl_status.setAlignment(Qt.AlignmentFlag.AlignLeft)
        v.addWidget(self.lbl_status)
        self.lbl_hint = QLabel(
            "登录页会在浏览器中打开；登录完成后本窗口会自动识别并写入本机凭据库。\n"
            "不需要启动或关闭 WorkBuddy 客户端；如浏览器未打开或页面被关闭，"
            "可点下方「重新打开登录页」。"
        )
        self.lbl_hint.setWordWrap(True)
        v.addWidget(self.lbl_hint)
        v.addStretch(1)

        row = QHBoxLayout()
        row.addStretch(1)
        self.btn_reopen = QPushButton("重新打开登录页")
        self.btn_reopen.setEnabled(False)
        self.btn_reopen.clicked.connect(self._reopen_auth_page)
        row.addWidget(self.btn_reopen)
        self.btn_cancel = QPushButton("取消")
        self.btn_cancel.clicked.connect(self.reject)
        row.addWidget(self.btn_cancel)
        v.addLayout(row)

    def start(self) -> bool:
        self._start_error = ""
        try:
            self._session = self._client.start()
        except RuntimeError as exc:
            self._start_error = str(exc)
            self.lbl_status.setText(f"申请失败：{exc}")
            self.btn_cancel.setText("关闭")
            return False
        webbrowser.open(self._session.auth_url)
        self.btn_reopen.setEnabled(True)
        self.lbl_status.setText("请在浏览器中完成登录，本窗口会自动识别…")
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._poll)
        self._timer.start(2000)
        return True

    def _reopen_auth_page(self) -> None:
        if self._session is not None:
            webbrowser.open(self._session.auth_url)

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
                self._save_result = self._save(result.credential, self._base)
            except (OSError, ValueError) as exc:
                self.lbl_status.setText(f"已识别，但写入凭据库失败：{exc}")
                self.btn_cancel.setText("关闭")
                return
            self.accept()
        else:
            self.lbl_status.setText(result.error or "登录未完成，可关闭后重试")
            self.btn_reopen.setEnabled(True)
            self.btn_cancel.setText("关闭")

    @staticmethod
    def _save(credential: dict, base=None) -> str:
        """写入凭据库（同 uid 覆盖，清除 needs_relogin），返回 `saved`。"""
        store = vault.Vault.load(base)
        entry = vault.Credential(
            uid=str(credential.get("uid") or ""),
            nickname=str(credential.get("nickname") or ""),
            domain=str(credential.get("domain") or ""),
            account=credential.get("account") or {},
            auth=credential.get("auth") or {},
            accounts=[
                dict(item) for item in (credential.get("accounts") or [])
                if isinstance(item, dict)
            ],
            all_accounts=[
                dict(item) for item in (credential.get("allAccounts") or [])
                if isinstance(item, dict)
            ],
            captured_at=int(credential.get("capturedAt") or 0),
            source=vault.SOURCE_OAUTH,
        )
        if not entry.uid:
            raise ValueError("官方返回缺少 uid")
        existing = store.get(entry.uid)
        if existing is not None:
            if not entry.nickname:
                entry.nickname = existing.nickname
            if not entry.domain:
                entry.domain = existing.domain
        store.entries[entry.uid] = entry
        store.save()
        return "saved"

    def closeEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        timer = getattr(self, "_timer", None)
        if timer is not None:
            timer.stop()
        super().closeEvent(event)

    @property
    def credential(self) -> dict | None:
        return self._credential

    @property
    def save_result(self) -> str:
        return self._save_result

    @property
    def start_error(self) -> str:
        """发起登录失败的原因（start() 返回 False 时供调用方提示）。"""
        return self._start_error
