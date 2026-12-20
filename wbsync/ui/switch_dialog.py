"""切换登录账号 —— 三步向导：目标与来源 / 迁移内容 / 确认。

## 为什么是三步而不是一个确认框

切换账号会**关闭客户端、改掉登录身份、再把它拉起来**。这三件事都不轻：
一旦写错，用户下次启动看到的是别人（或没人）的账号。所以要点名目标、
逐项列出要搬什么、最后把「客户端会关掉」摆到明面上再让他点执行。

## 为什么「目标账号」要标凭据状态

能切到哪个账号，取决于本机是否存过那个账号的可用凭据（明文与加密信封都可写回，
对齐参考项目）。没存过或凭据已失效（needs_relogin）的账号，不是灰掉不解释 ——
那样用户会以为程序坏了；而是明确写出「需先在客户端内扫码登录 / 重新登录」，
并提供「在客户端扫码登录…」的入口（会关闭客户端并打开它的登录页，登录后自动
采集最新凭据并刷新账号页）。

## 为什么复制会话是可选、默认勾选

用户说「同步数据后直接切过去」，那默认就该把会话带过去。但复制确实会
在目标账号里造出一批新会话（正文按新 id 落盘），有人只想换身份、不想多一份，
所以给一个明确的勾选项，默认开、可关。

## 为什么还有一个「同步删除状态」、且默认关闭

复制会话是「一条对话两个账号各一份」，删除只作用于被删的那一份。用户在 A 删掉
若干会话后，B 里那些副本仍然存活，下次切回 A 就被当成「源独有」复制回来 ——
这正是「删过的会话又出现」的来源。打开这个开关，切换时会把族内已删除的副本
一起软删，并让复制阶段跳过它们，各账号的存留因此一致。
默认**关闭**：它会改动其他账号里既有的会话，不该在用户没同意时发生；勾一次即记住。

## 为什么有「补齐人格文件」而没有「同步设置项」

人格文件按 `user-<uid>-personal` 分账号存放，切到新 uid 后目标账号读自己的目录，
缺文件就是空人格 —— 这是真的会"丢"的东西，所以给勾选项。设置项、技能、界面偏好
存在 `~/.workbuddy` 根下，本机一份共用；工作空间记忆跟项目目录走。这三类切号前后
都是同一份，搬它无效，因此只在页脚写一句说明，不列成可勾选项。
"""
from __future__ import annotations

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QColor, QFont
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from .. import accounts as accounts_mod
from .. import align, copysession, deletionsync, memorymerge
from .. import spaces as spaces_mod, switch as switch_mod, uistate, vault
from . import icons, theme

_STEPS = ("目标与来源", "迁移内容", "确认")

# 树的列：名字列（带勾选框与层级）+ 判定列
C_NAME, C_KIND = 0, 1


class StepBadge(QLabel):
    """步骤徽标：①②③ + 标题，当前步高亮。"""

    def __init__(self, index: int, text: str, parent=None) -> None:
        super().__init__(parent)
        self._index = index
        self._text = text
        self.setObjectName("StepBadge")
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)

    def set_active(self, active: bool, done: bool = False) -> None:
        num = "✓" if done else str(self._index + 1)
        self.setText(f"{num}  {self._text}")
        if active:
            self.setStyleSheet(
                f"background:{theme.PRIMARY};color:#FFFFFF;border-radius:11px;"
                "padding:4px 12px;font-size:12px;"
            )
        elif done:
            self.setStyleSheet(
                f"background:{theme.PRIMARY_SOFT};color:{theme.PRIMARY_TEXT};"
                "border-radius:11px;padding:4px 12px;font-size:12px;"
            )
        else:
            self.setStyleSheet(
                f"background:{theme.BG_HOVER};color:{theme.TEXT_SECONDARY};"
                "border-radius:11px;padding:4px 12px;font-size:12px;"
            )


