"""导入账号备份文件对话框 —— 选文件、预览勾选、导入凭据库。

备份格式兼容参考项目导出的账号 JSON 数组、`{accounts: [...]}` 账号库，
以及本工具 vault 的 `{accounts: {uid: {...}}}`；解析逻辑在 `vault.py`，
本对话框只负责展示预览与收集勾选结果。
"""
from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

from .. import vault
from . import theme


class ImportAccountsDialog(QDialog):
    def __init__(self, parent=None, base=None) -> None:
        super().__init__(parent)
        self._base = base
        self._text = ""
        self._previews: list[vault.BackupPreview] = []
        self.result: vault.BackupImportResult | None = None
        self.setWindowTitle("导入账号备份")
        self.resize(600, 420)
        self.setModal(True)
        self._build()

    def _build(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 14)
        root.setSpacing(10)

        title = QLabel("导入备份文件")
        title.setStyleSheet(
            f"font-size:16px;font-weight:600;color:{theme.TEXT_PRIMARY};"
        )
        root.addWidget(title)
        hint = QLabel(
            "选择导出的 JSON 账号备份。导入前可预览并勾选要恢复的账号；"
            "与本地同 uid 的账号会被备份凭据覆盖（并清除失效标记）。"
        )
        hint.setWordWrap(True)
        hint.setStyleSheet(f"font-size:12px;color:{theme.TEXT_SECONDARY};")
        root.addWidget(hint)

        pick_row = QHBoxLayout()
        self.lbl_file = QLabel("尚未选择备份文件")
        self.lbl_file.setStyleSheet(f"color:{theme.TEXT_SECONDARY};")
        self.lbl_file.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        pick_row.addWidget(self.lbl_file, 1)
        self.btn_pick = QPushButton("选择备份文件…")
        self.btn_pick.clicked.connect(self._choose_file)
        pick_row.addWidget(self.btn_pick)
        root.addLayout(pick_row)

        self.lbl_summary = QLabel("")
        self.lbl_summary.setStyleSheet(f"font-size:12px;color:{theme.TEXT_SECONDARY};")
        root.addWidget(self.lbl_summary)

        self.tbl = QTableWidget(0, 4)
        self.tbl.setHorizontalHeaderLabels(["选择", "账号", "账号编号", "状态"])
        self.tbl.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.tbl.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.tbl.verticalHeader().setVisible(False)
        header = self.tbl.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Fixed)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        self.tbl.setColumnWidth(0, 48)
        self.tbl.itemChanged.connect(self._on_item_changed)
        root.addWidget(self.tbl, 1)

        foot = QHBoxLayout()
        foot.addStretch(1)
        self.btn_cancel = QPushButton("取消")
        self.btn_cancel.clicked.connect(self.reject)
        foot.addWidget(self.btn_cancel)
        self.btn_import = QPushButton("导入所选")
        self.btn_import.setObjectName("Primary")
        self.btn_import.setEnabled(False)
        self.btn_import.clicked.connect(self._do_import)
        foot.addWidget(self.btn_import)
        root.addLayout(foot)

    # ------------------------------------------------------------ 文件读取与预览
    def _choose_file(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self,
            "选择账号备份文件",
            "",
            "JSON 文件 (*.json);;所有文件 (*)",
        )
        if not path:
            return
        try:
            text = Path(path).read_text(encoding="utf-8-sig")
        except OSError as exc:
            QMessageBox.warning(self, "导入账号备份", f"读取文件失败：{exc}")
            return
        self.load_text(text, path)

    def load_text(self, text: str, path: str = "") -> bool:
        """加载备份文本生成预览；解析失败提示并保留原列表。"""
        try:
            previews = vault.preview_account_backup(text)
        except ValueError as exc:
            QMessageBox.warning(self, "导入账号备份", str(exc))
            return False
        self._text = text
        self._previews = previews
        if path:
            self.lbl_file.setText(Path(path).name)
            self.lbl_file.setToolTip(path)
        else:
            self.lbl_file.setText("已加载备份内容")
        importable = sum(1 for p in previews if p.importable)
        self.lbl_summary.setText(
            f"共 {len(previews)} 条记录，可导入 {importable} 条"
            + (f"，跳过 {len(previews) - importable} 条" if importable < len(previews) else "")
        )
        self._fill_table()
        return True

    def _fill_table(self) -> None:
        self.tbl.blockSignals(True)
        try:
            self.tbl.setRowCount(len(self._previews))
            for row, p in enumerate(self._previews):
                check = QTableWidgetItem("")
                if p.importable:
                    check.setFlags(
                        Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEnabled
                    )
                    check.setCheckState(Qt.CheckState.Checked)
                else:
                    check.setFlags(Qt.ItemFlag.NoItemFlags)
                self.tbl.setItem(row, 0, check)

                self.tbl.setItem(row, 1, QTableWidgetItem(p.nickname or p.uid[:8] or "（未知）"))
                uid_item = QTableWidgetItem(p.uid[:16] if p.uid else "—")
                uid_item.setToolTip(p.uid)
                self.tbl.setItem(row, 2, uid_item)

                status = QTableWidgetItem("可导入" if p.importable else (p.reason or "不可导入"))
                status.setForeground(
                    Qt.GlobalColor.darkGreen if p.importable else Qt.GlobalColor.darkYellow
                )
                self.tbl.setItem(row, 3, status)
        finally:
            self.tbl.blockSignals(False)
        self._on_item_changed()

    def _selected_indexes(self) -> list[int]:
        picked: list[int] = []
        for row, p in enumerate(self._previews):
            item = self.tbl.item(row, 0)
            if (
                p.importable
                and item is not None
                and item.checkState() == Qt.CheckState.Checked
            ):
                picked.append(p.index)
        return picked

    def _on_item_changed(self, _item=None) -> None:
        self.btn_import.setEnabled(bool(self._selected_indexes()))

    # ------------------------------------------------------------ 导入
    def _do_import(self) -> None:
        indexes = self._selected_indexes()
        if not indexes:
            return
        try:
            store = vault.Vault.load(self._base)
            result = store.import_account_backup(self._text, indexes=indexes)
        except (OSError, ValueError) as exc:
            QMessageBox.warning(self, "导入账号备份", f"导入失败：{exc}")
            return
        self.result = result
        self.accept()
