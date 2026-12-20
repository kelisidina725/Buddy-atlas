"""客户端原生扫码登录引导对话框。

流程（P1-1）：
  1. 后台线程触发 `native_login.trigger_native_login`：保存当前账号凭据 →
     备份并清走认证文件 → 关闭 WorkBuddy → 打开客户端登录页；
  2. 定时轮询 `native_login.capture_ready`：客户端自己完成扫码登录并写出
     加密信封快照后，由 `vault.capture_current` 采集进凭据库；
  3. 成功返回凭据；超时 / 扫错账号 / 触发失败都在窗口内说明。

不在界面层签发或写入任何凭据；日志与界面都不显示 token / refreshToken /
qimei36 / nonce 等敏感值。
"""
from __future__ import annotations

import time

from PySide6.QtCore import Qt, QThread, QTimer, Signal
from PySide6.QtWidgets import QDialog, QLabel, QPushButton, QVBoxLayout

from .. import native_login, vault


class _TriggerWorker(QThread):
    """后台执行「关客户端 → 打开登录页」，避免关闭等待期间界面卡死。"""

    done = Signal(object)
    failed = Signal(str)

    def run(self) -> None:  # noqa: D102 - QThread 入口
        try:
            self.done.emit(native_login.trigger_native_login())
        except Exception as exc:  # noqa: BLE001 - 后台异常必须回传界面
            self.failed.emit(f"{type(exc).__name__}: {exc}")


