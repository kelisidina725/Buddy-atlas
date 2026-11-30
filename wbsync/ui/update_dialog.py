"""「检查更新」对话框。

两个动作按用户实际想做的事分开：想直接拿新版就点「下载新版」，想先看
发布说明或翻历史版本就点「打开 Release 页面」。下载只写到用户自己选的
位置，不自动覆盖正在运行的 exe。

更新渠道有两条：免安装版（单文件 exe，覆盖即升级）与安装版（Setup 安装包，
重跑即就地升级）。默认渠道由程序自己的装法判断 —— 从
`%LOCALAPPDATA%/Programs/Buddy-atlas` 里跑起来的就是安装版 —— 也可以在
对话框里手动切换。

查询和下载都放在 QThread 里。网络慢或者连不上时，主界面不能跟着卡住；
失败时始终留着「打开 Release 页面」这条手动兜底。
"""
from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QThread, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QTextBrowser,
    QVBoxLayout,
)

from .. import __version__, updater
from .theme import TEXT_PRIMARY, TEXT_SECONDARY

_NOTES_LIMIT = 1600


class _CheckWorker(QThread):
    ok = Signal(object)
    bad = Signal(str)

    def __init__(self, channel: str, parent=None) -> None:
        super().__init__(parent)
        self.channel = channel

    def run(self) -> None:  # noqa: D102 - QThread 入口
        try:
            self.ok.emit(updater.fetch_latest(channel=self.channel))
        except Exception as exc:  # noqa: BLE001 - 任何异常都要变成界面上的一句话
            self.bad.emit(str(exc) or type(exc).__name__)


class _DownloadWorker(QThread):
    progressed = Signal(int, int)
    ok = Signal(str)
    bad = Signal(str)

    def __init__(self, info: updater.ReleaseInfo, dest: Path, parent=None) -> None:
        super().__init__(parent)
        self.info = info
        self.dest = dest
        self._cancel = False

    def cancel(self) -> None:
        self._cancel = True

    def run(self) -> None:  # noqa: D102 - QThread 入口
        try:
            path = updater.download_file(
                self.info,
                self.dest,
                progress=lambda done, total: self.progressed.emit(done, total),
                cancelled=lambda: self._cancel,
            )
            self.ok.emit(str(path))
        except Exception as exc:  # noqa: BLE001
            self.bad.emit(str(exc) or type(exc).__name__)


