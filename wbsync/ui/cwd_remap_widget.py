"""工作空间映射页签控件 —— 在两个导入对话框里复用。

只负责「展示 + 收集勾选」，不碰任何数据；真正的改路径 / 移正文交给
`importer.execute_import`（它接收这里收集到的映射）。

列：勾选 · 源工作空间（本机不存在）· 会话数 · 改为（本机路径，记忆项带蓝标）。

## 为什么可以按「已勾选会话」过滤

同步包导入屏允许逐条勾选会话，勾掉之后那条会话根本不会写入，它的映射也就
没有意义。`set_active()` 只改行的可见性、不重建行：重建会把用户已经手输的
目标路径和输入焦点一起弄丢，而过滤恰恰发生在用户来回切勾选的时刻。
"""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QHeaderView,
    QLabel,
    QLineEdit,
    QPushButton,
    QHBoxLayout,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from .. import rehome
from ..importer import CwdRemapPlan

C_CHECK, C_OLD, C_COUNT, C_NEW = range(4)

_MEMORY_TAG_STYLE = (
    "color:#185FA5;background:#E6F1FB;font-size:11px;"
    "padding:2px 6px;border-radius:4px;"
)


class CwdRemapWidget(QWidget):
    """失效源 cwd → 本机落点 的批量勾选表。"""

    def __init__(self, remaps: list[CwdRemapPlan], parent=None) -> None:
        super().__init__(parent)
        self._remaps: list[CwdRemapPlan] = list(remaps)
        self._edits: dict[str, QLineEdit] = {}
        self._rows: dict[str, int] = {}
        self._counts: dict[str, QLabel] = {}
        self.table: QTableWidget | None = None
        # None = 不过滤（逐条导入那类入口不调 set_active）；集合 = 只展示与这些会话相关的行
        self._active: set[str] | None = None
        self._build()

    def _build(self) -> None:
        v = QVBoxLayout(self)
        v.setContentsMargins(0, 8, 0, 0)
        v.setSpacing(6)

        if not self._remaps:
            lab = QLabel("包内所有会话的工作空间在本机都存在，无需映射。")
            lab.setObjectName("HintLabel")
            v.addWidget(lab)
            return

        note = QLabel(
            "这些会话的源工作空间在本机不存在；勾选后会直接导入为本机路径，不产生死工作区。"
            "蓝标「记忆」= 上次在此机设过，可直接用也可改。"
        )
        note.setObjectName("HintLabel")
        note.setWordWrap(True)
        v.addWidget(note)

        table = QTableWidget(len(self._remaps), 4)
        self.table = table
        table.setHorizontalHeaderLabels(
            ["", "源工作空间（本机不存在）", "会话", "改为（本机路径）"]
        )
        table.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        table.setShowGrid(False)
        table.verticalHeader().setVisible(False)
        hh = table.horizontalHeader()
        hh.setDefaultAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        hh.setSectionResizeMode(C_CHECK, QHeaderView.ResizeMode.Fixed)
        table.setColumnWidth(C_CHECK, 34)
        hh.setSectionResizeMode(C_COUNT, QHeaderView.ResizeMode.Fixed)
        table.setColumnWidth(C_COUNT, 78)
        hh.setSectionResizeMode(C_OLD, QHeaderView.ResizeMode.Stretch)
        hh.setSectionResizeMode(C_NEW, QHeaderView.ResizeMode.Stretch)

        for r, m in enumerate(self._remaps):
            table.setRowHeight(r, 34)
            self._rows[m.source_cwd] = r

            check = QTableWidgetItem()
            check.setFlags(Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEnabled)
            # 默认全部勾选：导入即修好是主诉求
            check.setCheckState(Qt.CheckState.Checked)
            table.setItem(r, C_CHECK, check)

            old = QLabel(m.source_cwd)
            old.setToolTip(m.source_cwd)
            table.setCellWidget(r, C_OLD, old)

            cnt = QLabel(self._count_text(m))
            cnt.setObjectName("HintLabel")
            cnt.setToolTip("已勾选会话数 / 该工作空间在包内的会话总数")
            table.setCellWidget(r, C_COUNT, cnt)
            self._counts[m.source_cwd] = cnt

            cell = QWidget()
            cl = QHBoxLayout(cell)
            cl.setContentsMargins(0, 0, 0, 0)
            cl.setSpacing(6)
            edit = QLineEdit(m.suggested_target)
            edit.setPlaceholderText("留空则不映射")
            cl.addWidget(edit, 1)
            if m.from_memory:
                tag = QLabel("记忆")
                tag.setStyleSheet(_MEMORY_TAG_STYLE)
                cl.addWidget(tag)
            table.setCellWidget(r, C_NEW, cell)
            self._edits[m.source_cwd] = edit

        v.addWidget(table, 1)

        row = QHBoxLayout()
        row.setSpacing(8)
        self._btn_all = QPushButton("全选")
        self._btn_all.clicked.connect(lambda: self._set_all(True))
        self._btn_none = QPushButton("全不选")
        self._btn_none.clicked.connect(lambda: self._set_all(False))
        row.addWidget(self._btn_all)
        row.addWidget(self._btn_none)
        row.addStretch(1)
        v.addLayout(row)

    # ---------------------------------------------------------- 过滤
    def set_active(self, cids) -> None:
        """只展示与这批会话相关的映射行；传 None 表示不过滤。

        调用方（同步包导入屏）在会话勾选变化后传入「已勾选的会话 cid」：
        一条映射若在已勾选会话里找不到任何承载者，就把它藏起来 —— 那张表
        原本会列出包里全部失效工作空间，用户勾掉一半会话后仍对着满屏映射，
        既分不清哪些会真生效，也容易把不该改的工作空间也改一遍。
        """
        self._active = None if cids is None else {str(c) for c in cids}
        self._apply_visibility()

    def active_count(self) -> int:
        """当前可见的映射行数（即与已勾选会话相关的条数）。"""
        if self.table is None:
            return 0
        return sum(
            1
            for m in self._remaps
            if self._rows.get(m.source_cwd) is not None
            and not self.table.isRowHidden(self._rows[m.source_cwd])
        )

    def _count_text(self, m: CwdRemapPlan) -> str:
        """「已勾 / 共」：勾选会话数比该工作空间在包内的总数。

        没有 cid 信息时退回总数（只有旧的调用路径会走到，正常构造必带 cid）。
        """
        if self._active is None or not m.session_cids:
            return str(m.session_count)
        return f"{len(set(m.session_cids) & self._active)} / {m.session_count}"

    def _apply_visibility(self) -> None:
        if self.table is None:
            return
        for m in self._remaps:
            row = self._rows.get(m.source_cwd)
            if row is None:
                continue
            hit = (
                self._active is None
                or not m.session_cids
                or bool(set(m.session_cids) & self._active)
            )
            self.table.setRowHidden(row, not hit)
            label = self._counts.get(m.source_cwd)
            if label is not None:
                label.setText(self._count_text(m))
        visible = self.active_count()
        for btn in (self._btn_all, self._btn_none):
            btn.setEnabled(visible > 0)

    def _set_all(self, on: bool) -> None:
        state = Qt.CheckState.Checked if on else Qt.CheckState.Unchecked
        for r in range(self.table.rowCount()):
            # 看不见的行不动：用户按的是「全选当前看到的这些」
            if self.table.isRowHidden(r):
                continue
            it = self.table.item(r, C_CHECK)
            if it is not None:
                it.setCheckState(state)

    def choices(self) -> dict[str, str]:
        """返回勾选且非空的映射：归一化源 cwd → 本机 cwd。"""
        out: dict[str, str] = {}
        if self.table is None:
            return out
        for r, m in enumerate(self._remaps):
            if self.table.isRowHidden(r):
                continue
            it = self.table.item(r, C_CHECK)
            edit = self._edits.get(m.source_cwd)
            if it is None or it.checkState() != Qt.CheckState.Checked or edit is None:
                continue
            new = edit.text().strip().replace("\\", "/")
            if not new:
                continue
            out[rehome.normalize(m.source_cwd)] = new
        return out
