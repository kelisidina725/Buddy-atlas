"""账号页 —— 左列表 + 右详情（对齐 2026-12-06 原型）。

## 为什么从「卡片网格」改成「列表 + 详情」

卡片网格把每个账号的身份、三格统计、两个按钮横向摊开，账号一多就要滚很久，
而且每张卡都重复一遍「积分 / 会话 / 最近使用」的列名。原型的做法是
**左侧一列窄列表（只看这是谁、还剩多少）+ 右侧一块详情（到期明细、动作）**：
扫视在左、操作在右，列表能一屏装下更多账号。

## 两个「切换」仍然必须分开

    查看  —— 看谁的会话，纯界面筛选，无损、可反复（点列表行）
    登录  —— 客户端此刻是谁登录着，要关客户端、改认证文件（行内/详情按钮）

行内「当前账号」徽标表示登录身份；「查看中」表示此刻正在看谁的会话。
默认态下两者是同一个账号，所以只在分离时才把「查看中」标出来。

## 数据不是猜的

积分来自观察快照（`wbsync/credits.py`）：本机没装、文件坏了、没有对应账号，
一律显示「—」，绝不拿 0 冒充余额。逐批到期明细同理，拿不到就只说「没有明细」。
**整页只读一次快照**（`credits.read_credits()`），再分发给行与详情 —— 旧实现
每张卡各读一遍 478KB 文件，4 个账号就是 4 次解析。

会话数在点行「查看」时**按该 uid 单独只读盘一次**（`main_window.count_visible_for_uid`），
不改 `_scan_uid`、不改导出口径；数完把「待盘点」换成真实条数，失败就保留
「待盘点」，不写假 0。

## 保留下来的契约

信号、⋯ 菜单、空态、`set_accounts()` 参数、只读接口（`infos/count/card/
session_count/apply_session_count`）全部照旧；`_COLUMNS` 留作打包自检的
构造能力探针。
"""
from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMenu,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from .. import accounts as accounts_mod, checkin as checkin_mod, credits, vault
from . import icons
from .format import human_ago
from .page_base import HeadedPage
from .theme import (
    CONTENT_PADDING,
    DANGER,
    PRIMARY_TEXT,
    TEXT_MUTED,
    TEXT_SECONDARY,
    TEXT_TERTIARY,
    WARN,
    account_avatar_qss,
)

# 打包自检的构造能力探针：账号页必须还能被无参构造出来
_COLUMNS = ["积分", "会话", "最近使用"]

# 「让所有账号共用同一份数据」暂时收起 —— 它等价于跑一次「本机账号对齐」，
# 两个入口并排放在同一个菜单里，会被当成两个不同的功能；而四步向导已经把
# 选择接收账号、挑会话、确认人格与记忆都摆明了，这个开关只留下"一键"的错觉。
# 逻辑与偏好存储（uistate.load_share_data）都保留，改回 True 即恢复显示。
_SHOW_SHARE_OPTION = False

# 「本机账号对齐」入口收起 —— 它的能力已并入「切换账号」向导的
# 「补齐人格文件」一项（会话复制、长期记忆合并本就在切换流程里）。
# 逻辑、模块与 align_requested 信号接线全部保留，改回 True 即恢复入口。
_SHOW_ALIGN_OPTION = False

AVATAR_SIZE = 40
ROW_HEIGHT = 98
DETAIL_AVATAR = 46
LIST_WIDTH = 360
EXPIRE_ROWS = 7


def _clear_layout(layout) -> None:
    """清空一个布局里的控件（重建到期列表、重建账号行时用）。

    ★ 必须先 hide() 再 setParent(None)：
      setParent(None) 会把控件变成**顶层窗口**，而 deleteLater() 只是排队，
      要等事件循环回到主循环才真正销毁。中间这段时间它已经是一个带标题栏的
      独立窗口了 —— 一旦此刻有重绘/样式重算，屏幕上就会闪出一批小窗口
      （实测一次刷新闪 7 个，正好是到期明细的行数）。
      hide() 先把显示状态切断，再解除父子，窗口就不会成像。
    """
    while layout.count():
        item = layout.takeAt(0)
        widget = item.widget()
        if widget is not None:
            widget.hide()
            widget.setParent(None)
            widget.deleteLater()