class UpdateDialog(QDialog):
    """查一次最新版本，然后决定要不要下载。

    只在用户点开这个对话框时才联网，启动程序、盘点、导入导出都不触发。
    """

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("检查更新")
        self.resize(560, 440)
        self._info: updater.ReleaseInfo | None = None
        self._checker: _CheckWorker | None = None
        self._downloader: _DownloadWorker | None = None
        self._saved: Path | None = None
        self._channel = updater.detect_channel()
        self._pending_recheck = False

        root = QVBoxLayout(self)
        root.setContentsMargins(24, 20, 24, 18)
        root.setSpacing(12)

        self.lbl_current = QLabel(f"当前版本  v{__version__}")
        self.lbl_current.setStyleSheet(f"color: {TEXT_SECONDARY}; font-size: 12px;")
        root.addWidget(self.lbl_current)

        # 更新渠道：默认跟着当前装法走，允许手动换（想从免安装版转成安装版，
        # 或反过来，都从这里选一次即可）。
        row_channel = QHBoxLayout()
        row_channel.setSpacing(8)
        self.lbl_channel = QLabel("更新渠道")
        self.lbl_channel.setStyleSheet(f"color: {TEXT_SECONDARY}; font-size: 12px;")
        row_channel.addWidget(self.lbl_channel)

        self.combo_channel = QComboBox()
        for key in (updater.CHANNEL_PORTABLE, updater.CHANNEL_INSTALLER):
            self.combo_channel.addItem(updater.CHANNEL_LABELS[key], key)
        self.combo_channel.setCurrentIndex(
            1 if self._channel == updater.CHANNEL_INSTALLER else 0
        )
        self.combo_channel.setStyleSheet("font-size: 12px;")
        self.combo_channel.currentIndexChanged.connect(self._on_channel_changed)
        row_channel.addWidget(self.combo_channel)

        self.lbl_channel_hint = QLabel("")
        self.lbl_channel_hint.setStyleSheet(f"color: {TEXT_SECONDARY}; font-size: 11px;")
        self.lbl_channel_hint.setWordWrap(True)
        row_channel.addWidget(self.lbl_channel_hint, 1)
        root.addLayout(row_channel)

        self.lbl_state = QLabel("正在检查更新…")
        self.lbl_state.setWordWrap(True)
        self.lbl_state.setStyleSheet(f"color: {TEXT_PRIMARY}; font-size: 15px;")
        root.addWidget(self.lbl_state)

        self.lbl_detail = QLabel("")
        self.lbl_detail.setWordWrap(True)
        self.lbl_detail.setStyleSheet(f"color: {TEXT_SECONDARY}; font-size: 12px;")
        root.addWidget(self.lbl_detail)

        self.notes = QTextBrowser()
        self.notes.setReadOnly(True)
        self.notes.setOpenExternalLinks(False)
        self.notes.setPlainText("")
        self.notes.setVisible(False)
        root.addWidget(self.notes, 1)

        self.progress = QProgressBar()
        self.progress.setVisible(False)
        self.progress.setRange(0, 0)
        root.addWidget(self.progress)

        row = QHBoxLayout()
        row.setSpacing(8)
        self.btn_download = QPushButton("下载新版")
        self.btn_download.setObjectName("Primary")
        self.btn_download.setVisible(False)
        self.btn_download.clicked.connect(self._start_download)
        row.addWidget(self.btn_download)

        self.btn_page = QPushButton("打开 Release 页面")
        self.btn_page.clicked.connect(self._open_page)
        row.addWidget(self.btn_page)

        # 国内拉 GitHub 附件常常只有几十 KB/s。程序内下载慢的时候，
        # 把直链交给浏览器往往更快，也不至于让人对着进度条干等。
        self.btn_browser = QPushButton("用浏览器下载")
        self.btn_browser.setVisible(False)
        self.btn_browser.clicked.connect(self._open_asset)
        row.addWidget(self.btn_browser)

        self.btn_folder = QPushButton("打开所在文件夹")
        self.btn_folder.setVisible(False)
        self.btn_folder.clicked.connect(self._open_folder)
        row.addWidget(self.btn_folder)

        # 安装版渠道下载完就是安装包，直接跑起来即可升级（会沿用原目录）
        self.btn_run = QPushButton("运行安装包")
        self.btn_run.setObjectName("Primary")
        self.btn_run.setVisible(False)
        self.btn_run.clicked.connect(self._run_installer)
        row.addWidget(self.btn_run)

        self.btn_retry = QPushButton("重试")
        self.btn_retry.setVisible(False)
        self.btn_retry.clicked.connect(self._check)
        row.addWidget(self.btn_retry)

        self.btn_cancel = QPushButton("取消下载")
        self.btn_cancel.setVisible(False)
        self.btn_cancel.clicked.connect(self._cancel_download)
        row.addWidget(self.btn_cancel)

        row.addStretch(1)
        self.btn_close = QPushButton("关闭")
        self.btn_close.clicked.connect(self.reject)
        row.addWidget(self.btn_close)
        root.addLayout(row)

        self._check()

    # ------------------------------------------------------------ 检查

    def _current_channel(self) -> str:
        data = self.combo_channel.currentData()
        return str(data or updater.CHANNEL_PORTABLE)

    @staticmethod
    def _channel_hint(channel: str) -> str:
        if channel == updater.CHANNEL_INSTALLER:
            return "下载安装包，运行后沿用当前安装目录就地升级。"
        return "下载单文件 exe，关掉程序后覆盖同名文件即可。"

    def _on_channel_changed(self, _index: int) -> None:
        channel = self._current_channel()
        if channel == self._channel:
            return
        self._channel = channel
        self.lbl_channel_hint.setText(self._channel_hint(channel))
        # 换渠道要重新取该渠道的附件元数据（大小、SHA256 都不一样）
        self._check()

    def _check(self) -> None:
        if self._checker is not None and self._checker.isRunning():
            # 正在查的时候切了渠道：等这次回来再按新渠道重查，别用旧渠道的
            # 结果去填新渠道的界面（否则会误报「该版本没有这条渠道的附件」）。
            self._pending_recheck = True
            return
        self._pending_recheck = False
        self._info = None
        self._saved = None
        channel = self._channel
        self.lbl_channel_hint.setText(self._channel_hint(channel))
        self.lbl_state.setText("正在检查更新…")
        self.lbl_detail.setText(f"正在访问 {updater.LATEST_API}")
        self.notes.setVisible(False)
        self.progress.setVisible(False)
        self.btn_download.setVisible(False)
        self.btn_browser.setVisible(False)
        self.btn_folder.setVisible(False)
        self.btn_retry.setVisible(False)
        self.btn_cancel.setVisible(False)
        self.btn_run.setVisible(False)
        self.btn_close.setEnabled(True)
        self._checker = _CheckWorker(channel, self)
        self._checker.ok.connect(self._on_checked)
        self._checker.bad.connect(self._on_check_failed)
        self._checker.start()

    def _on_checked(self, info: object) -> None:
        if self._pending_recheck:
            # 结果属于上一个渠道，丢弃后按当前渠道重查
            self._pending_recheck = False
            self._check()
            return
        if not isinstance(info, updater.ReleaseInfo):  # pragma: no cover - 防御
            self._on_check_failed("检查结果格式不对。")
            return
        requested = self._channel
        self._info = info
        # 发布说明是 Markdown（标题、列表、加粗）。按纯文本显示会把 ** 和 ###
        # 原样摊在界面上，这里交给 QTextBrowser 自己渲染；老版 Qt 没有
        # setMarkdown 时退回纯文本。
        notes_text = info.notes[:_NOTES_LIMIT].strip() or "这个版本没有写发布说明。"
        try:
            self.notes.setMarkdown(notes_text)
        except AttributeError:  # pragma: no cover - 老 Qt
            self.notes.setPlainText(notes_text)
        self.notes.setVisible(True)

        notes: list[str] = []
        # API 撞限额时降级读的是 Atom feed，没有附件直链，无法在程序内下载。
        # 说清来源与原因，并把下载入口改成打开 Release 页面，避免按钮误导。
        if info.from_fallback:
            notes.append("版本信息来自备用来源（GitHub 接口暂时不可用），请在 Release 页面下载。")
        # 该版本没挂当前渠道的附件时，updater 已换另一条渠道兜底，这里同步下拉框
        if info.channel != requested:
            notes.append(
                f"这个版本没有提供{updater.CHANNEL_LABELS.get(requested, requested)}，"
                f"已改用{updater.CHANNEL_LABELS.get(info.channel, info.channel)}。"
            )
            self._channel = info.channel
            self.combo_channel.blockSignals(True)
            self.combo_channel.setCurrentIndex(
                1 if info.channel == updater.CHANNEL_INSTALLER else 0
            )
            self.combo_channel.blockSignals(False)

        self.lbl_channel_hint.setText(self._channel_hint(self._channel))

        local = updater.parse_version(__version__) or (0, 0, 0)
        if updater.is_newer(info.version, local):
            label = info.version and ".".join(str(x) for x in info.version)
            self.lbl_state.setText(f"发现新版本 v{label or info.tag}")
            self.btn_download.setVisible(True)
            self.btn_download.setEnabled(True)
            if info.from_fallback:
                self.btn_download.setText("前往 Release 页面下载")
            elif info.channel == updater.CHANNEL_INSTALLER:
                self.btn_download.setText(
                    f"下载安装包（{updater.format_size(info.asset_size)}）"
                    if info.asset_size else "下载安装包"
                )
            else:
                self.btn_download.setText(
                    f"下载新版（{updater.format_size(info.asset_size)}）"
                    if info.asset_size else "下载新版"
                )
            self.lbl_detail.setText(" ".join(notes))
        elif info.version is None:
            self.lbl_state.setText(f"最新版本：{info.tag}")
            self.lbl_detail.setText(
                " ".join(notes + ["这个标签不是数字版本号，无法自动比较，可以到 Release 页面确认。"])
            )
        else:
            self.lbl_state.setText(f"已是最新版本 v{__version__}")
            self.lbl_detail.setText(
                " ".join(notes + ["想看历史版本或发布说明，打开 Release 页面。"])
            )

    def _on_check_failed(self, reason: str) -> None:
        if self._pending_recheck:
            self._pending_recheck = False
            self._check()
            return
        self.lbl_state.setText("检查更新没成功")
        self.lbl_detail.setText(reason)
        self.notes.setVisible(False)
        self.btn_retry.setVisible(True)

    # ------------------------------------------------------------ 下载

    def _start_download(self) -> None:
        info = self._info
        if info is None or not info.has_asset:
            self._open_page()
            return
        downloads = Path.home() / "Downloads"
        base = downloads if downloads.is_dir() else Path.home()
        dest, _ = QFileDialog.getSaveFileName(
            self, "保存新版", str(base / info.asset_name), "可执行文件 (*.exe)"
        )
        if not dest:
            return
        self._saved = None
        self.lbl_state.setText("正在下载…")
        if info.channel == updater.CHANNEL_INSTALLER:
            self.lbl_detail.setText(
                "下载完成后会核对 SHA256，随后可直接运行安装包升级。"
                "太慢就点「用浏览器下载」。"
            )
        else:
            self.lbl_detail.setText(
                "下载完成后会核对 SHA256，不会替换正在运行的程序。"
                "太慢就点「用浏览器下载」。"
            )
        self.progress.setVisible(True)
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self.btn_download.setEnabled(False)
        self.btn_page.setEnabled(False)
        self.btn_close.setEnabled(False)
        self.btn_cancel.setVisible(True)
        self.btn_cancel.setEnabled(True)
        self.btn_browser.setVisible(True)
        self.btn_retry.setVisible(False)
        self._downloader = _DownloadWorker(info, Path(dest), self)
        self._downloader.progressed.connect(self._on_progress)
        self._downloader.ok.connect(self._on_downloaded)
        self._downloader.bad.connect(self._on_download_failed)
        self._downloader.start()

    def _on_progress(self, done: int, total: int) -> None:
        if total > 0:
            self.progress.setRange(0, 100)
            self.progress.setValue(min(100, int(done * 100 / total)))
            self.lbl_state.setText(
                f"正在下载… {updater.format_size(done)} / {updater.format_size(total)}"
            )
        else:
            self.progress.setRange(0, 0)
            self.lbl_state.setText(f"正在下载… {updater.format_size(done)}")

    def _finish_download_ui(self) -> None:
        self.progress.setVisible(False)
        self.btn_cancel.setVisible(False)
        self.btn_cancel.setEnabled(True)
        self.btn_download.setEnabled(True)
        self.btn_page.setEnabled(True)
        self.btn_close.setEnabled(True)

    def _on_downloaded(self, path: str) -> None:
        self._finish_download_ui()
        self._saved = Path(path)
        self.lbl_state.setText("下载完成")
        self.btn_folder.setVisible(True)
        self.btn_download.setVisible(False)
        self.btn_browser.setVisible(False)

        info = self._info
        if info is not None and info.channel == updater.CHANNEL_INSTALLER:
            self.lbl_detail.setText(
                f"已保存到 {path}。运行安装包即可升级，会沿用当前安装目录，配置与会话不受影响。"
            )
            self.btn_run.setVisible(True)
            QMessageBox.information(
                self, "下载完成",
                f"安装包已保存到：\n{path}\n\n下载前核对过 Release 上登记的 SHA256。\n"
                "运行它即可升级：安装程序会识别当前安装并沿用原目录，"
                "用户配置与会话数据不受影响。",
            )
            return

        self.lbl_detail.setText(f"已保存到 {path}，关掉程序后手动替换即可。")
        QMessageBox.information(
            self, "下载完成",
            f"新版已保存到：\n{path}\n\n下载前核对过 Release 上登记的 SHA256。"
            "程序不会自动替换正在运行的 exe，请自行关闭后替换。",
        )

    def _on_download_failed(self, reason: str) -> None:
        self._finish_download_ui()
        self.lbl_state.setText("下载没完成")
        self.lbl_detail.setText(f"{reason} 也可以重试，或交给浏览器下载。")
        self.btn_retry.setVisible(False)
        self.btn_browser.setVisible(True)

    def _cancel_download(self) -> None:
        if self._downloader is not None:
            self._downloader.cancel()
        self.lbl_state.setText("正在取消…")
        self.btn_cancel.setEnabled(False)

    # ------------------------------------------------------------ 外部入口

    def _open_page(self) -> None:
        url = self._info.page_url if self._info else updater.RELEASES_PAGE
        QDesktopServices.openUrl(QUrl(url))

    def _open_asset(self) -> None:
        info = self._info
        url = info.asset_url if info and info.has_asset else updater.RELEASES_PAGE
        QDesktopServices.openUrl(QUrl(url))

    def _open_folder(self) -> None:
        if self._saved is not None:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(self._saved.parent)))

    def _run_installer(self) -> None:
        """直接运行刚下载的安装包。

        交给系统默认方式启动；安装程序自己会先关闭正在运行的 Buddy-atlas
        再覆盖文件，不需要这里额外处理进程。
        """
        if self._saved is None or not self._saved.is_file():
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(self._saved)))

    def closeEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        for worker in (self._downloader, self._checker):
            if worker is not None and worker.isRunning():
                if isinstance(worker, _DownloadWorker):
                    worker.cancel()
                worker.wait(3000)
        super().closeEvent(event)
