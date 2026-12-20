"""添加账号方式选择对话框 —— 对齐参考项目的三种添加方式。

三种方式：
  1. 官方 OAuth 登录（主路径）：浏览器完成官方授权，不依赖客户端运行；
  2. 从客户端导入：读取客户端当前正在使用的登录态并入库；
  3. 导入备份文件：从导出的 JSON 账号备份批量恢复。

先在本对话框选方式，再进入对应流程；未检测到客户端时「从客户端导入」置灰
并说明原因，而不是让人点下去才报错。
"""
from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QMouseEvent
from PySide6.QtWidgets import (
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
)

from . import icons, theme


class _OptionCard(QFrame):
    """一张可点的添加方式卡（图标 + 标题 + 说明 + 右箭头）。"""

    clicked = Signal(str)

    def __init__(
        self,
        key: str,
        icon_kind: str,
        title: str,
        desc: str,
        *,
        enabled: bool = True,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.key = key
        self._enabled = enabled
        self.setObjectName("AddOptionCard")
        self.setProperty("disabled", "false" if enabled else "true")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setMinimumHeight(70)
        if enabled:
            self.setCursor(Qt.CursorShape.PointingHandCursor)

        row = QHBoxLayout(self)
        row.setContentsMargins(14, 12, 14, 12)
        row.setSpacing(12)

        icon_box = QLabel()
        icon_box.setFixedSize(34, 34)
        icon_box.setAlignment(Qt.AlignmentFlag.AlignCenter)
        icon_box.setPixmap(
            icons.glyph(icon_kind, theme.PRIMARY if enabled else theme.TEXT_TERTIARY, 18)
        )
        icon_box.setStyleSheet(
            f"background:{theme.PRIMARY_SOFT if enabled else theme.BG_BAND};"
            f"border-radius:9px;"
        )
        row.addWidget(icon_box, 0, Qt.AlignmentFlag.AlignVCenter)

        body = QVBoxLayout()
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(3)
        self.title = QLabel(title)
        self.title.setStyleSheet(
            f"font-size:13px;font-weight:600;color:"
            f"{theme.TEXT_PRIMARY if enabled else theme.TEXT_TERTIARY};"
        )
        self.desc = QLabel(desc)
        self.desc.setWordWrap(True)
        self.desc.setStyleSheet(
            f"font-size:12px;color:"
            f"{theme.TEXT_SECONDARY if enabled else theme.TEXT_TERTIARY};"
        )
        body.addWidget(self.title)
        body.addWidget(self.desc)
        row.addLayout(body, 1)

        arrow = QLabel("›")
        arrow.setStyleSheet(
            f"font-size:18px;color:"
            f"{theme.TEXT_TERTIARY if enabled else theme.BORDER};"
        )
        row.addWidget(arrow, 0, Qt.AlignmentFlag.AlignVCenter)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:  # noqa: N802 - Qt 命名
        if self._enabled and event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit(self.key)
            return
        super().mouseReleaseEvent(event)


class AddAccountDialog(QDialog):
    """“添加账号”方式选择：三种方式各占一张卡。"""

    oauth = "oauth"
    client = "client"
    backup = "backup"

    def __init__(self, parent=None, *, client_installed: bool = True) -> None:
        super().__init__(parent)
        self.setWindowTitle("添加账号")
        self.setMinimumWidth(440)
        self.setModal(True)
        self.choice = ""
        self._client_installed = bool(client_installed)
        self._build()

    def _build(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(20, 18, 20, 16)
        root.setSpacing(12)

        head = QVBoxLayout()
        head.setSpacing(4)
        title = QLabel("添加账号")
        title.setStyleSheet(
            f"font-size:16px;font-weight:600;color:{theme.TEXT_PRIMARY};"
        )
        sub = QLabel("选择一种方式把账号加入本机凭据库。添加后可在账号页查看与切换。")
        sub.setWordWrap(True)
        sub.setStyleSheet(f"font-size:12px;color:{theme.TEXT_SECONDARY};")
        head.addWidget(title)
        head.addWidget(sub)
        root.addLayout(head)

        cards = QVBoxLayout()
        cards.setSpacing(9)
        self.card_oauth = _OptionCard(
            self.oauth,
            "person",
            "官方 OAuth 登录（推荐）",
            "在浏览器打开官方授权页完成登录，自动收进本机凭据库；"
            "不需要启动或关闭 WorkBuddy 客户端。",
        )
        self.card_client = _OptionCard(
            self.client,
            "inbox_down",
            "从客户端导入",
            "读取 WorkBuddy 客户端当前正在使用的登录态，把正在登录的账号加进来。",
            enabled=self._client_installed,
        )
        if not self._client_installed:
            self.card_client.desc.setText(
                "当前未检测到 WorkBuddy 客户端，无法读取客户端登录态；"
                "可改用官方 OAuth 登录。"
            )
        self.card_backup = _OptionCard(
            self.backup,
            "backup",
            "导入备份文件",
            "从导出的 JSON 账号备份批量恢复账号，导入前可预览并勾选。",
        )
        for card in (self.card_oauth, self.card_client, self.card_backup):
            card.clicked.connect(self._pick)
            cards.addWidget(card)
        root.addLayout(cards)

        note = QLabel(
            "三种方式都只写入本机凭据库，不会自动改写客户端认证文件；"
            "真正切换账号时才会写入。"
        )
        note.setWordWrap(True)
        note.setStyleSheet(f"font-size:12px;color:{theme.TEXT_TERTIARY};")
        root.addWidget(note)
        root.addStretch(1)

        foot = QHBoxLayout()
        foot.addStretch(1)
        btn_cancel = QPushButton("取消")
        btn_cancel.clicked.connect(self.reject)
        foot.addWidget(btn_cancel)
        root.addLayout(foot)

        self.setStyleSheet(
            f"""
            QFrame#AddOptionCard {{
                background: {theme.BG_CARD};
                border: 1px solid {theme.BORDER};
                border-radius: 10px;
            }}
            QFrame#AddOptionCard:hover {{
                background: {theme.PRIMARY_TINT};
                border-color: {theme.PRIMARY};
            }}
            QFrame#AddOptionCard[disabled="true"] {{
                background: {theme.BG_BAND};
                border-color: {theme.BORDER_HAIR};
            }}
            """
        )

    def _pick(self, key: str) -> None:
        self.choice = key
        self.accept()