class NativeLoginDialog(QDialog):
    """引导用户在 WorkBuddy 客户端内扫码登录，并等待采集信封快照。"""

    def __init__(self, target_uid: str = "", parent=None) -> None:
        super().__init__(parent)
        self._target_uid = target_uid or ""
        self._credential: vault.Credential | None = None
        self._trigger: _TriggerWorker | None = None
        self._timer: QTimer | None = None
        self._started = False
        self._poll_started = 0.0
        # 触发结果留底：用户取消 / 超时后要据此把原登录态放回去，
        # 否则他会被静默登出，还得自己重新扫一次码。
        self._outcome: native_login.TriggerOutcome | None = None
        self._closed_note = ""
        self.setWindowTitle("在 WorkBuddy 客户端扫码登录")
        self.setMinimumWidth(460)
        self.setModal(True)
        self._build()

    def _build(self) -> None:
        v = QVBoxLayout(self)
        v.setContentsMargins(18, 16, 18, 14)
        v.setSpacing(10)

        self.lbl_status = QLabel("准备中…")
        self.lbl_status.setWordWrap(True)
        self.lbl_status.setAlignment(Qt.AlignmentFlag.AlignLeft)
        v.addWidget(self.lbl_status)

        self.lbl_hint = QLabel(
            "本工具只引导 WorkBuddy 客户端自己完成原生扫码登录，并采集客户端写出的"
            "加密信封快照（source=client）；不会把软件签发的明文凭据写入认证文件。"
        )
        self.lbl_hint.setWordWrap(True)
        v.addWidget(self.lbl_hint)

        if self._target_uid:
            self.lbl_target = QLabel(
                f"目标账号编号：{self._target_uid[:8]}…（必须用这个账号扫码）"
            )
            self.lbl_target.setWordWrap(True)
            v.addWidget(self.lbl_target)
        v.addStretch(1)

        self.btn_cancel = QPushButton("取消")
        self.btn_cancel.clicked.connect(self.reject)
        v.addWidget(self.btn_cancel, 0, Qt.AlignmentFlag.AlignRight)

    @property
    def credential(self) -> vault.Credential | None:
        return self._credential

    # ------------------------------------------------------------ 启动
    def showEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        super().showEvent(event)
        if not self._started:
            self._started = True
            QTimer.singleShot(0, self._start_trigger)

    def _start_trigger(self) -> None:
        self._set_busy("正在保存当前账号、关闭 WorkBuddy 并打开客户端登录页…")
        worker = _TriggerWorker(self)
        worker.done.connect(self._on_trigger_done)
        worker.failed.connect(self._on_trigger_failed)
        self._trigger = worker
        worker.start()

    def _set_busy(self, text: str) -> None:
        self.lbl_status.setText(text)
        self.btn_cancel.setEnabled(False)
        self.btn_cancel.setText("正在准备…")

    def _set_idle(self, text: str, button: str = "关闭") -> None:
        self.lbl_status.setText(text)
        self.btn_cancel.setEnabled(True)
        self.btn_cancel.setText(button)

    def _on_trigger_failed(self, message: str) -> None:
        self._set_idle(f"触发客户端登录页失败：{message}")

    def _on_trigger_done(self, outcome: native_login.TriggerOutcome) -> None:
        if not outcome.ok:
            self._set_idle(outcome.message or "触发客户端登录页失败")
            return
        self._outcome = outcome
        self.btn_cancel.setEnabled(True)
        self.btn_cancel.setText("取消")
        self.lbl_status.setText(
            "已打开 WorkBuddy 登录页。请在客户端中用"
            + ("目标账号" if self._target_uid else "要添加的账号")
            + "扫码登录，本窗口会自动识别并采集加密信封快照…"
        )
        self._poll_started = time.monotonic()
        if self._timer is None:
            self._timer = QTimer(self)
            self._timer.setInterval(int(native_login.NATIVE_LOGIN_POLL * 1000))
            self._timer.timeout.connect(self._poll)
        self._timer.start()

    # ------------------------------------------------------------ 轮询采集
    def _poll(self) -> None:
        status, cred = native_login.capture_ready(expect_uid=self._target_uid)
        if status == "ok" and cred is not None:
            if self._timer is not None:
                self._timer.stop()
            self._credential = cred
            self.accept()
            return

        elapsed = time.monotonic() - self._poll_started
        if elapsed >= native_login.NATIVE_LOGIN_TIMEOUT:
            if self._timer is not None:
                self._timer.stop()
            self._set_idle(
                "等待扫码登录超时。请关闭本窗口后重新点「在客户端扫码登录…」再试；"
                "如果已经扫码完成，也可以直接关闭，本工具会在后台采集登录态。"
            )
            return

        remain = max(0, int(native_login.NATIVE_LOGIN_TIMEOUT - elapsed))
        if status == "wrong_uid":
            if self._timer is not None:
                self._timer.stop()
            short = cred.uid[:8] if cred is not None else "未知"
            self._set_idle(
                f"检测到客户端登录的是其他账号（{short}…），不是所选目标账号。\n"
                "请关闭本窗口，在 WorkBuddy 里退出该账号后重新点「在客户端扫码登录…」，"
                "用目标账号扫码。"
            )
            return
        if status == "plaintext":
            self.lbl_status.setText(
                f"客户端正在写入登录态，等待生成加密信封快照…（剩余约 {remain} 秒）"
            )
            return
        if status == "not_native":
            self.lbl_status.setText(
                f"已读到认证文件，但还不是客户端原生信封快照，继续等待…（剩余约 {remain} 秒）"
            )
            return
        if status == "missing":
            self.lbl_status.setText(
                f"等待你在 WorkBuddy 客户端中扫码登录…（剩余约 {remain} 秒）"
            )
            return
        self.lbl_status.setText(f"等待客户端完成原生登录…（剩余约 {remain} 秒）")

    # ------------------------------------------------------------ 关闭保护
    def _trigger_running(self) -> bool:
        worker = self._trigger
        return worker is not None and worker.isRunning()

    def _stop_timer(self) -> None:
        if self._timer is not None:
            self._timer.stop()

    def _restore_on_abort(self) -> None:
        """放弃扫码时把原登录态放回去：取消不等于让用户白白被登出。"""
        if self._credential is not None or self._outcome is None:
            return
        ok, note = native_login.restore_auth_after_cancel(
            self._outcome, relaunch=native_login.closeflow.restart
        )
        self._closed_note = note if not ok else ""

    def reject(self) -> None:  # noqa: D102 - 覆盖 QDialog
        if self._trigger_running():
            return
        self._stop_timer()
        self._restore_on_abort()
        super().reject()

    def closeEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        if self._trigger_running():
            # 触发线程还在关闭 / 拉起客户端，强关窗口会导致线程随对象销毁
            event.ignore()
            return
        self._stop_timer()
        self._restore_on_abort()
        super().closeEvent(event)

    @property
    def abort_note(self) -> str:
        """取消时若没能恢复登录态，这里是要转告用户的那句话。"""
        return self._closed_note