def _esc(text: str) -> str:
    return (
        (text or "")
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


def _delta_html(delta: float | None, *, small: bool = False) -> str:
    """刷新变化的富文本片段：涨红跌绿（沿用中文习惯），无变化返回空串。"""
    if delta is None:
        return ""
    color = DANGER if delta > 0 else PRIMARY_TEXT
    size = " font-size:13px;" if small else ""
    return f"<span style='color:{color};{size}'> {credits.signed_change(delta)}</span>"


class AccountRow(QFrame):
    """左侧列表的一行：头像 / 名字 + 积分 / 当前账号徽标 + 切换。"""

    view_clicked = Signal(str)
    switch_requested = Signal(str)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.uid = ""
        self._login = False
        self._viewing = False
        self.setObjectName("AccountRow")
        # QFrame 也要显式打开，否则 QSS 的 background/border 不一定画得出来
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setFixedHeight(ROW_HEIGHT)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

        outer = QVBoxLayout(self)
        # 卡片 padding：左右按设计稿 18/16，上下略收 2/4px，
        # 让 1114×720 下四张卡完整落在一屏内（行数一多仍走列表滚动）
        outer.setContentsMargins(18, 12, 16, 8)
        outer.setSpacing(8)

        top = QHBoxLayout()
        top.setSpacing(12)
        self.avatar = QLabel()
        self.avatar.setFixedSize(AVATAR_SIZE, AVATAR_SIZE)
        self.avatar.setAlignment(Qt.AlignmentFlag.AlignCenter)
        top.addWidget(self.avatar, 0, Qt.AlignmentFlag.AlignVCenter)

        info = QVBoxLayout()
        info.setSpacing(3)
        info.setContentsMargins(0, 0, 0, 0)
        name_row = QHBoxLayout()
        name_row.setSpacing(8)
        self.name = QLabel()
        self.name.setObjectName("RowName")
        name_row.addWidget(self.name, 0, Qt.AlignmentFlag.AlignVCenter)
        # 徽标跟在名字后面：设计稿里「当前账号 / 正在查看」是身份的一部分
        self.badge = QLabel("")
        self.badge.setObjectName("RowBadge")
        self.badge.setVisible(False)
        name_row.addWidget(self.badge, 0, Qt.AlignmentFlag.AlignVCenter)
        name_row.addStretch(1)
        self.checkin = QLabel("未查询")
        self.checkin.setObjectName("RowCheckinUnknown")
        name_row.addWidget(self.checkin, 0, Qt.AlignmentFlag.AlignVCenter)
        info.addLayout(name_row)
        # 第二行兼作「积分」文案；uid_text() 走这里，保持旧只读接口可用
        self.uid_label = QLabel()
        self.uid_label.setObjectName("RowPoints")
        info.addWidget(self.uid_label)
        top.addLayout(info, 1)
        outer.addLayout(top)

        foot = QHBoxLayout()
        foot.setSpacing(8)
        self.note = QLabel("")
        self.note.setObjectName("RowNote")
        self.note.setVisible(False)
        foot.addWidget(self.note, 1, Qt.AlignmentFlag.AlignVCenter)
        self.btn_switch = QPushButton("切换账号")
        self.btn_switch.setObjectName("RowSwitch")
        self.btn_switch.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_switch.setFixedHeight(28)
        self.btn_switch.clicked.connect(
            lambda _checked=False: self.switch_requested.emit(self.uid)
        )
        foot.addWidget(self.btn_switch, 0, Qt.AlignmentFlag.AlignRight)
        outer.addLayout(foot)

    # ------------------------------------------------------------ 状态
    def set_active(self, on: bool) -> None:
        self._login = bool(on)
        self._apply_state_name()

    def set_viewing(self, on: bool) -> None:
        self._viewing = bool(on)
        self._apply_badge()
        self._apply_state_name()

    def _apply_state_name(self) -> None:
        """行样式由「登录 + 查看中」共同决定。

        只认登录时，正在查看的那一行的底色与描边和普通行完全一样，
        只剩一枚浅灰徽标 —— 用户点完看不出选中了谁。三种状态各用一个
        objectName，QSS 才能把「当前账号」和「查看中」画成两种选中态。
        """
        name = (
            "AccountRowActive" if self._login else
            "AccountRowViewing" if self._viewing else
            "AccountRow"
        )
        self.avatar.setStyleSheet(
            account_avatar_qss(
                self._login, AVATAR_SIZE, viewing=self._viewing and not self._login
            )
        )
        if self.objectName() != name:
            self.setObjectName(name)
            self.style().unpolish(self)
            self.style().polish(self)

    def _apply_badge(self) -> None:
        """一行里的状态文案：徽标 + 底部说明 + 按钮，三处口径必须一致。

        两枚徽标不并存：同一行同时说「这是登录身份」和「正在看它」是废话。
        """
        if self._login:
            text, name = "● 当前账号", "RowBadge"
            note, note_name = "登录身份：此账号", "RowNoteLogin"
            action, enabled = "使用中", False
        elif self._viewing:
            text, name = "● 正在查看", "RowBadgeViewing"
            note, note_name = "预览不改变登录身份", "RowNoteViewing"
            action, enabled = "切换到此账号", True
        else:
            text, name = "", "RowBadge"
            note, note_name = "", "RowNote"
            action, enabled = "切换账号", True
        self.badge.setText(text)
        self.badge.setObjectName(name)
        self.badge.setVisible(bool(text))
        self.badge.style().unpolish(self.badge)
        self.badge.style().polish(self.badge)
        self.note.setText(note)
        self.note.setObjectName(note_name)
        self.note.setVisible(bool(note))
        self.note.style().unpolish(self.note)
        self.note.style().polish(self.note)
        self.btn_switch.setText(action)
        self.btn_switch.setEnabled(enabled)

    def set_checkin(self, state: str, detail: str = "") -> None:
        """行尾三态徽标：已签到 / 未签到 / 未查询。

        只读本机今日签到日志；「未查询」不是「未签到」，用户可能在别处签过。
        """
        labels = {
            "signed": ("已签到", "RowCheckinDone"),
            "unsigned": ("未签到", "RowCheckinTodo"),
        }
        text, name = labels.get(state or "", ("未查询", "RowCheckinUnknown"))
        note = "状态来自本工具今日签到记录（按本机日期，跨零点自动归零）"
        self.checkin.setText(text)
        self.checkin.setObjectName(name)
        self.checkin.setToolTip(f"{detail}\n{note}" if detail else note)
        self.checkin.style().unpolish(self.checkin)
        self.checkin.style().polish(self.checkin)

    def set_data(
        self,
        info: accounts_mod.AccountInfo,
        credit: "credits.Credit | None",
        *,
        login: bool,
        viewing: bool,
        unscanned: bool,
        session_count: int | None = None,
        checkin_state: checkin_mod.DayStatus | None = None,
        change: float | None = None,
    ) -> None:
        self.uid = info.uid
        label = info.name or info.uid
        self.set_active(login)
        self.set_viewing(viewing)
        self.set_checkin(
            checkin_state.state if checkin_state is not None else "unknown",
            checkin_state.detail if checkin_state is not None else "",
        )
        self.avatar.setText(label[:1] or "?")
        self.name.setText(label)
        # 积分后面跟本次刷新的变化：涨红跌绿，只在真的取到新旧两次值时出现
        value = credit.value_text if credit else "—"
        self.uid_label.setText(f"积分 {value}{_delta_html(change, small=True)}")

        self.btn_switch.setToolTip(
            "客户端此刻已登录这个账号" if login else
            f"把客户端登录身份切到「{label}」：使用本机凭据库里该账号的登录凭据；"
            "若本机没有该快照，会先引导在 WorkBuddy 客户端内扫码登录一次。"
            "切换时备份认证文件 → 关闭客户端 → 写入身份 → 按需启动"
        )

        # hover 只留「编号 / 会话数 / 最近使用」：积分到期明细已在右侧详情里
        # 平铺，行内再悬停一份重复信息，只会遮住下面的行。
        extra: list[str] = []
        if not info.has_local_data:
            extra.append("本机没有这个账号的数据（会话库、账号目录、凭据库都没有）")
        else:
            shown = session_count if session_count is not None else None
            if shown is not None:
                extra.append(f"本机会话 {shown} 条")
            elif unscanned:
                extra.append("会话数待盘点（点这一行会按此账号只读盘点一次）")
            elif info.visible_count:
                extra.append(f"本机会话约 {info.visible_count} 条")
        when = "正在使用" if login else (human_ago(info.last_used) if info.last_used else "")
        if when:
            extra.append(f"最近使用 {when}")
        tip = "\n".join(
            b for b in (
                f"编号 {info.uid}",
                *extra,
            ) if b
        )
        self.setToolTip(tip)
        # 子控件的 tooltip 会盖住父控件的，两处都要挂同一份
        self.name.setToolTip(tip)
        self.uid_label.setToolTip(tip)

    # ------------------------------------------------------------ 交互
    def mousePressEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        if event.button() == Qt.MouseButton.LeftButton:
            # 点按钮是「切换登录身份」，点行内其余位置才是「查看」（无损）
            child = self.childAt(event.position().toPoint())
            on_button = False
            while child is not None and child is not self:
                if isinstance(child, QPushButton):
                    on_button = True
                    break
                child = child.parentWidget()
            if not on_button:
                self.view_clicked.emit(self.uid)
        super().mousePressEvent(event)


class RemoveAccountDialog(QDialog):
    """移出账号的确认弹窗。

    「移出」只改本工具的显示名单，不动任何数据，所以不需要打字确认；
    但这两个字很容易被读成「删除账号」，弹窗把「数据一条不动 / 可恢复」
    放在首屏正文里，按钮也只是描边红，不用实心红。
    """

    def __init__(self, name: str, uid: str, parent=None, is_login: bool = False) -> None:
        super().__init__(parent)
        self._is_login = bool(is_login)
        self.setWindowTitle("移出账号")
        self.setModal(True)
        self.setFixedWidth(440)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 20, 20, 16)
        layout.setSpacing(12)

        head = QLabel(f"把「{name or uid}」移出账号页？")
        head.setWordWrap(True)
        head.setStyleSheet("font-size:14px;font-weight:600;")
        layout.addWidget(head)

        meta = QLabel(f"账号 {accounts_mod.short_uid(uid)}")
        meta.setStyleSheet(f"font-size:11px;color:{TEXT_TERTIARY};")
        layout.addWidget(meta)

        note = QLabel(
            "只改变本工具的显示：凭据、会话、客户端数据一条都不会动，"
            "也不影响客户端的登录身份。"
        )
        note.setWordWrap(True)
        note.setStyleSheet(f"font-size:12px;color:{TEXT_SECONDARY};")
        layout.addWidget(note)

        tips = QLabel(
            "• 移出后进入回收站，保留 30 天，期间在页脚「回收站 N 个 · 恢复」一键请回\n"
            "• 30 天后只是清出回收站名单，凭据、会话、数据依然保留在本机\n"
            "• 移出期间不参与签到，也不进刷新积分名单"
            + ("\n• 这是当前登录账号：移出只藏起入口，客户端仍登录着它，不影响同步" if self._is_login else "")
        )
        tips.setWordWrap(True)
        tips.setStyleSheet(f"font-size:12px;color:{TEXT_MUTED};")
        layout.addWidget(tips)

        layout.addSpacing(4)

        buttons = QDialogButtonBox()
        self.btn_cancel = buttons.addButton("取消", QDialogButtonBox.ButtonRole.RejectRole)
        self.btn_cancel.setObjectName("AcctSecondary")
        self.btn_cancel.setFixedHeight(34)
        self.btn_cancel.setAutoDefault(False)
        self.btn_cancel.setDefault(True)

        self.btn_ok = buttons.addButton("移出账号", QDialogButtonBox.ButtonRole.AcceptRole)
        self.btn_ok.setObjectName("AcctRemove")
        self.btn_ok.setFixedHeight(34)
        self.btn_ok.setAutoDefault(False)
        self.btn_ok.setCursor(Qt.CursorShape.PointingHandCursor)

        self.btn_cancel.clicked.connect(self.reject)
        self.btn_ok.clicked.connect(self.accept)
        layout.addWidget(buttons)