class SwitchAccountDialog(QDialog):
    """选择目标账号并勾选要搬的内容。对话框只收集意图，不执行任何写入。"""

    def __init__(
        self,
        account_list: list[accounts_mod.AccountInfo],
        labels: accounts_mod.AccountLabels,
        current_uid: str,
        base=None,
        parent=None,
        preselect_uid: str = "",
    ) -> None:
        super().__init__(parent)
        self._accounts = list(account_list or [])
        self._labels = labels
        self._current_uid = current_uid
        self._base = base
        self._preselect = preselect_uid or ""
        self._store = vault.Vault.load(base)
        self._plan: copysession.CopyPlan | None = None
        # 生成 `_plan` 时的口径（目标账号 / 源账号 / 删除同步开关）。来回翻步骤
        # 不该重算：`plan_copy` 要整库复制、再逐条读正文求 LF 字节数，实测几秒；
        # 而只要这三项没变，结果必然一样。
        self._plan_key: tuple[str, str, bool] | None = None
        self._deletion_plan: deletionsync.DeletionPlan | None = None
        self._target_uid = ""
        self._native_login_uid = ""
        self._persona_available = False
        self._persona_init = False
        self._persona_add: list[str] = []
        self._persona_conflict: list[str] = []
        self._memory_available = False
        self._memory_init = False
        self._step = 0
        # 首次布局之后禁止缩高（见 _fit_to_step）：缩高会在屏幕上留下旧底栏残影
        self._height_locked = False
        # 树上的勾选聚合由代码统一重算，重算期间必须屏蔽 itemChanged，
        # 否则「设置父节点 → 触发信号 → 再改子节点」会递归打转。
        self._tree_guard = False
        self._cid_items: dict[str, QTreeWidgetItem] = {}

        self.setWindowTitle("切换登录账号")
        # 宽度定值；高度由当前步骤的内容决定（见 _fit_to_step）——
        # 原来写死 580，三步里只有账号选择步最短，那一屏就空了一大截。
        self.resize(760, 520)
        self._build()
        # 从账号卡进来时目标已经定了，替用户选中（选中经 itemSelectionChanged
        # 定下 _target_uid）—— 否则要在列表里再找一遍自己刚点的那个
        if self._preselect:
            self._preselect_row()
        # 账号卡入口的语义是「就切到这个账号」：目标已定且凭据可切换（can_switch）
        # 时直达第 2 步，第 1 步徽标显示为已完成，仍可「上一步」回去改目标；目标
        # 没凭据或已失效则停在第 1 步并预选它，让「为什么不能切」摆在眼前。
        start = (
            1
            if self._target_uid and self._target_credential_ready()
            else 0
        )
        self._goto(start)
        # 必须在 show 之前摆好位置（见 _center_on_parent）
        self._center_on_parent()

    def _center_on_parent(self) -> None:
        """在 exec() 之前把窗口挪到父窗口正中。

        不这么做的话，窗口会先由系统在默认位置（屏幕左上角）成像一帧，
        Qt 再把它挪到中间 —— 用户看到的就是「角落闪一下空白窗」
        （2026-12-07 反馈）。`move()` 会置上 WA_Moved，QDialog 的
        `adjustPosition()` 之后就不再改写位置，也就不会再有第二次移动。
        """
        parent = self.parentWidget()
        if parent is None:
            return
        geo = parent.frameGeometry()
        self.move(
            geo.center().x() - self.width() // 2,
            geo.center().y() - self.height() // 2,
        )

    def _chrome_height(self) -> int:
        """除了步骤内容之外，窗口还要占多高（标题 / 副标题 / 步骤条 / 底栏 + 间距）。

        ★ 不能写 `self.sizeHint().height() - self.stack.sizeHint().height()`：
          QStackedWidget 的 sizeHint 取的是**所有页里最大的那个**，不是当前页。
          用它相减会把「迁移内容」那一页的高度算进固定区，于是切到账号选择步
          时窗口仍然那么高，下面空出一大块 —— 正是要修的那个毛病。
        """
        lay = self.layout()
        if lay is None:
            return 0
        total = lay.contentsMargins().top() + lay.contentsMargins().bottom()
        for i in range(lay.count()):
            item = lay.itemAt(i)
            w = item.widget()
            if w is self.stack:
                continue
            if w is not None:
                total += w.sizeHint().height()
            elif item.layout() is not None:
                total += item.layout().sizeHint().height()
        if lay.count() > 1:
            total += lay.spacing() * (lay.count() - 1)
        return total

    def _fit_to_step(self) -> None:
        """窗口高度 = 固定区 + 当前步骤内容高度，上限屏高 86%，下限 320。

        下限只防「内容极短时窗口缩成一条」，不负责撑场面 —— 撑出来的空白
        就是这个对话框原来「空荡荡」的来源。

        ★ 只允许**长高、不允许缩矮**（首次布局除外）。窗口在可见状态下缩高，
          Windows 不会重画刚腾出来的那块桌面，上一帧较高的底栏会残留在屏幕上，
          看起来就是「确认页下面还叠着一组上一步/取消/下一步」——2026-11-05
          用户截图里的多余部分。宁可让较矮的确认页多留一点空白，也不能留残影。
          每次改高度后同步 repaint 自身与父窗口，作为第二道保险。
        """
        page = self.stack.currentWidget()
        if page is None:
            return
        # 固定区优先用**实测值**（showEvent 里量的），没有才按 sizeHint 估。
        # ★ 估的值不可靠：带 wordWrap 的副标题在 760 宽下是一行，sizeHint 却
        #   按两行算，于是每步都多留一行空白。
        chrome = getattr(self, "_chrome_measured", 0) or self._chrome_height()
        screen = self.screen()
        cap = int(screen.availableGeometry().height() * 0.86) if screen else 760
        page_h = page.sizeHint().height()

        # ★ QStackedWidget 的最小高度取**所有页里最大的那个**：迁移内容页有棵树，
        #   它有 225px 的最小值，于是账号选择步（只需 144）也被顶着下不来，
        #   下面白出一大块。按当前页显式给一个最小高度，才能真的跟着步骤收放。
        self.stack.setMinimumHeight(page_h)

        need = chrome + page_h
        target = max(300, min(need, cap))
        if self._height_locked and target < self.height():
            target = self.height()
        self._height_locked = True
        if target == self.height():
            return
        self.resize(self.width(), target)
        # 构造期（还没 show）不必重绘：此时 repaint 父窗口既无意义，
        # 又会在窗口成像前多刷一帧，白白加一次闪白框的机会。
        if not self.isVisible():
            return
        # update() 只是把重绘排进队列，嵌套的 exec() 事件循环里可能一直不执行；
        # repaint() 是同步的。父窗口也要重画，否则腾出来的那块会留着旧像素。
        self.repaint()
        parent = self.parentWidget()
        if parent is not None:
            parent.repaint()

    def showEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        """显示后量一次真实固定区，再按当前步收紧。

        构造期拿不到真实字体与表格行高，`sizeHint` 估出来的固定区偏高，
        每步都会白留一行；这里用「窗口高 − 步骤区高」量真值。
        """
        super().showEvent(event)
        measured = self.height() - self.stack.geometry().height()
        if measured > 0:
            self._chrome_measured = measured
        self._fit_to_step()

    def _preselect_row(self) -> None:
        for i, info in enumerate(self._account_rows):
            if info.uid == self._preselect:
                self.tbl_accounts.selectRow(i)
                return

    # ------------------------------------------------------------ 界面
    def _build(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 14)
        root.setSpacing(12)

        self.lbl_title = QLabel("切换到另一个账号")
        self.lbl_title.setFont(_bold(16))
        root.addWidget(self.lbl_title)

        self.lbl_sub = QLabel()
        self.lbl_sub.setWordWrap(True)
        self.lbl_sub.setStyleSheet(f"color:{theme.TEXT_SECONDARY};font-size:12px;")
        root.addWidget(self.lbl_sub)

        badges = QHBoxLayout()
        badges.setSpacing(6)
        self.badges: list[StepBadge] = []
        for i, name in enumerate(_STEPS):
            b = StepBadge(i, name)
            badges.addWidget(b)
            self.badges.append(b)
            if i < len(_STEPS) - 1:
                line = QLabel("—")
                line.setStyleSheet(f"color:{theme.BORDER_STRONG};")
                badges.addWidget(line)
        badges.addStretch(1)
        root.addLayout(badges)

        self.stack = QStackedWidget()
        self.stack.addWidget(self._build_step_target())
        self.stack.addWidget(self._build_step_content())
        self.stack.addWidget(self._build_step_confirm())
        root.addWidget(self.stack, 1)

        foot = QHBoxLayout()
        self.btn_official_login = QPushButton("官方 OAuth 登录…")
        self.btn_official_login.setToolTip(
            "在浏览器打开官方授权页完成登录（主路径，不依赖客户端运行）；"
            "登录成功后凭据写入本机凭据库并自动选中该账号"
        )
        self.btn_official_login.clicked.connect(self._on_official_login)
        foot.addWidget(self.btn_official_login)
        self.btn_native_login = QPushButton("在客户端扫码登录…")
        self.btn_native_login.setToolTip(
            "切换到所选账号前，先关闭 WorkBuddy 并打开登录页；请在客户端内用该账号扫码登录。\n"
            "登录后该账号即成为当前登录身份，本工具会自动采集加密信封快照"
            "（source=client）并刷新账号页；之后可直接切换回来。"
        )
        self.btn_native_login.clicked.connect(self._on_native_login)
        foot.addWidget(self.btn_native_login)
        foot.addStretch(1)
        self.btn_back = QPushButton("上一步")
        self.btn_back.clicked.connect(self._on_back)
        self.btn_cancel = QPushButton("取消")
        self.btn_cancel.clicked.connect(self.reject)
        self.btn_next = QPushButton("下一步")
        self.btn_next.setObjectName("Primary")
        self.btn_next.clicked.connect(self._on_next)
        foot.addWidget(self.btn_back)
        foot.addWidget(self.btn_cancel)
        foot.addWidget(self.btn_next)
        root.addLayout(foot)

    # ---- 第一步：目标与来源
    def _build_step_target(self) -> QWidget:
        page = QWidget()
        v = QVBoxLayout(page)
        v.setContentsMargins(0, 4, 0, 0)
        v.setSpacing(8)

        cur = self._labels.display(self._current_uid) if self._current_uid else "未识别"
        self.lbl_source = QLabel(f"当前登录：{cur}")
        self.lbl_source.setStyleSheet(f"color:{theme.TEXT_PRIMARY};font-size:13px;")
        v.addWidget(self.lbl_source)

        hint = QLabel(
            "选择一个目标账号。只能切到「本机存有可用登录凭据」的账号；"
            "没有凭据或凭据已失效，就选中它，点左下角「在客户端扫码登录…」。"
        )
        hint.setWordWrap(True)
        hint.setStyleSheet(f"color:{theme.TEXT_SECONDARY};font-size:12px;")
        v.addWidget(hint)

        self.tbl_accounts = QTableWidget(0, 4)
        self.tbl_accounts.setHorizontalHeaderLabels(["目标账号", "编号", "会话", "凭据"])
        self.tbl_accounts.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.tbl_accounts.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.tbl_accounts.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.tbl_accounts.verticalHeader().setVisible(False)
        self.tbl_accounts.setAlternatingRowColors(True)
        hh = self.tbl_accounts.horizontalHeader()
        hh.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        hh.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        hh.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        hh.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        self.tbl_accounts.itemSelectionChanged.connect(self._on_target_changed)
        # 不加 stretch 系数：表格自己按行数定高，否则 3 个账号也会被拉成一整屏
        v.addWidget(self.tbl_accounts, 0)
        v.addStretch(1)

        self.lbl_target_note = QLabel()
        self.lbl_target_note.setWordWrap(True)
        self.lbl_target_note.setStyleSheet(f"color:{theme.WARN};font-size:12px;")
        v.addWidget(self.lbl_target_note)

        self._fill_accounts()
        return page

    def _fill_accounts(self) -> None:
        rows = [a for a in self._accounts if a.uid != self._current_uid]
        self.tbl_accounts.setRowCount(len(rows))
        for i, info in enumerate(rows):
            self.tbl_accounts.setItem(i, 0, QTableWidgetItem(info.name))
            self.tbl_accounts.setItem(i, 1, QTableWidgetItem(info.short))
            count = QTableWidgetItem(str(info.session_count or 0))
            count.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            self.tbl_accounts.setItem(i, 2, count)

            cred = self._store.get(info.uid)
            if cred is None:
                cell = QTableWidgetItem("未存凭据")
                cell.setForeground(Qt.GlobalColor.darkYellow)
                cell.setToolTip("该账号还没在这台机器上登录过，无法切换")
            elif cred.needs_relogin:
                cell = QTableWidgetItem("需重新登录")
                cell.setForeground(Qt.GlobalColor.darkYellow)
                cell.setToolTip(
                    f"{cred.source_text}；凭据形态 {cred.token_form}。\n"
                    f"登录凭据已被服务端拒绝（{cred.needs_relogin_reason or '已失效'}）；"
                    "请先在客户端内用该账号重新扫码登录一次。"
                )
            elif not cred.has_token:
                cell = QTableWidgetItem("凭据不完整")
                cell.setForeground(Qt.GlobalColor.darkYellow)
                cell.setToolTip(
                    f"{cred.source_text}；凭据形态 {cred.token_form}。\n"
                    "缺少可用的 accessToken，请先在客户端内用该账号扫码登录一次。"
                )
            else:
                cell = QTableWidgetItem(f"就绪 · {cred.expiry_text()}")
                cell.setForeground(Qt.GlobalColor.darkGreen)
                cell.setToolTip(
                    f"{cred.source_text}；凭据形态 {cred.token_form}；{cred.expiry_text()}"
                )
            self.tbl_accounts.setItem(i, 3, cell)
            # 把 uid 挂在第一列，避免另建一份映射表
            self.tbl_accounts.item(i, 0).setData(Qt.ItemDataRole.UserRole, info.uid)
        self._account_rows = rows
        self._fit_account_table()

    def _fit_account_table(self) -> None:
        """表格高度 = 表头 + 行数 × 行高，最多 5 行。

        ★ 原来它被 addWidget(..., 1) 拉伸填满整步，三个账号也占掉 400px，
          于是弹窗显得空荡荡。这里是「尺寸假设」那个反模式的直接修法：
          高度从内容算，不是按「可能有十几个账号」预留。
        """
        rows = self.tbl_accounts.rowCount()
        header = self.tbl_accounts.horizontalHeader().height() or 30
        row_h = self.tbl_accounts.verticalHeader().defaultSectionSize() or 30
        visible = min(max(rows, 1), 5)
        self.tbl_accounts.setFixedHeight(header + visible * row_h + 2)

    # ---- 第二步：迁移内容
    def _build_step_content(self) -> QWidget:
        page = QWidget()
        v = QVBoxLayout(page)
        v.setContentsMargins(0, 4, 0, 0)
        v.setSpacing(8)

        self.chk_copy = QCheckBox("复制会话到目标账号")
        self.chk_copy.setChecked(True)
        self.chk_copy.setStyleSheet("font-size:13px;")
        self.chk_copy.setToolTip(
            "每条会话生成一个新的 id 复制过去（原账号的那份不动）。\n"
            "这样两个账号都能看到同一段对话；不复制则目标账号是空的。"
        )
        self.chk_copy.toggled.connect(self._on_copy_toggled)
        v.addWidget(self.chk_copy)

        self.lbl_copy_note = QLabel()
        self.lbl_copy_note.setWordWrap(True)
        self.lbl_copy_note.setStyleSheet(f"color:{theme.TEXT_SECONDARY};font-size:12px;")
        self.lbl_copy_note.setContentsMargins(22, 0, 0, 0)
        v.addWidget(self.lbl_copy_note)

        self.tree_sessions = QTreeWidget()
        self.tree_sessions.setObjectName("SwitchTree")
        self.tree_sessions.setColumnCount(2)
        self.tree_sessions.setHeaderLabels(["会话 / 日期 · 空间", "判定"])
        self.tree_sessions.setRootIsDecorated(True)
        self.tree_sessions.setIndentation(14)
        self.tree_sessions.setUniformRowHeights(True)
        self.tree_sessions.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.tree_sessions.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        hh = self.tree_sessions.header()
        hh.setSectionResizeMode(C_NAME, QHeaderView.ResizeMode.Stretch)
        hh.setSectionResizeMode(C_KIND, QHeaderView.ResizeMode.ResizeToContents)
        self.tree_sessions.itemChanged.connect(self._on_tree_changed)
        v.addWidget(self.tree_sessions, 1)

        hint = QLabel(
            "按客户端左栏归组：对话（临时目录，二级是日期）／工作区（二级是空间名）。"
            "默认展开到二级，点日期或空间名才展开里面的会话。"
        )
        hint.setStyleSheet(f"color:{theme.TEXT_TERTIARY};font-size:11px;")
        hint.setContentsMargins(2, 0, 0, 0)
        v.addWidget(hint)

        row = QHBoxLayout()
        self.btn_all = QPushButton("全选可复制")
        self.btn_none = QPushButton("全不选")
        self.btn_all.clicked.connect(lambda: self._check_all(True))
        self.btn_none.clicked.connect(lambda: self._check_all(False))
        row.addWidget(self.btn_all)
        row.addWidget(self.btn_none)
        row.addStretch(1)
        self.lbl_copy_count = QLabel()
        self.lbl_copy_count.setStyleSheet(f"color:{theme.TEXT_SECONDARY};font-size:12px;")
        row.addWidget(self.lbl_copy_count)
        v.addLayout(row)

        self.chk_delete_sync = QCheckBox("同步删除状态（各账号会话存留一致）")
        self.chk_delete_sync.setStyleSheet("font-size:13px;")
        self.chk_delete_sync.setToolTip(
            "一段对话在多个账号里各有一份副本。任一份被删除后，其余副本在切换时\n"
            "一并标记为删除（软删除，正文保留，可恢复），并跳过复制，避免删了又出现。\n"
            "只作用于本地会话；云端会话跳过并提示。默认关闭，勾选后记住。"
        )
        # 偏好里存的是「上次怎么选的」；默认关闭，避免升级后第一次切换就改动别的账号
        self.chk_delete_sync.setChecked(uistate.load_switch_sync_delete(self._base))
        self.chk_delete_sync.toggled.connect(self._on_delete_toggled)
        v.addWidget(self.chk_delete_sync)
        self.lbl_delete_note = QLabel()
        self.lbl_delete_note.setWordWrap(True)
        self.lbl_delete_note.setStyleSheet(f"color:{theme.TEXT_SECONDARY};font-size:12px;")
        self.lbl_delete_note.setContentsMargins(22, 0, 0, 0)
        v.addWidget(self.lbl_delete_note)

        self.chk_restart = QCheckBox("切换后自动启动 WorkBuddy")
        self.chk_restart.setStyleSheet("font-size:13px;")
        self.chk_restart.setToolTip(
            "切换会先关闭 WorkBuddy（认证文件在运行中可能被回写，不能热改），\n"
            "这个开关只决定最后是否自动把它重新打开。\n"
            "不勾选则切完后保持关闭，登录身份已写好，你手动打开即可。\n"
            "默认开启；取消勾选会被记住。"
        )
        # 默认开启（与加开关前「固定重启」一致）；取消勾选才记住关掉
        self.chk_restart.setChecked(uistate.load_switch_restart(self._base))
        v.addWidget(self.chk_restart)

        self.chk_memory = QCheckBox("合并长期记忆")
        self.chk_memory.setStyleSheet("font-size:13px;")
        self.chk_memory.setToolTip(
            "把当前账号的长期记忆按内容并入目标账号：目标已有的小节不动，"
            "只补它没有的小节与条目。改写前会备份原文。"
        )
        v.addWidget(self.chk_memory)
        self.lbl_memory_note = QLabel()
        self.lbl_memory_note.setWordWrap(True)
        self.lbl_memory_note.setStyleSheet(f"color:{theme.TEXT_SECONDARY};font-size:12px;")
        self.lbl_memory_note.setContentsMargins(22, 0, 0, 0)
        v.addWidget(self.lbl_memory_note)

        self.chk_persona = QCheckBox("补齐人格文件")
        self.chk_persona.setStyleSheet("font-size:13px;")
        self.chk_persona.setToolTip(
            "把当前账号的人格文件（SOUL / IDENTITY / USER / BOOTSTRAP）补进目标账号。\n"
            "目标已有的文件一律不覆盖，只补它缺失的那些。"
        )
        v.addWidget(self.chk_persona)
        self.lbl_persona_note = QLabel()
        self.lbl_persona_note.setWordWrap(True)
        self.lbl_persona_note.setStyleSheet(f"color:{theme.TEXT_SECONDARY};font-size:12px;")
        self.lbl_persona_note.setContentsMargins(22, 0, 0, 0)
        v.addWidget(self.lbl_persona_note)

        shared = QLabel(
            "设置项、技能与界面偏好是这台电脑共用的一份，切换后仍是同一份；"
            "工作空间记忆跟着项目目录走 —— 这些都不随账号迁移。"
        )
        shared.setWordWrap(True)
        shared.setStyleSheet(
            f"color:{theme.TEXT_TERTIARY};font-size:11px;"
            f"background:{theme.BG_HOVER};border-radius:6px;padding:6px 8px;"
        )
        v.addWidget(shared)
        return page

    # ---- 第三步：确认
    def _build_step_confirm(self) -> QWidget:
        page = QWidget()
        v = QVBoxLayout(page)
        v.setContentsMargins(0, 4, 0, 0)
        v.setSpacing(10)

        self.lbl_confirm_head = QLabel()
        self.lbl_confirm_head.setFont(_bold(13))
        v.addWidget(self.lbl_confirm_head)

        self.lbl_steps = QLabel()
        self.lbl_steps.setWordWrap(True)
        self.lbl_steps.setStyleSheet("font-size:13px;")
        v.addWidget(self.lbl_steps)

        warn = QLabel(
            "执行时会关闭 WorkBuddy（未发送的输入会丢失、正在进行的对话会中断，包括当前这个）。"
            "\n执行前会把认证文件与数据库各备份一份到 wbsync-backup。"
        )
        warn.setWordWrap(True)
        warn.setStyleSheet(
            f"background:{theme.WARN_SOFT};color:{theme.WARN};border-radius:6px;"
            "padding:8px 10px;font-size:12px;"
        )
        v.addWidget(warn)

        self.lbl_confirm_note = QLabel()
        self.lbl_confirm_note.setWordWrap(True)
        self.lbl_confirm_note.setStyleSheet(f"color:{theme.TEXT_SECONDARY};font-size:12px;")
        v.addWidget(self.lbl_confirm_note)
        v.addStretch(1)
        return page

    # ------------------------------------------------------------ 数据
    def _recompute_plan(self) -> None:
        # 来回翻步骤时保留用户已经取消勾选的那些 —— 重算计划是为了反映目标账号
        # 的最新状态，不是为了把他的选择重置掉
        keep = set(self.checked_cids()) if self._cid_items else set()
        reselect = bool(keep) and self._plan is not None and self._plan.target_uid == self._target_uid

        plan = copysession.plan_copy(
            target_uid=self._target_uid,
            source_uid=self._current_uid,
            base=self._base,
            # 与执行口径一致：开关打开时，已在本机删除过的会话不再出现在可复制项里
            skip_deleted_family=self.chk_delete_sync.isChecked(),
        )
        # 目标账号里已有同一段对话的旧版本（短的那份是长的前缀）→ 追加缺的行，
        # 不再新建第二条。判据与「本机账号对齐」页完全一致，不另造规则。
        try:
            appended = align.annotate_appends(plan, self._target_uid, self._base)
        except Exception:  # noqa: BLE001 - 标注失败只影响要不要追加，不该挡住复制
            appended = 0
        self._plan = plan
        self._fill_sessions(plan, keep if reselect else None)
        self.lbl_copy_note.setText(
            f"源账号共 {len(plan.items)} 条会话，其中 {len(plan.copyable)} 条可复制"
            + (f"，{appended} 条将追加到已有会话（不新建）" if appended else "")
            + (f"，{len(plan.same_content)} 条已有相同内容" if plan.same_content else "")
            + (f"，{len(plan.duplicates)} 条之前已复制过" if plan.duplicates else "")
            + (
                f"，{plan.deleted_family_skipped} 条已删除不再复制"
                if plan.deleted_family_skipped
                else ""
            )
            + (f"，{len(plan.blocked)} 条不可复制" if plan.blocked else "")
            + "。"
        )
        self._refresh_copy_count()
        self._refresh_delete_note()
        self._refresh_persona_note()
        self._refresh_memory_note()
        self._plan_key = (self._target_uid, self._current_uid, self.chk_delete_sync.isChecked())

    def _plan_is_current(self) -> bool:
        """当前 `_plan` 是否已经对应「现在的目标 / 源 / 删除同步口径」。

        只为省掉重复计算：`plan_copy` 会先把会话库整份复制到临时目录，再逐条
        读正文算 LF 字节数，40 条量级就要几秒。用户「上一步 → 下一步」只是
        回头看一眼，没有任何口径变化，重算纯属白等（表现为光标转圈几秒）。
        """
        return self._plan is not None and self._plan_key == (
            self._target_uid,
            self._current_uid,
            self.chk_delete_sync.isChecked(),
        )

    def _refresh_persona_note(self) -> None:
        self._persona_add, self._persona_conflict = switch_mod.preview_persona(
            self._current_uid, self._target_uid, self._base
        )
        total = len(self._persona_add) + len(self._persona_conflict)
        self._persona_available = total > 0
        if not self._persona_available:
            self.chk_persona.setEnabled(False)
            self.chk_persona.setChecked(False)
            self.lbl_persona_note.setText(
                "源账号没有人格文件，或目标账号已全部齐备，无需补齐。"
            )
            return
        self.chk_persona.setEnabled(True)
        # 只在第一次可用时默认勾上：来回翻步骤不否定用户手动的取消
        if not self._persona_init:
            self._persona_init = True
            self.chk_persona.setChecked(True)
        note = f"目标账号缺 {len(self._persona_add)} 个，将补入"
        if self._persona_conflict:
            note += (
                f"；另有 {len(self._persona_conflict)} 个目标已有且内容不同，不覆盖"
            )
        self.lbl_persona_note.setText(note + "。")

    def _fill_sessions(self, plan: copysession.CopyPlan, keep: set[str] | None = None) -> None:
        """按「对话 / 工作区 → 日期·空间 → 会话」铺树。

        40 条会话平铺成 40 行时，用户看不出这批会话分属哪几个项目、也没有
        "哪几天聊过"的概念，还没法成批勾选，只能逐行点。三级之后默认展开到
        二级（日期/空间名可见、会话收起）：先看清要搬的是哪几天哪几个项目，
        需要时再点开某一组确认单条。
        """
        self._cid_items = {}
        self.tree_sessions.blockSignals(True)
        try:
            self.tree_sessions.clear()
            grouped = spaces_mod.group_sessions(plan.items)

            if grouped.chat_groups:
                chat_root = self._group_row(
                    spaces_mod.CHAT_LABEL,
                    len(grouped.chats),
                    "没有工作目录、或工作目录是客户端自动建的临时目录（纯对话，"
                    "不属于任何项目）；二级是那天的目录名",
                )
                for group in grouped.chat_groups:
                    node = self._node_row(
                        chat_root, group.label, group.count, group.path or group.key
                    )
                    for item in group.items:
                        self._leaf(node, item, keep)
                chat_root.setExpanded(True)

            if grouped.spaces:
                space_root = self._group_row(
                    spaces_mod.SPACE_ROOT_LABEL,
                    sum(g.count for g in grouped.spaces),
                    "按工作空间归类；二级是空间名，点它展开里面的会话",
                )
                for group in grouped.spaces:
                    node = self._node_row(
                        space_root, group.label, group.count, group.path or group.key
                    )
                    for item in group.items:
                        self._leaf(node, item, keep)
                # 展开到「空间名」这一层就停 —— 会话默认收起，界面才读得清
                space_root.setExpanded(True)

            self._sync_checks()
        finally:
            self.tree_sessions.blockSignals(False)

    def _group_row(self, label: str, count: int, tip: str = "") -> QTreeWidgetItem:
        """一级（对话 / 工作区）。括号里是**会话条数**：两区相加等于总条数。"""
        row = QTreeWidgetItem([f"{label} ({count})", ""])
        row.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsUserCheckable)
        row.setCheckState(C_NAME, Qt.CheckState.Checked)
        row.setFont(C_NAME, _semi(13))
        if tip:
            row.setToolTip(C_NAME, tip)
        self.tree_sessions.addTopLevelItem(row)
        return row

    def _node_row(
        self, parent: QTreeWidgetItem, label: str, count: int, tip: str = ""
    ) -> QTreeWidgetItem:
        """二级：对话区的日期/时间戳目录，或工作区的空间名。默认收起会话。"""
        row = QTreeWidgetItem(parent, [label, f"{count} 条"])
        row.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsUserCheckable)
        row.setCheckState(C_NAME, Qt.CheckState.Checked)
        row.setIcon(C_NAME, icons.glyph_icon("workspace", theme.TEXT_SECONDARY, 14))
        # 悬停给原始大小写的完整路径：两个同名空间（本机确实有两个 WorkBuddy
        # 目录）靠它分辨；对话则能看出是哪个临时目录
        if tip:
            row.setToolTip(C_NAME, tip)
        row.setForeground(C_KIND, QColor(theme.TEXT_TERTIARY))
        row.setExpanded(False)
        return row

    def _leaf(self, parent: QTreeWidgetItem, item, keep: set[str] | None) -> None:
        title = item.title or f"（无标题 · {accounts_mod.short_uid(item.cid)}）"
        leaf = QTreeWidgetItem(parent, [title, item.kind_text])
        # 列宽不够时 Qt 会省略标题；补一条 tooltip，至少悬停能看到全称
        leaf.setToolTip(0, title)
        leaf.setData(C_NAME, Qt.ItemDataRole.UserRole, item.cid)
        leaf.setToolTip(C_NAME, f"{title}\n{accounts_mod.short_uid(item.cid)}")
        if item.copyable:
            leaf.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsUserCheckable)
            checked = (item.cid in keep) if keep is not None else True
            leaf.setCheckState(
                C_NAME, Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked
            )
        else:
            # 云端 / Claw / 缺正文：勾了也复制不出来，干脆不给勾选框
            leaf.setFlags(Qt.ItemFlag.ItemIsEnabled)
            leaf.setForeground(C_NAME, QColor(theme.TEXT_TERTIARY))
        if item.block_reason or item.duplicate_of:
            leaf.setForeground(C_KIND, QColor(theme.TEXT_TERTIARY))
        self._cid_items[item.cid] = leaf

    # ---- 勾选聚合：父节点三态由子节点算出，点子节点也要回写父节点
    def _selectable_leaves(self, node: QTreeWidgetItem) -> list[QTreeWidgetItem]:
        out: list[QTreeWidgetItem] = []
        stack = [node.child(i) for i in range(node.childCount())]
        while stack:
            cur = stack.pop()
            if cur.childCount():
                stack.extend(cur.child(i) for i in range(cur.childCount()))
            elif cur.flags() & Qt.ItemFlag.ItemIsUserCheckable:
                out.append(cur)
        return out

    def _sync_checks(self) -> None:
        """自底向上重算三态。只由代码调用，调用方负责屏蔽 itemChanged。"""
        for i in range(self.tree_sessions.topLevelItemCount()):
            self._sync_node(self.tree_sessions.topLevelItem(i))

    def _sync_node(self, node: QTreeWidgetItem) -> Qt.CheckState | None:
        states: list[Qt.CheckState] = []
        for i in range(node.childCount()):
            child = node.child(i)
            if child.childCount():
                sub = self._sync_node(child)
                if sub is not None:
                    states.append(sub)
            elif child.flags() & Qt.ItemFlag.ItemIsUserCheckable:
                states.append(child.checkState(C_NAME))

        if not states:
            # 整组都没有可勾选的会话：去掉勾选框，别给一个点了没反应的框
            node.setFlags(Qt.ItemFlag.ItemIsEnabled)
            return None
        node.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsUserCheckable)
        if all(s == Qt.CheckState.Checked for s in states):
            agg = Qt.CheckState.Checked
        elif all(s == Qt.CheckState.Unchecked for s in states):
            agg = Qt.CheckState.Unchecked
        else:
            agg = Qt.CheckState.PartiallyChecked
        node.setCheckState(C_NAME, agg)
        return agg

    def _on_tree_changed(self, item: QTreeWidgetItem, column: int) -> None:
        """用户点了勾选框：父节点向下整组生效，任何节点改动都向上重算三态。"""
        if self._tree_guard or column != C_NAME:
            return
        self._tree_guard = True
        try:
            leaves = self._selectable_leaves(item)
            if leaves:
                target = (
                    Qt.CheckState.Checked
                    if item.checkState(C_NAME) != Qt.CheckState.Unchecked
                    else Qt.CheckState.Unchecked
                )
                for leaf in leaves:
                    leaf.setCheckState(C_NAME, target)
            # 叶子被点也要让父节点的三态跟着变，所以无条件重算一遍
            self._sync_checks()
        finally:
            self._tree_guard = False
        self._refresh_copy_count()

    def _refresh_copy_count(self) -> None:
        picked = self.checked_cids()
        total = len(self._plan.copyable) if self._plan else 0
        text = f"已勾选 {len(picked)} / {total} 条"
        # 勾上的里面已有相同内容的那些，执行时会被 `copy_items` 过滤掉；
        # 计数不写明白，用户会以为确认页说复制 14 条就真复制 14 条。
        same = {i.cid for i in (self._plan.same_content if self._plan else [])}
        extra = sum(1 for c in picked if c in same)
        if extra:
            text += f"（其中 {extra} 条已有相同内容，执行时跳过）"
        self.lbl_copy_count.setText(text)
        self._sync_next_enabled()

    def _refresh_delete_note(self) -> None:
        """勾选状态 -> 预览「会软删多少条」。只读，不写任何东西。

        预览口径与执行口径同源（同一个 `plan_sync`）：这里报 7 条，执行时就不会
        变成 9 条。云端会话不计入删除数，单独说明去处。
        """
        if not self.chk_delete_sync.isChecked():
            self._deletion_plan = None
            self.lbl_delete_note.setText(
                "关闭：切换只复制会话，不改动任何账号的删除标记。"
            )
            return
        plan = deletionsync.plan_sync(self._base)
        self._deletion_plan = plan
        text = plan.summary()
        if plan.cloud_count:
            text += "；云端会话请在客户端里删除并等云端同步"
        self.lbl_delete_note.setText(text + "。")

    def _refresh_memory_note(self) -> None:
        self._memory_available = bool(memorymerge.available(self._base))
        if not self._memory_available:
            self.chk_memory.setEnabled(False)
            self.chk_memory.setChecked(False)
            self.lbl_memory_note.setText("本机没有长期记忆文件，此项不可用。")
            return
        self.chk_memory.setEnabled(True)
        # 只在**第一次**可用时默认勾上：来回翻步骤不能把用户手动的取消改回去
        if not self._memory_init:
            self._memory_init = True
            self.chk_memory.setChecked(True)
        self.lbl_memory_note.setText(
            "目标账号已有的记忆小节会保留，只补入它没有的内容；改写前自动备份。"
        )

    # ------------------------------------------------------------ 交互
    def _goto(self, step: int) -> None:
        self._step = max(0, min(step, len(_STEPS) - 1))
        self.stack.setCurrentIndex(self._step)
        self._fit_to_step()
        # 切页后 sizeHint 要等一次布局才准（新页的控件还没被赋过几何），
        # 这里再排一次收紧，否则从「迁移内容」退回别的步骤会停在上一页的高度。
        QTimer.singleShot(0, self._fit_to_step)
        for i, badge in enumerate(self.badges):
            badge.set_active(i == self._step, done=i < self._step)

        if self._step == 0:
            self.lbl_title.setText("切换到哪个账号")
            self.lbl_sub.setText(
                "切换会先关闭 WorkBuddy，登录身份由认证文件决定 —— "
                "只使用客户端原生扫码登录采集到的加密信封凭据，不写软件签发的明文；"
                "没有目标账号的客户端凭据时，可点左下角「在客户端扫码登录…」。"
            )
        elif self._step == 1:
            self.lbl_title.setText(
                f"要一并迁移哪些内容到「{self._labels.name_of(self._target_uid)}」"
            )
            self.lbl_sub.setText("会话会以新 id 复制一份过去，源账号的那份保持不动。")
        else:
            self.lbl_title.setText("确认切换")
            self.lbl_sub.setText("下面列出即将发生的每一步，确认后开始执行。")

        self.btn_back.setVisible(self._step > 0)
        self.btn_next.setText("开始切换" if self._step == len(_STEPS) - 1 else "下一步")
        self.btn_next.setObjectName("Danger" if self._step == len(_STEPS) - 1 else "Primary")
        self.btn_next.style().unpolish(self.btn_next)
        self.btn_next.style().polish(self.btn_next)
        self.btn_official_login.setVisible(self._step == 0)
        self.btn_native_login.setVisible(self._step == 0)
        self._sync_next_enabled()

        if self._step == 1 and self._target_uid and not self._plan_is_current():
            # 先摆一句实话再开工：几秒的空窗里光有转圈光标，看着像卡死。
            # 口径没变（例如「上一步」回来看一眼再「下一步」）时整段跳过，
            # 树与勾选原样留着，不必重读一遍会话库。
            self.lbl_copy_note.setText("正在统计源账号的会话…")
            if self.isVisible():
                # 只在已经露出来的窗口上抽事件：构造期还没 show，没必要重入事件循环
                QApplication.processEvents()
            QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
            try:
                self._recompute_plan()
            finally:
                QApplication.restoreOverrideCursor()
        if self._step == 2:
            self._fill_confirm()

    def _on_target_changed(self) -> None:
        rows = self.tbl_accounts.selectionModel().selectedRows() if self.tbl_accounts.selectionModel() else []
        if not rows:
            self._target_uid = ""
            self._sync_next_enabled()
            return
        idx = rows[0].row()
        item = self.tbl_accounts.item(idx, 0)
        self._target_uid = str(item.data(Qt.ItemDataRole.UserRole) or "") if item else ""
        cred = self._store.get(self._target_uid)
        if cred is None:
            self.lbl_target_note.setText(
                "该账号在本机没有登录凭据，无法直接切换。请点下方「在客户端扫码登录…」，"
                "关闭客户端后用该账号扫码登录；登录后该账号即成为当前登录身份，"
                "本工具会自动采集凭据。"
            )
            self.lbl_target_note.setStyleSheet(f"color:{theme.WARN};font-size:12px;")
        elif cred.needs_relogin:
            detail = f"（{cred.needs_relogin_reason}）" if cred.needs_relogin_reason else ""
            self.lbl_target_note.setText(
                f"该账号的登录凭据已被服务端拒绝{detail}，不能直接切换。\n"
                "请点下方「在客户端扫码登录…」，在 WorkBuddy 客户端内用该账号重新扫码登录；"
                "登录后会自动采集新凭据。"
            )
            self.lbl_target_note.setStyleSheet(f"color:{theme.WARN};font-size:12px;")
            self._sync_next_enabled()
            return
        elif not cred.has_token:
            self.lbl_target_note.setText(
                f"该账号凭据缺少可用的 accessToken（{cred.source_text} / {cred.token_form}），"
                "无法写入认证文件。\n"
                "请点下方「在客户端扫码登录…」，在 WorkBuddy 客户端内用该账号扫码登录一次；"
                "登录后会自动采集凭据。"
            )
            self.lbl_target_note.setStyleSheet(f"color:{theme.WARN};font-size:12px;")
            self._sync_next_enabled()
            return
        else:
            # 凭据可写但仍可能已经过期：那句话原来只是陈述「重启后需重新登录」，
            # 用户看到后不知道下一步该点哪。这里把选择说清楚 —— 要么照常切
            # （切完重启仍在登录页时会要求重登），要么直接重登一次再切。
            expired = cred.expiry_text().startswith("登录已过期")
            note = f"凭据就绪（{cred.source_text}，{cred.token_form}，{cred.expiry_text()}）。"
            if expired:
                note += (
                    "\n凭据已过期但仍可切换；切完重启若停在登录页，"
                    "请点下方「在客户端扫码登录…」用该账号重扫一次即可。"
                )
            self.lbl_target_note.setText(note)
            self.lbl_target_note.setStyleSheet(
                f"color:{theme.WARN if expired else theme.PRIMARY_TEXT};font-size:12px;"
            )
        self._sync_next_enabled()

    def _on_copy_toggled(self, _checked: bool) -> None:
        self._refresh_copy_count()

    def _on_delete_toggled(self, _checked: bool) -> None:
        """勾选删除同步会改变「哪些会话可复制」，所以要把计划重算一遍。

        只刷新说明文字是不够的：已删除的会话必须从可勾选列表里消失，否则用户
        勾了它、确认页也写了会复制，执行时却被 `copy_items` 拦掉 —— 那是
        「说一套做一套」。重算要读正文指纹，慢，所以给等待光标。
        """
        self._refresh_delete_note()
        if self._step == 1 and self._target_uid:
            # 口径变了必须重算（`_recompute_plan` 内部会再刷一次删除说明，
            # 所以上面那次 `_refresh_delete_note` 的结果会被覆盖 —— 留着是为了
            # 非第 2 步时也能更新文案）。
            self.lbl_copy_note.setText("正在统计源账号的会话…")
            if self.isVisible():
                QApplication.processEvents()
            QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
            try:
                self._recompute_plan()
            finally:
                QApplication.restoreOverrideCursor()

    def _check_all(self, checked: bool) -> None:
        state = Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked
        self._tree_guard = True
        try:
            for leaf in self._cid_items.values():
                if leaf.flags() & Qt.ItemFlag.ItemIsUserCheckable:
                    leaf.setCheckState(C_NAME, state)
            self._sync_checks()
        finally:
            self._tree_guard = False
        self._refresh_copy_count()

    def _on_official_login(self) -> None:
        """官方 OAuth 登录（主路径）：登录成功后写入凭据库并选中该账号。"""
        from PySide6.QtWidgets import QMessageBox

        from .official_login_dialog import OfficialLoginDialog

        dialog = OfficialLoginDialog(parent=self, base=self._base)
        if not dialog.start():
            QMessageBox.warning(
                self,
                "官方 OAuth 登录",
                dialog.start_error or "申请官方登录失败，请稍后重试。",
            )
            return
        if not dialog.exec() or not dialog.credential:
            return
        uid = str(dialog.credential.get("uid") or "")
        name = dialog.credential.get("nickname") or uid[:8]
        self._store = vault.Vault.load(self._base)
        if uid and all(a.uid != uid for a in self._accounts):
            # 官方 OAuth 登录让这个账号第一次进入凭据库：补进列表并选中，
            # 用户可直接进入后续切换步骤。
            self._accounts.append(
                accounts_mod.AccountInfo(
                    uid=uid,
                    name=name,
                    short=accounts_mod.short_uid(uid),
                    is_primary=False,
                )
            )
        self._fill_accounts()
        if uid:
            for i, info in enumerate(self._account_rows):
                if info.uid == uid:
                    self.tbl_accounts.selectRow(i)
                    break
        self._sync_next_enabled()
        QMessageBox.information(
            self,
            "官方 OAuth 登录",
            f"已收录账号「{name}」并写入本机凭据库。\n\n"
            "可在账号页选择该账号后直接切换；若之后提示登录已过期，"
            "可再用「添加账号 → 官方 OAuth 登录」刷新凭据。",
        )

    def _target_credential_ready(self) -> bool:
        cred = self._store.get(self._target_uid)
        return cred is not None and cred.can_switch

    def _on_native_login(self) -> None:
        """请求主窗口触发客户端原生登录；关闭本向导后由主窗口接管。"""
        if not self._target_uid:
            from PySide6.QtWidgets import QMessageBox

            QMessageBox.information(
                self, "在客户端扫码登录", "请先在列表里选中要登录的目标账号。"
            )
            return
        self._native_login_uid = self._target_uid
        self.accept()

    def _sync_next_enabled(self) -> None:
        if self._step == 0:
            ok = bool(self._target_uid) and self._target_credential_ready()
            self.btn_next.setEnabled(ok)
            if not self._account_rows:
                self.btn_next.setEnabled(False)
            self.btn_native_login.setEnabled(bool(self._target_uid))
        elif self._step == 1:
            ok = True
            if self.chk_copy.isChecked() and self._plan is not None:
                ok = True  # 允许 0 条（此时只切身份），在确认页如实说明
            self.btn_next.setEnabled(ok)
        else:
            self.btn_next.setEnabled(True)

    def _fill_confirm(self) -> None:
        name = self._labels.name_of(self._target_uid)
        self.lbl_confirm_head.setText(f"即将切换到「{name}」")
        lines: list[str] = []

        if self.chk_copy.isChecked():
            picked = self.checked_cids()
            same = {i.cid for i in (self._plan.same_content if self._plan else [])}
            effective = [c for c in picked if c not in same]
            skipped = len(self._plan.duplicates) if self._plan else 0
            if effective:
                lines.append(f"· 把 {len(effective)} 条会话复制到目标账号（新 id，原账号不动）")
            else:
                lines.append("· 不复制任何会话（目标账号的会话列表保持原样）")
            if skipped:
                lines.append(f"· {skipped} 条之前已复制过，本次跳过")
            if len(picked) > len(effective):
                lines.append(
                    f"· {len(picked) - len(effective)} 条目标账号里已有相同内容，本次跳过"
                )
        else:
            lines.append("· 不复制会话")

        if self.sync_delete and self._deletion_plan is not None and self._deletion_plan.count:
            lines.append(
                f"· 把 {self._deletion_plan.count} 条已删除会话同步软删除到其他账号"
                "（正文保留，可恢复）"
            )
        elif self.sync_delete:
            # 勾了同步但没有待同步项（族内各份都已删除）时，必须说成「已同步」，
            # 不能再说「不同步删除状态」—— 那句话读起来像开关被关掉了，
            # 用户会以为自己上一步的勾选没被带上。
            lines.append("· 同步删除状态：各账号存留已一致，本次无需改动任何删除标记")
        else:
            lines.append("· 不改动删除状态（未勾选同步删除）")

        if self.chk_memory.isChecked() and self._memory_available:
            lines.append("· 合并长期记忆（只补目标没有的小节与条目）")
        else:
            lines.append("· 不合并长期记忆")

        if self.chk_persona.isChecked() and self._persona_available:
            lines.append(
                f"· 补齐 {len(self._persona_add)} 个人格文件到目标账号（已有的不覆盖）"
            )
        else:
            lines.append("· 不补齐人格文件")

        lines.append("· 备份认证文件与数据库到 wbsync-backup")
        lines.append(f"· 关闭 WorkBuddy，把登录身份写成「{name}」")
        if self.restart:
            lines.append("· 重新启动 WorkBuddy")
        else:
            lines.append("· 不再自动启动 WorkBuddy（请稍后手动打开）")
        self.lbl_steps.setText("\n".join(lines))

        cred = self._store.get(self._target_uid)
        notes = []
        if cred is not None and cred.expiry_text().startswith("登录已过期"):
            notes.append("目标账号的登录凭据已过期，重启后很可能需要在客户端重新登录一次。")
        if self.restart:
            notes.append(
                "启动后若仍在原账号，说明认证文件被客户端写回 —— 请先完全退出客户端再切一次。"
            )
        else:
            notes.append(
                "本次不自动启动；手动打开 WorkBuddy 后登录身份才会生效。"
            )
        self.lbl_confirm_note.setText("\n".join(notes))

    # ------------------------------------------------------------ 结果
    def _on_back(self) -> None:
        self._goto(self._step - 1)

    def _on_next(self) -> None:
        if self._step < len(_STEPS) - 1:
            self._goto(self._step + 1)
            return
        # 只在真正开始切换时记住这次的选择：中途取消不应该改掉偏好
        uistate.save_switch_sync_delete(self.sync_delete, self._base)
        uistate.save_switch_restart(self.restart, self._base)
        self.accept()

    def checked_cids(self) -> list[str]:
        """已勾选的会话 id。顺序沿用计划里的原顺序，方便确认页按空间复述。"""
        out: list[str] = []
        for cid, leaf in self._cid_items.items():
            if not (leaf.flags() & Qt.ItemFlag.ItemIsUserCheckable):
                continue
            if leaf.checkState(C_NAME) == Qt.CheckState.Checked:
                out.append(cid)
        return out

    # ------------------------------------------------------------ 输出
    @property
    def target_uid(self) -> str:
        return self._target_uid

    @property
    def native_login_uid(self) -> str:
        """用户点了「在客户端扫码登录…」时指定的目标 uid；空串 = 不是该流程。"""
        return self._native_login_uid

    @property
    def do_copy(self) -> bool:
        return self.chk_copy.isChecked()

    @property
    def do_persona(self) -> bool:
        return self.chk_persona.isChecked() and self._persona_available

    @property
    def do_memory(self) -> bool:
        return self.chk_memory.isChecked() and self._memory_available

    @property
    def sync_delete(self) -> bool:
        """是否把各账号的删除标记同步成一致。"""
        return self.chk_delete_sync.isChecked()

    @property
    def restart(self) -> bool:
        """切换完成后是否自动启动 WorkBuddy。"""
        return self.chk_restart.isChecked()

    def copy_cids(self) -> list[str] | None:
        """None = 不复制；列表（可能为空）= 复制勾选的这些。"""
        if not self.chk_copy.isChecked():
            return None
        return self.checked_cids()


def _bold(size: int) -> QFont:
    f = QFont()
    f.setPointSize(size)
    f.setWeight(QFont.Weight.DemiBold)
    return f


def _semi(size: int) -> QFont:
    """分组行用的小号半粗 —— 比正文重一点就够，整行加粗会把层级压过标题。"""
    f = QFont()
    f.setPointSizeF(size * 0.85)
    f.setWeight(QFont.Weight.DemiBold)
    return f
