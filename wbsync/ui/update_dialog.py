"""「检查更新」对话框。

只做一件事：查一次最新 Release，把当前版本、最新版本、发布说明和
GitHub 下载地址摆出来。已是最新版本时收起发布说明与两个直接下载按钮，
只留一个「去 GitHub」入口。程序内不下载、不安装，所有下载入口都指向
GitHub —— Release 页面、免安装版 exe、Setup 安装包三个链接。

启动时另有一次静默检查（见 main_window），这里则是用户主动点开，
所以每次打开都会重新查一次，避免显示过期的版本信息。

查询放在 QThread 里：网络慢或者连不上时，主界面不能跟着卡住；
失败时始终留着「去 GitHub 下载」这条手动兜底。
"""
from __future__ import annotations

import html
import re

from PySide6.QtCore import Qt, QThread, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from .. import __version__, updater
from .theme import TEXT_PRIMARY, TEXT_SECONDARY

_NOTES_LIMIT = 1600

_HEAD_RE = re.compile(r"^(#{1,6})\s+(.*)$")
_BULLET_RE = re.compile(r"^\s*[-*+]\s+(.*)$")
_BOLD_RE = re.compile(r"\*\*(.+?)\*\*")
_CODE_RE = re.compile(r"`([^`]+)`")
_LINK_RE = re.compile(r"\[([^\]]+)\]\((https?://[^)\s]+)\)")


def _inline(text: str) -> str:
    """把一行 Markdown 的行内标记转成富文本片段。

    Release 正文里会混着加粗、行内代码和链接，纯文本直接显示会把符号摊在
    脸上。这里只处理这三种，其余原样保留 —— 说明文字不该被当成富文本攻击面。
    """
    out = html.escape(text, quote=False)
    out = _BOLD_RE.sub(r"<b>\1</b>", out)
    out = _CODE_RE.sub(
        r'<span style="background:#F1F3F5;">\1</span>', out)
    out = _LINK_RE.sub(r'<a href="\2">\1</a>', out)
    return out


class _NotesView(QScrollArea):
    """发布说明的独立渲染：按行解析，逐条生成原生标签。

    不用 QTextBrowser —— 它自带文档边框和滚动条，摆在对话框里像一个嵌套的
    小窗口，字号也不跟对话框走。这里沿用对话框自己的排版：标题 13px 加粗，
    条目 12px 并带圆点，层级与 GitHub Release 页面一致，但每个控件都是原生
    的，随主题变色。
    """

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setWidgetResizable(True)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setStyleSheet("QScrollArea{background:transparent;border:none;}")
        self._body = QWidget()
        self._body.setStyleSheet("background:transparent;")
        self._box = QVBoxLayout(self._body)
        self._box.setContentsMargins(0, 0, 0, 0)
        self._box.setSpacing(7)
        self.setWidget(self._body)

    def set_text(self, text: str) -> None:
        self._clear()
        for raw in text.splitlines():
            line = raw.rstrip()
            if not line.strip():
                continue
            head = _HEAD_RE.match(line)
            bullet = _BULLET_RE.match(line)
            if head:
                lbl = self._label(_inline(head.group(2)), 13, bold=True)
                lbl.setContentsMargins(0, 3, 0, 0)
                self._box.addWidget(lbl)
            elif bullet:
                self._box.addWidget(self._bullet(_inline(bullet.group(1))))
            else:
                self._box.addWidget(self._label(_inline(line), 12))
        self._box.addStretch(1)

    def _bullet(self, rich: str) -> QWidget:
        """列表项：圆点单独占一列，正文换行后与首行文字左缘对齐。"""
        row = QWidget()
        row.setStyleSheet("background:transparent;")
        h = QHBoxLayout(row)
        h.setContentsMargins(0, 0, 0, 0)
        h.setSpacing(5)
        dot = QLabel("·")
        dot.setStyleSheet(
            f"color:{TEXT_PRIMARY};font-size:12px;background:transparent;")
        dot.setFixedWidth(5)
        dot.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft)
        h.addWidget(dot, 0)
        h.addWidget(self._label(rich, 12), 1)
        return row

    def _label(self, rich: str, size: int, *, bold: bool = False) -> QLabel:
        lbl = QLabel(rich)
        lbl.setTextFormat(Qt.TextFormat.RichText)
        lbl.setWordWrap(True)
        lbl.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse)
        lbl.setOpenExternalLinks(True)
        weight = "600" if bold else "400"
        lbl.setStyleSheet(
            f"color:{TEXT_PRIMARY};font-size:{size}px;font-weight:{weight};"
            "background:transparent;")
        return lbl

    def _clear(self) -> None:
        while self._box.count():
            item = self._box.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()