class AccountDetail(QFrame):
    """右侧详情：身份 → 积分与到期明细 → 动作 → 移出账号。"""

    switch_requested = Signal(str)
    refresh_credits_requested = Signal(str)
    refresh_token_requested = Signal(str)
    remove_requested = Signal(str)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.uid = ""
        self._login = False
        # 凭据状态标注要读这条账号的凭据；构造期还没有，先占位（渲染时也不再兜底猜）
        self._cred = None
        self.setObjectName("AcctDetail")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)

        outer = QVBoxLayout(self)
        # 设计稿：详情 padding 18px 20px。主体吃掉剩余高度，操作区钉在底部，
        # 这样 1114×720 下次操作与移出入口不会再被挤出视口。
        outer.setContentsMargins(18, 20, 20, 18)
        outer.setSpacing(14)

        # ---- 空态：没选中任何账号时只显示这一句
        self.lbl_empty = QLabel("还没有识别到账号\n可以点右上角「添加账号」用官方 OAuth 登录或导入")
        self.lbl_empty.setObjectName("AcctEmpty")
        self.lbl_empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lbl_empty.setVisible(False)
        outer.addWidget(self.lbl_empty)

        self.body = QWidget()
        self.body.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding
        )
        v = QVBoxLayout(self.body)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(14)
        outer.addWidget(self.body, 1)

        # ---- 预览横幅已移除（2026-12-07）：蓝底卡 + 「正在查看」徽标 +
        # 「预览不改变登录身份」已把「看的是谁、登录的是谁」说清楚，
        # 详情顶部再压一条横幅只是重复，还把积分与到期明细往下推。
        # ---- 身份
        head = QHBoxLayout()
        head.setSpacing(14)
        self.avatar = QLabel()
        self.avatar.setFixedSize(DETAIL_AVATAR, DETAIL_AVATAR)
        self.avatar.setAlignment(Qt.AlignmentFlag.AlignCenter)
        head.addWidget(self.avatar, 0, Qt.AlignmentFlag.AlignVCenter)
        names = QVBoxLayout()
        names.setSpacing(4)
        name_row = QHBoxLayout()
        name_row.setSpacing(10)
        self.name = QLabel()
        self.name.setObjectName("AcctDetailName")
        # 姓名与徽标允许被压缩：名字长一点（「克里斯蒂娜」）时它们的最小宽度会把
        # 详情撑到视口之外，横向滚动条一出现，明细区就少 10px 高、再引出纵向
        # 滚动条 —— 边看两个账号边看数字列左右跳。让它们可压缩，整块宽度就稳了。
        self.name.setMinimumWidth(1)
        name_row.addWidget(self.name, 0)
        self.badge = QLabel("当前账号")
        self.badge.setObjectName("RowBadge")
        self.badge.setMinimumWidth(1)
        self.badge.setVisible(False)
        name_row.addWidget(self.badge, 0, Qt.AlignmentFlag.AlignVCenter)
        name_row.addStretch(1)
        names.addLayout(name_row)
        self.sub = QLabel()
        self.sub.setObjectName("AcctDetailSub")
        names.addWidget(self.sub)
        # v2 决定：头部不再显示摘要行（编号 / 会话数 / 最近使用），
        # 这些信息改挂姓名 tooltip，把横向空间让给右侧的积分块。
        self.sub.setVisible(False)
        head.addLayout(names, 1)

        # 当前积分：移到身份行右侧，标签在上、数字在下，横向完整不换行
        points = QVBoxLayout()
        points.setSpacing(2)
        cap = QLabel("当前积分")
        cap.setObjectName("AcctTotalCaption")
        points.addWidget(cap, 0, Qt.AlignmentFlag.AlignRight)
        self.total = QLabel("—")
        self.total.setObjectName("AcctTotal")
        points.addWidget(self.total, 0, Qt.AlignmentFlag.AlignRight)
        head.addLayout(points, 0)
        v.addLayout(head)

        # 登录有效期常驻展示：数据来自本机凭据库的 expiresAt，不联网、不猜。
        # 与下方「凭据状态标注」分工：这里报事实，那边只在有风险时讲原因与下一步。
        self.validity = QLabel("")
        self.validity.setObjectName("AcctLoginValidity")
        self.validity.setWordWrap(True)
        v.addWidget(self.validity)

        # 凭据状态标注：只在「这条凭据可能很快失效 / 已经不能直接用」时才出现。
        # 官方登录签发的那类凭据（明文 oauth）实测会在数十秒内被服务端吊销，
        # 用户却以为软件切换成功了 —— 不说清楚，他会反复切、反复失败。
        self.cred_note = QLabel("")
        self.cred_note.setObjectName("AcctCredNote")
        self.cred_note.setWordWrap(True)
        self.cred_note.setVisible(False)
        v.addWidget(self.cred_note)

        # ---- 到期明细：占满详情整宽（积分已上移到身份行右侧）
        exp_box = QVBoxLayout()
        exp_box.setSpacing(8)
        exp_head = QHBoxLayout()
        title = QLabel("积分到期")
        title.setObjectName("AcctExpTitle")
        exp_head.addWidget(title)
        exp_head.addStretch(1)
        self.exp_sub = QLabel("")
        self.exp_sub.setObjectName("AcctExpSub")
        exp_head.addWidget(self.exp_sub)
        exp_box.addLayout(exp_head)

        self.exp_list = QVBoxLayout()
        self.exp_list.setContentsMargins(0, 0, 0, 0)
        self.exp_list.setSpacing(8)
        # 明细区自己滚：行数上限 7，但窗口一矮仍可能放不下。滚动条出现与否
        # 会让视口窄 14px，所以「明细区高度」必须在两种状态下一致 —— 见下面
        # 动作区里的 _switch_slot：当前账号虽不显示切换按钮，容器也占住它的高度。
        exp_host = QWidget()
        exp_host.setLayout(self.exp_list)
        self.exp_scroll = QScrollArea()
        self.exp_scroll.setWidgetResizable(True)
        self.exp_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.exp_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.exp_scroll.setStyleSheet(
            "QScrollArea{background:transparent;border:none;}"
        )
        self.exp_scroll.setWidget(exp_host)
        exp_box.addWidget(self.exp_scroll, 1)

        exp_foot = QHBoxLayout()
        self.exp_later = QLabel("")
        self.exp_later.setObjectName("AcctExpFoot")
        exp_foot.addWidget(self.exp_later)
        exp_foot.addStretch(1)
        self.exp_checked = QLabel("")
        self.exp_checked.setObjectName("AcctExpChecked")
        exp_foot.addWidget(self.exp_checked)
        exp_box.addLayout(exp_foot)
        v.addLayout(exp_box, 1)

        # ---- 钉底操作区：主操作整行 + 次操作一行（含移出文字链）
        self.actions = QFrame()
        self.actions.setObjectName("AcctActions")
        self.actions.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        av = QVBoxLayout(self.actions)
        av.setContentsMargins(0, 14, 0, 0)
        av.setSpacing(10)

        self.btn_switch = QPushButton("切换到此账号")
        self.btn_switch.setObjectName("AcctPrimary")
        self.btn_switch.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_switch.setFixedHeight(42)
        self.btn_switch.clicked.connect(
            lambda _checked=False: self.switch_requested.emit(self.uid)
        )
        # 当前账号不显示这个按钮（设计稿：不占整行禁用大按钮），但**高度必须占住**：
        # 少这一行，明细区就比「看别的账号」高一截，滚动条只在一侧出现，
        # 视口差 14px —— 两边的到期金额列会错位，用户会读成「宽度不一致」。
        # 所以按钮装在一个容器里，容器高度始终等于按钮的自然高度（QSS 的 padding
        # 会让实际高度大于 setFixedHeight(42) 的 42，因此不能写死数字）。
        self._switch_slot = QWidget()
        slot = QVBoxLayout(self._switch_slot)
        slot.setContentsMargins(0, 0, 0, 0)
        slot.setSpacing(0)
        slot.addWidget(self.btn_switch)
        av.addWidget(self._switch_slot)

        action_row = QHBoxLayout()
        action_row.setSpacing(10)
        self.btn_refresh_credits = QPushButton("↻ 刷新积分&token")
        self.btn_refresh_credits.setObjectName("AcctPointsBtn")
        self.btn_refresh_credits.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_refresh_credits.setFixedHeight(36)
        self.btn_refresh_credits.setToolTip(
            "刷新这个账号的余额与到期明细，并在 token 临近过期时顺带续期"
            "（凭据库内全部账号；信封会先尝试解锁，已失效的跳过）"
        )
        self.btn_refresh_credits.clicked.connect(
            lambda _checked=False: self.refresh_credits_requested.emit(self.uid)
        )
        action_row.addWidget(self.btn_refresh_credits, 1)

        self.btn_refresh_token = QPushButton("↻ 刷新 Token")
        self.btn_refresh_token.setObjectName("AcctTokenBtn")
        self.btn_refresh_token.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_refresh_token.setFixedHeight(36)
        self.btn_refresh_token.setToolTip(
            "用 refresh token 向官方续期登录态；信封会先尝试解锁，若客户端已更新则直接回捕，"
            "不误用可能与客户端分叉的旧凭据"
        )
        self.btn_refresh_token.clicked.connect(
            lambda _checked=False: self.refresh_token_requested.emit(self.uid)
        )
        action_row.addWidget(self.btn_refresh_token, 1)

        self.btn_remove = QPushButton("移出账号")
        self.btn_remove.setObjectName("AcctRemoveLink")
        self.btn_remove.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_remove.setFixedHeight(36)
        self.btn_remove.setToolTip("只从本工具账号页移出，不动数据；进入回收站后可随时恢复")
        self.btn_remove.clicked.connect(self._ask_confirm)
        action_row.addWidget(self.btn_remove, 0)
        av.addLayout(action_row)
        outer.addWidget(self.actions, 0, Qt.AlignmentFlag.AlignBottom)

    # ------------------------------------------------------------ 交互
    def _ask_confirm(self) -> None:
        if not self.uid:
            return
        dlg = RemoveAccountDialog(
            self.name.text(), self.uid, self.window(), is_login=self._login
        )
        if dlg.exec() == QDialog.DialogCode.Accepted:
            self.remove_requested.emit(self.uid)

    # ------------------------------------------------------------ 数据
    def set_data(
        self,
        info: accounts_mod.AccountInfo | None,
        credit: "credits.Credit | None",
        *,
        login: bool = False,
        session_count: int | None = None,
        unscanned: bool = False,
        change: float | None = None,
        cred=None,
    ) -> None:
        if info is None:
            self.uid = ""
            self.body.setVisible(False)
            self.actions.setVisible(False)
            self.lbl_empty.setVisible(True)
            return
        self.uid = info.uid
        self._login = bool(login)
        self._cred = cred
        self.body.setVisible(True)
        self.actions.setVisible(True)
        self.lbl_empty.setVisible(False)

        label = info.name or info.uid
        self.avatar.setText(label[:1] or "?")
        self.avatar.setStyleSheet(
            account_avatar_qss(login, DETAIL_AVATAR, viewing=not login)
        )
        self.name.setText(label)
        self.badge.setText("当前账号" if login else "● 正在查看")
        self.badge.setObjectName("RowBadge" if login else "RowBadgeViewing")
        self.badge.setVisible(True)
        self.badge.style().unpolish(self.badge)
        self.badge.style().polish(self.badge)

        bits = [accounts_mod.short_uid(info.uid)]
        if not info.has_local_data:
            bits.append("本机暂无数据")
        elif session_count is not None:
            bits.append(f"{session_count} 条会话")
        elif unscanned:
            bits.append("会话待盘点")
        elif info.visible_count:
            # 未单独数过、但盘点结果里已经知道条数：直接报，别显示「待盘点」
            bits.append(f"{info.visible_count} 条会话")
        when = human_ago(info.last_used) if info.last_used else ""
        if when:
            bits.append(f"最近使用 {when}")
        self.sub.setText(" · ".join(bits))
        self.sub.setToolTip(f"编号 {info.uid}")
        # 摘要行已隐藏，把「编号 / 会话数 / 最近使用」挂到姓名上，信息不丢
        self.name.setToolTip(f"编号 {info.uid}\n" + " · ".join(bits[1:]))

        value = credit.value_text if credit else "—"
        self.total.setText(f"{value}{_delta_html(change, small=True)}")
        self._render_expiry(credit)
        self._render_validity()
        self._render_cred_note(info.uid)

        # 设计稿：当前账号不占整行禁用大按钮，直接不显示（容器仍占住同样的高度，
        # 否则明细区高度、进而宽度会随「看的是谁」变化）
        self.btn_switch.ensurePolished()
        self._switch_slot.setFixedHeight(self.btn_switch.sizeHint().height())
        self.btn_switch.setVisible(not login)
        # 当前登录账号也可移出：回收站可逆、不删数据，移出后由详情兜底退到
        # 列表第一行，不会出现空白详情（见 _render_detail）
        self.btn_remove.setEnabled(True)

    def _render_validity(self) -> None:
        """登录有效期常驻行：只报凭据库里记着的事实，拿不到就明说未知。

        与 `_render_cred_note` 分开：那行只在凭据失效 / 来源特殊时出现，
        有效期是每次看账号都该有的基线信息，不能被风险提示的有无带着闪。
        """
        cred = getattr(self, "_cred", None)
        if cred is None:
            self.validity.setText("登录有效期未知")
            self.validity.setToolTip("本机凭据库没有这个账号的凭据快照，无法判断有效期")
            self.validity.setStyleSheet(f"color:{TEXT_TERTIARY};")
            return
        text = str(getattr(cred, "expiry_text", lambda: "有效期未知")())
        if not text.startswith("登录"):
            text = f"登录{text}"
        at = int(getattr(cred, "expires_at", lambda: 0)())
        captured = int(getattr(cred, "captured_at", 0) or 0)
        tip = "\n".join(
            b for b in (
                f"凭据来源：{getattr(cred, 'source_text', '') or '未知'}",
                f"到期时间：{credits.clock_text(at, absolute=True) if at else '未知'}",
                f"采集时间：{credits.clock_text(captured, absolute=True) if captured else '未知'}",
            ) if b
        )
        self.validity.setText(text)
        self.validity.setToolTip(tip)
        color = WARN if text.startswith("登录已过期") else TEXT_SECONDARY
        self.validity.setStyleSheet(f"color:{color};")

    def _render_cred_note(self, uid: str) -> None:
        """凭据状态标注：只在「这条凭据有风险 / 已失效」时出现，正常不占版面。

        官方 OAuth 登录是主路径，其明文凭据不显示风险标注：与客户端采集的
        加密信封同样可直接写回认证文件。仅在以下情况解释原因与下一步：
          1. `needs_relogin`：刷新被服务端拒绝，需重新 OAuth 登录或在客户端重登；
          2. 已过期：仍可切换，但重启后多半要重新登录；
          3. 账号备份导入的凭据：不是当前客户端登录态，被拒时刷新即可。
        客户端快照与官方 OAuth 凭据且未过期时不显示任何东西。
        """
        cred = getattr(self, "_cred", None)
        text, color = "", ""
        if cred is not None:
            source = getattr(cred, "source", "") or ""
            expired = str(getattr(cred, "expiry_text", lambda: "")()).startswith("登录已过期")
            if getattr(cred, "needs_relogin", False):
                detail = getattr(cred, "needs_relogin_reason", "") or "已失效"
                text = (
                    f"登录凭据已被服务端拒绝（{detail}），不能直接切换；"
                    "请在「添加账号」里用官方 OAuth 登录刷新该账号，"
                    "或在 WorkBuddy 客户端重新登录后再从客户端导入。"
                )
                color = WARN
            elif expired:
                text = (
                    "凭据已过期：仍可切换，但重启后多半要重新登录；"
                    "可在「添加账号」里用官方 OAuth 登录刷新。"
                )
                color = WARN
            elif source == "buddy-switch":
                text = (
                    "这是从账号备份导入的凭据，不是当前客户端登录态；"
                    "可直接写回认证文件切换，若客户端拒绝该会话，"
                    "请用官方 OAuth 登录刷新该账号。"
                )
                color = WARN
        if not text:
            self.cred_note.setVisible(False)
            self.cred_note.setText("")
            return
        self.cred_note.setText(text)
        self.cred_note.setStyleSheet(f"color:{color};font-size:12px;")
        self.cred_note.setVisible(True)

    def _render_expiry(self, credit: "credits.Credit | None") -> None:
        _clear_layout(self.exp_list)
        if credit is None:
            self.exp_sub.setText("")
            self.exp_later.setText("本机没有这个账号的积分快照")
            self.exp_checked.setText("")
            return
        batches = credits.merge_minutes(credit.upcoming())
        if not batches:
            self.exp_sub.setText("")
            self.exp_later.setText(
                "当前没有未来到期的积分批次"
                if credit.batches_at else
                "没有逐批到期明细（点「刷新积分&token」可获取）"
            )
            self.exp_checked.setText(
                f"检查时间 {credits.clock_text(credit.batches_at)}" if credit.batches_at else ""
            )
            return
        self.exp_sub.setText(
            f"最快 {min(EXPIRE_ROWS, len(batches))} 批 / 共 {len(batches)} 批"
        )
        for expire_at, amount in batches[:EXPIRE_ROWS]:
            # ★ 行与标签都必须带父对象创建：
            #   无父的 QWidget/QLabel 在 Qt 眼里就是**顶层窗口**。一旦它在被
            #   addWidget 收编之前碰上重绘/样式重算，屏幕上就会闪出一批带
            #   标题栏的小窗口（实测一次刷新闪 7 个 —— 正好是这里的行数上限）。
            host = self.exp_list.parentWidget()
            row = QWidget(host)
            h = QHBoxLayout(row)
            h.setContentsMargins(0, 0, 0, 0)
            h.setSpacing(10)
            when = QLabel(credits.clock_text(expire_at, absolute=True), row)
            when.setObjectName("AcctExpRow")
            h.addWidget(when, 1)
            value = QLabel(f"{amount:,.2f} 积分", row)
            value.setObjectName("AcctExpAmount")
            h.addWidget(value, 0, Qt.AlignmentFlag.AlignRight)
            self.exp_list.addWidget(row)
        # 行数少于可视高度时，多出来的空间必须留在末尾：不留的话 QLabel
        # 的垂直策略会把每一行拉高，7 条明细摊满整页，行间距看着像 40px。
        self.exp_list.addStretch(1)
        if len(batches) > EXPIRE_ROWS:
            self.exp_later.setText(f"…另有 {len(batches) - EXPIRE_ROWS} 批更晚到期")
        else:
            self.exp_later.setText("")
        self.exp_checked.setText(
            f"检查时间 {credits.clock_text(credit.batches_at)}" if credit.batches_at else ""
        )


class AccountsPage(HeadedPage):
    """账号清单 + 切换入口。"""

    switch_requested = Signal(str)   # 切换客户端登录身份（会重启客户端）
    view_requested = Signal(str)     # 只看某个账号的会话（无损）
    rename_requested = Signal()
    open_dir_requested = Signal()
    add_requested = Signal()
    checkin_requested = Signal()
    refresh_credits_requested = Signal(str)   # 空串 = 全部账号
    refresh_token_requested = Signal(str)
    align_requested = Signal()
    share_toggled = Signal(bool)
    restore_accounts_requested = Signal()     # 把移出的账号请回来（只清偏好名单）
    remove_account_requested = Signal(str)    # 移出账号页（不动任何数据）

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._infos: list[accounts_mod.AccountInfo] = []
        self._rows: list[AccountRow] = []
        # uid -> 最近一次只读数出来的可见会话数；重盘后由主窗口清空
        self._counts: dict[str, int] = {}
        # 整页只读一次的积分快照，行与详情共用
        self._credits: dict[str, credits.Credit] = {}
        # uid -> 本次刷新的积分差（None / 缺项表示不展示）；重绘时沿用
        self._credit_changes: dict[str, float] = {}
        # uid -> 今日签到状态（只读本机日志；缺项即「未查询」）
        self._checkin_states: dict[str, checkin_mod.DayStatus] = {}
        # uid -> 凭据（整页只读一次凭据库；详情据此标注「这条凭据靠不靠得住」）
        self._creds: dict[str, vault.Credential] = {}
        self._login_uid = ""
        self._view_uid = ""
        self._share = False
        self._unscanned: set[str] = set()
        self._hidden_count = 0
        self._build()

    # ------------------------------------------------------------ 界面
    def _build(self) -> None:
        v = QVBoxLayout(self)
        v.setContentsMargins(CONTENT_PADDING, 16, CONTENT_PADDING, 20)
        v.setSpacing(12)

        # ---- 工具栏：左摘要 + 右动作
        bar = QFrame()
        bar.setObjectName("AcctToolbar")
        bar.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self._toolbar = bar
        tools = QHBoxLayout(bar)
        tools.setContentsMargins(20, 12, 20, 12)
        tools.setSpacing(10)
        info = QLabel()
        info.setPixmap(icons.glyph("info", TEXT_MUTED, 16))
        tools.addWidget(info, 0, Qt.AlignmentFlag.AlignVCenter)
        self.lbl_summary = QLabel()
        self.lbl_summary.setObjectName("AcctSummary")
        tools.addWidget(self.lbl_summary, 0, Qt.AlignmentFlag.AlignVCenter)
        tools.addStretch(1)

        self.btn_more = QToolButton()
        self.btn_more.setObjectName("IconButtonGhost")
        self.btn_more.setIcon(icons.glyph_icon("more", TEXT_SECONDARY, 16))
        self.btn_more.setToolTip("改名 / 打开数据目录 / 维护工具")
        self.btn_more.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.btn_more.setFixedSize(34, 34)
        menu = QMenu(self)
        menu.addAction("修改账号名…").triggered.connect(self.rename_requested.emit)
        menu.addAction("打开数据目录").triggered.connect(self.open_dir_requested.emit)
        self._sep_align = menu.addSeparator()
        self._act_align = menu.addAction("本机账号对齐…")
        self._act_align.triggered.connect(self.align_requested.emit)
        self._sep_share = menu.addSeparator()
        self._act_share = menu.addAction("让所有账号共用同一份数据")
        self._act_share.setCheckable(True)
        self._act_share.toggled.connect(self._on_share_toggled)
        # 收起时连同上面的分隔线一起藏：只藏一项会留一条悬空横线
        for item in (self._sep_align, self._act_align):
            item.setVisible(_SHOW_ALIGN_OPTION)
        for item in (self._sep_share, self._act_share):
            item.setVisible(_SHOW_SHARE_OPTION)
        # 公开给主窗口：维护类低频入口（空间修复 / 映射库修复 / 关闭询问）
        # 统一挂在这张菜单末尾，标题栏不再单独放「工具」菜单。
        self.more_menu = menu
        self.btn_more.setMenu(menu)
        tools.addWidget(self.btn_more)

        self.btn_checkin = QPushButton("  一键签到")
        self.btn_checkin.setObjectName("AcctSecondary")
        self.btn_checkin.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_checkin.setFixedHeight(40)
        self.btn_checkin.setToolTip(
            "覆盖账号页全部账号：能签的签，加密信封账号会列出并说明原因"
        )
        self.btn_checkin.clicked.connect(self.checkin_requested.emit)
        tools.addWidget(self.btn_checkin)

        self.btn_refresh_credits = QPushButton("  刷新积分&token")
        self.btn_refresh_credits.setObjectName("AcctSecondary")
        self.btn_refresh_credits.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_refresh_credits.setFixedHeight(40)
        self.btn_refresh_credits.setToolTip(
            "覆盖账号页全部账号：刷新积分，并在 token 临近过期时顺带续期；信封账号会列出原因"
        )
        # 工具栏是批量入口：传空串表示「全部账号」
        self.btn_refresh_credits.clicked.connect(
            lambda _checked=False: self.refresh_credits_requested.emit("")
        )
        tools.addWidget(self.btn_refresh_credits)

        self.btn_add = QPushButton("  添加账号")
        self.btn_add.setObjectName("AcctAdd")
        self.btn_add.setIcon(icons.glyph_icon("plus", "#FFFFFF", 14))
        self.btn_add.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_add.setFixedHeight(40)
        self.btn_add.setToolTip(
            "添加账号：官方 OAuth 登录（推荐，不依赖客户端运行）、"
            "从客户端导入当前登录态，或导入账号备份文件"
        )
        self.btn_add.clicked.connect(self.add_requested.emit)
        tools.addWidget(self.btn_add)
        v.addWidget(bar)

        # ---- 状态图例：绿色=登录身份，蓝色虚线=正在查看，白底=其它账号
        legend = QFrame()
        legend.setObjectName("AcctLegend")
        lg = QHBoxLayout(legend)
        lg.setContentsMargins(20, 0, 20, 0)
        lg.setSpacing(22)
        for obj, text in (
            ("AcctSwatchGreen", "绿色 · 当前登录身份"),
            ("AcctSwatchBlue", "蓝色虚线 · 正在查看（不改变登录身份）"),
            ("AcctSwatchPlain", "白底 · 其他账号"),
        ):
            swatch = QLabel()
            swatch.setObjectName(obj)
            swatch.setFixedSize(12, 12)
            lg.addWidget(swatch, 0, Qt.AlignmentFlag.AlignVCenter)
            cap = QLabel(text)
            cap.setObjectName("AcctLegendText")
            lg.addWidget(cap, 0, Qt.AlignmentFlag.AlignVCenter)
        lg.addStretch(1)
        v.addWidget(legend)

        # ---- 内容：左列表 + 右详情
        content = QHBoxLayout()
        content.setSpacing(16)

        self.list_pane = QFrame()
        self.list_pane.setObjectName("AcctListPane")
        self.list_pane.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.list_pane.setFixedWidth(LIST_WIDTH)
        # 两栏必须等高：左栏不纵向拉伸的话，列表比详情短一截，看着像没对齐
        self.list_pane.setSizePolicy(
            QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Expanding
        )
        lp = QVBoxLayout(self.list_pane)
        lp.setContentsMargins(10, 8, 10, 8)
        lp.setSpacing(0)

        self.lbl_empty = QLabel("还没有识别到账号\n可以点右上角「添加账号」用官方 OAuth 登录或导入")
        self.lbl_empty.setObjectName("AcctEmpty")
        self.lbl_empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lbl_empty.setVisible(False)
        lp.addWidget(self.lbl_empty)

        self.list_scroll = QScrollArea()
        self.list_scroll.setWidgetResizable(True)
        self.list_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.list_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.list_scroll.setStyleSheet(
            "QScrollArea{background:transparent;border:none;}"
        )
        self.rows_host = QWidget()
        self.rows_layout = QVBoxLayout(self.rows_host)
        self.rows_layout.setContentsMargins(0, 0, 0, 0)
        self.rows_layout.setSpacing(8)
        self.list_scroll.setWidget(self.rows_host)
        lp.addWidget(self.list_scroll, 1)
        content.addWidget(self.list_pane, 0)

        self.detail = AccountDetail()
        self.detail.switch_requested.connect(self.switch_requested.emit)
        self.detail.refresh_token_requested.connect(self.refresh_token_requested.emit)
        self.detail.refresh_credits_requested.connect(self.refresh_credits_requested.emit)
        self.detail.remove_requested.connect(self.remove_account_requested.emit)
        self.detail_scroll = QScrollArea()
        self.detail_scroll.setWidgetResizable(True)
        self.detail_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.detail_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.detail_scroll.setStyleSheet(
            "QScrollArea{background:transparent;border:none;}"
        )
        self.detail_scroll.setWidget(self.detail)
        content.addWidget(self.detail_scroll, 1)
        v.addLayout(content, 1)

        # ---- 页脚：说明 + 已移出 N 个 · 恢复
        foot = QHBoxLayout()
        foot.setSpacing(10)
        self.lbl_foot = QLabel(
            "「查看」只换筛选、不动登录身份；「移出账号」只是从本页隐藏，"
            "凭据、会话、客户端数据都不会动，随时可以恢复。"
        )
        self.lbl_foot.setObjectName("AcctFoot")
        foot.addWidget(self.lbl_foot, 1)
        self.btn_restore = QPushButton("")
        self.btn_restore.setObjectName("AcctRestore")
        self.btn_restore.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_restore.setFlat(True)
        self.btn_restore.setVisible(False)
        self.btn_restore.setToolTip(
            "回收站里的账号只从本页移出，凭据、会话、客户端数据都没有动，"
            "可随时恢复；30 天后自动清出回收站（数据仍保留）"
        )
        self.btn_restore.clicked.connect(self.restore_accounts_requested.emit)
        foot.addWidget(self.btn_restore, 0)
        self.lbl_share = QLabel("")
        self.lbl_share.setObjectName("HintLabel")
        self.lbl_share.setAlignment(
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        )
        # 开关收起时这行状态没有可点的入口，留着只会让人四处找那个开关
        self.lbl_share.setVisible(_SHOW_SHARE_OPTION)
        foot.addWidget(self.lbl_share)
        v.addLayout(foot)

    # ------------------------------------------------------------ 数据
    def set_accounts(
        self,
        infos: list[accounts_mod.AccountInfo],
        login_uid: str = "",
        view_uid: str = "",
        share: bool = False,
        unscanned: set[str] | None = None,
        hidden_count: int = 0,
        checkin_states: dict[str, checkin_mod.DayStatus] | None = None,
    ) -> None:
        self._infos = list(infos)
        self._login_uid = login_uid or ""
        self._view_uid = view_uid or self._login_uid
        self._share = bool(share)
        self._hidden_count = max(0, int(hidden_count or 0))
        # 今日签到状态只读一次，行重绘时沿用同一份结果
        self._checkin_states = dict(checkin_states or {})
        # 这批 uid 尚未盘点：会话数不可知，必须显示「待盘点」而不是陈旧条数。
        self._unscanned = set(unscanned or ())
        # 账号列表变了就丢掉已不在册的计数，避免拿旧账号的数字糊在新行上
        known = {i.uid for i in self._infos}
        self._counts = {u: n for u, n in self._counts.items() if u in known}
        self._act_share.blockSignals(True)
        self._act_share.setChecked(self._share)
        self._act_share.blockSignals(False)
        self._render()
        self._refresh_texts()

    def _render(self) -> None:
        _clear_layout(self.rows_layout)
        self._rows = []
        # 一次读盘，逐行分发：旧实现每张卡各读一遍 478KB 快照
        self._credits = credits.read_credits()
        # 凭据库同样只读一次：详情要显示「这条凭据是什么来路、会不会很快失效」
        self._creds = self._read_creds()
        for info in self._infos:
            row = AccountRow()
            row.set_data(
                info,
                self._credits.get(info.uid),
                login=info.uid == self._login_uid,
                viewing=info.uid == self._view_uid and info.uid != self._login_uid,
                unscanned=info.uid in self._unscanned,
                session_count=self._counts.get(info.uid),
                checkin_state=self._checkin_states.get(info.uid),
                change=self._credit_changes.get(info.uid),
            )
            row.view_clicked.connect(self._select_view)
            row.switch_requested.connect(self.switch_requested.emit)
            self.rows_layout.addWidget(row)
            self._rows.append(row)
        self.rows_layout.addStretch(1)

        self.list_scroll.setVisible(bool(self._infos))
        self.lbl_empty.setVisible(not self._infos)
        self._render_detail()
        # _render_detail 可能因为「查看对象被移出」而改写 _view_uid，
        # 行上的「查看中」徽标要跟着挪，不能停在已经不存在的账号上
        self._update_viewing()

    def _render_detail(self) -> None:
        current = next((i for i in self._infos if i.uid == self._view_uid), None)
        if current is None and self._infos:
            # 右边空着、左边明明还有账号，是最容易让人以为「坏了」的画面：
            # 查看对象消失时退回登录账号，登录账号也不在就退回第一行
            fallback = self._login_uid or self._infos[0].uid
            current = next(
                (i for i in self._infos if i.uid == fallback), self._infos[0]
            )
            self._view_uid = current.uid
        self.detail.set_data(
            current,
            self._credits.get(current.uid) if current is not None else None,
            login=current is not None and current.uid == self._login_uid,
            session_count=self._counts.get(current.uid) if current is not None else None,
            unscanned=current is not None and current.uid in self._unscanned,
            change=self._credit_changes.get(current.uid) if current is not None else None,
            cred=self._creds.get(current.uid) if current is not None else None,
        )

    def _read_creds(self) -> dict[str, vault.Credential]:
        """只读一次凭据库：uid -> 凭据。

        读不到（文件缺失 / 解析失败）就当没有凭据，详情不显示任何标注 ——
        凭据状态是「解释性」信息，缺了不影响账号页的其它判断，绝不能因此
        把整页渲染带崩。
        """
        try:
            return dict(vault.Vault.load().entries)
        except (OSError, ValueError):
            return {}

    def _update_viewing(self) -> None:
        for row in self._rows:
            row.set_viewing(
                row.uid == self._view_uid and row.uid != self._login_uid
            )

    def _select_view(self, uid: str) -> None:
        """点列表行 = 只看这个账号的数据（无损）；登录身份不在这里改。"""
        if not uid:
            return
        moved = uid != self._view_uid
        self._view_uid = uid
        self._update_viewing()
        self._render_detail()
        if moved:
            self.view_requested.emit(uid)

    def apply_session_count(self, uid: str, count: int) -> None:
        """把只读计数结果落到那一行与详情上，并记住它（页面重建时仍带得回来）。

        整行重刷而不是只改一格：数完之后 tooltip 还写着「待盘点」会自相矛盾。
        """
        num = max(0, int(count))
        self._counts[uid] = num
        info = next((i for i in self._infos if i.uid == uid), None)
        if info is None:
            return
        for row in self._rows:
            if row.uid == uid:
                row.set_data(
                    info,
                    self._credits.get(uid),
                    login=uid == self._login_uid,
                    viewing=uid == self._view_uid and uid != self._login_uid,
                    unscanned=uid in self._unscanned,
                    session_count=num,
                    checkin_state=self._checkin_states.get(uid),
                    change=self._credit_changes.get(uid),
                )
                break
        if uid == self._view_uid:
            self._render_detail()

    def clear_session_counts(self) -> None:
        """盘点结果换了，旧的只读计数一律作废。"""
        self._counts.clear()

    def set_credit_changes(self, changes: dict[str, float]) -> None:
        """记住本次刷新的积分差并重绘 —— 重绘后 _render 会带上它。"""
        self._credit_changes = {
            uid: float(delta) for uid, delta in changes.items()
        }
        self._render()

    def session_count(self, uid: str) -> int | None:
        return self._counts.get(uid)

    def _on_cell_clicked(self, row: int, _col: int = 0) -> None:
        """旧表格口径的兼容入口：行号 → 账号行。"""
        item = self.card(row)
        if item is not None:
            self._select_view(item.uid)

    def _refresh_texts(self) -> None:
        n = len(self._infos)
        # 副标题只报账号口径。「共用同一份数据」的开关已从菜单收起，
        # 副标题再提它就是承诺一个界面上找不到的能力。
        self._set_sub(f"{n}个账号 · 各自独立" if n else "还没有识别到账号")
        self.lbl_summary.setText(
            f"{n}个账号 · 切换后会用该账号的数据重新扫描" if n else "还没有识别到账号"
        )
        self.lbl_share.setText(f"共用同一份数据：{'开' if self._share else '关'}")
        self.btn_add.setEnabled(True)
        self.btn_restore.setVisible(bool(self._hidden_count))
        self.btn_restore.setText(
            f"回收站 {self._hidden_count} 个 · 恢复" if self._hidden_count else ""
        )

    def set_network_busy(self, on: bool) -> None:
        """联网任务进行中：签到 / 刷新积分 / 刷新 Token 一律置灰。

        三个入口打的是同一批账号的同一批接口，允许同时点只会撞服务端的
        「请求处理中」；那串文案对用户没有信息量，还容易被当成功能坏了。
        """
        busy = bool(on)
        for btn in (
            self.btn_checkin,
            self.btn_refresh_credits,
            self.detail.btn_refresh_credits,
            self.detail.btn_refresh_token,
        ):
            btn.setEnabled(not busy)

    def _on_share_toggled(self, on: bool) -> None:
        self._share = bool(on)
        self._refresh_texts()
        self.share_toggled.emit(bool(on))

    # ------------------------------------------------------------ 只读接口
    @property
    def view_uid(self) -> str:
        return self._view_uid

    @property
    def login_uid(self) -> str:
        return self._login_uid

    def infos(self) -> list[accounts_mod.AccountInfo]:
        return list(self._infos)

    def count(self) -> int:
        return len(self._rows)

    def card(self, row: int) -> AccountRow | None:
        return self._rows[row] if 0 <= row < len(self._rows) else None

    def name_text(self, row: int) -> str:
        c = self.card(row)
        return c.name.text() if c is not None else ""

    def uid_text(self, row: int) -> str:
        c = self.card(row)
        return c.uid if c is not None else ""

    def count_text(self, row: int) -> str:
        c = self.card(row)
        if c is None:
            return ""
        n = self._counts.get(c.uid)
        return f"{n} 条" if n is not None else ""

    def state_text(self, row: int) -> str:
        c = self.card(row)
        return c.badge.text() if c is not None else ""

    def op_text(self, row: int) -> str:
        """行内按钮文案（固定「切换账号」）。给冒烟测试与读屏共用。"""
        c = self.card(row)
        return c.btn_switch.text() if c is not None else ""

    def view_at(self, row: int) -> None:
        """模拟点第 row 行（不含按钮），用于自动化冒烟。"""
        item = self.card(row)
        if item is not None:
            self._select_view(item.uid)

    def set_share(self, on: bool) -> None:
        """外部改了「共用同一份数据」（例如刚跑完对齐），把勾选状态同步过来。"""
        self._share = bool(on)
        self._act_share.blockSignals(True)
        self._act_share.setChecked(self._share)
        self._act_share.blockSignals(False)
        self._refresh_texts()