class _CheckWorker(QThread):
    ok = Signal(object)
    bad = Signal(str)

    def run(self) -> None:  # noqa: D102 - QThread 入口
        try:
            self.ok.emit(updater.fetch_latest())
        except Exception as exc:  # noqa: BLE001 - 任何异常都要变成界面上的一句话
            self.bad.emit(str(exc) or type(exc).__name__)


class UpdateDialog(QDialog):
    """查一次最新版本，然后把人送到 GitHub 下载。"""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("检查更新")
        self.resize(560, 400)
        self._info: updater.ReleaseInfo | None = None
        self._checker: _CheckWorker | None = None

        root = QVBoxLayout(self)
        root.setContentsMargins(24, 20, 24, 18)
        root.setSpacing(12)

        self.lbl_current = QLabel(f"当前版本  v{__version__}")
        self.lbl_current.setStyleSheet(f"color: {TEXT_SECONDARY}; font-size: 12px;")
        root.addWidget(self.lbl_current)

        self.lbl_state = QLabel("正在检查更新…")
        self.lbl_state.setWordWrap(True)
        self.lbl_state.setStyleSheet(f"color: {TEXT_PRIMARY}; font-size: 15px;")
        root.addWidget(self.lbl_state)

        self.lbl_detail = QLabel("")
        self.lbl_detail.setWordWrap(True)
        self.lbl_detail.setStyleSheet(f"color: {TEXT_SECONDARY}; font-size: 12px;")
        root.addWidget(self.lbl_detail)

        self.notes = _NotesView()
        self.notes.setVisible(False)
        root.addWidget(self.notes, 1)

        row = QHBoxLayout()
        row.setSpacing(8)
        # 三个入口都是 GitHub 官方地址：想自己挑版本/看说明去 Release 页，
        # 想直接拿文件就点对应附件。
        self.btn_page = QPushButton("去 GitHub 下载")
        self.btn_page.setObjectName("Primary")
        self.btn_page.setVisible(False)
        self.btn_page.clicked.connect(self._open_page)
        row.addWidget(self.btn_page)

        self.btn_portable = QPushButton("免安装版 exe")
        self.btn_portable.setVisible(False)
        self.btn_portable.clicked.connect(self._open_portable)
        row.addWidget(self.btn_portable)

        self.btn_setup = QPushButton("安装包 Setup")
        self.btn_setup.setVisible(False)
        self.btn_setup.clicked.connect(self._open_setup)
        row.addWidget(self.btn_setup)

        self.btn_retry = QPushButton("重试")
        self.btn_retry.setVisible(False)
        self.btn_retry.clicked.connect(self._check)
        row.addWidget(self.btn_retry)

        row.addStretch(1)
        self.btn_close = QPushButton("关闭")
        self.btn_close.clicked.connect(self.reject)
        row.addWidget(self.btn_close)
        root.addLayout(row)

        self._check()

    # ------------------------------------------------------------ 检查

    def _check(self) -> None:
        if self._checker is not None and self._checker.isRunning():
            return
        self._info = None
        self.lbl_state.setText("正在检查更新…")
        self.lbl_detail.setText(f"正在访问 {updater.LATEST_API}")
        self.notes.setVisible(False)
        self.btn_page.setVisible(False)
        self.btn_page.setText("去 GitHub 下载")
        self.btn_portable.setVisible(False)
        self.btn_setup.setVisible(False)
        self.btn_retry.setVisible(False)
        self.btn_close.setEnabled(True)
        self._checker = _CheckWorker(self)
        self._checker.ok.connect(self._on_checked)
        self._checker.bad.connect(self._on_check_failed)
        self._checker.start()

    def _on_checked(self, info: object) -> None:
        if not isinstance(info, updater.ReleaseInfo):  # pragma: no cover - 防御
            self._on_check_failed("检查结果格式不对。")
            return
        self._info = info

        notes: list[str] = []
        # API 撞限额时降级读的是 Atom feed，版本与直链仍可用，只说明来源。
        if info.from_fallback:
            notes.append("版本信息来自备用来源（GitHub 接口暂时不可用）。")

        local = updater.parse_version(__version__) or (0, 0, 0)
        # 已是最新时不再铺发布说明和直接下载按钮，只留 GitHub 一个出口；
        # 有新版本（或标签无法比较）才展示完整说明与两个附件入口。
        is_latest = info.version is not None and not updater.is_newer(info.version, local)

        self.btn_page.setVisible(True)
        self.btn_portable.setVisible(not is_latest and bool(info.portable_url))
        self.btn_setup.setVisible(not is_latest and bool(info.installer_url))
        self.notes.setVisible(not is_latest)
        if not is_latest:
            # 发布说明是 Markdown（标题 + 列表）。交给 _NotesView 自己按行渲染，
            # 不嵌浏览控件：标题、条目跟着对话框的字号和颜色走。
            notes_text = info.notes[:_NOTES_LIMIT].strip() or "这个版本没有写发布说明。"
            self.notes.set_text(notes_text)

        if updater.is_newer(info.version, local):
            label = info.version and ".".join(str(x) for x in info.version)
            self.btn_page.setText("去 GitHub 下载")
            self.lbl_state.setText(f"发现新版本 v{label or info.tag}")
            self.lbl_detail.setText(
                " ".join(notes + ["到 GitHub 下载：Release 页面可选版本，两个附件直接取文件。"])
            )
        elif info.version is None:
            self.btn_page.setText("去 GitHub 下载")
            self.lbl_state.setText(f"最新版本：{info.tag}")
            self.lbl_detail.setText(
                " ".join(notes + ["这个标签不是数字版本号，无法自动比较，可以到 Release 页面确认。"])
            )
        else:
            self.btn_page.setText("去 GitHub")
            self.lbl_state.setText(f"已是最新版本 v{__version__}")
            # 程序内没有挑旧版本的入口，别在文案里许诺一个到不了的地方
            self.lbl_detail.setText(" ".join(notes) or "无需更新，当前就是最新版本。")

    def _on_check_failed(self, reason: str) -> None:
        self.lbl_state.setText("检查更新没成功")
        self.lbl_detail.setText(reason)
        self.notes.setVisible(False)
        self.btn_portable.setVisible(False)
        self.btn_setup.setVisible(False)
        self.btn_retry.setVisible(True)
        # 查不到版本也照样能去 GitHub，手动兜底始终在。
        self.btn_page.setVisible(True)

    # ------------------------------------------------------------ 外部入口

    def _open(self, url: str) -> None:
        QDesktopServices.openUrl(QUrl(url))

    def _open_page(self) -> None:
        url = self._info.page_url if self._info else updater.RELEASES_PAGE
        self._open(url)

    def _open_portable(self) -> None:
        if self._info is not None and self._info.portable_url:
            self._open(self._info.portable_url)

    def _open_setup(self) -> None:
        if self._info is not None and self._info.installer_url:
            self._open(self._info.installer_url)

    def closeEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        if self._checker is not None and self._checker.isRunning():
            self._checker.wait(3000)
        super().closeEvent(event)
