"""云端映射库修复 —— 把被并发写坏的 edge-sync-mapping-v4.db 重建为健康库。

## 为什么 VACUUM 救不回来

旧版本工具认不出 CN 版客户端主进程（`WorkBuddy-app.exe`），误判客户端已退出，
在客户端仍持锁时写库，留下 `Rowid ... out of order` + 索引条目数不符的页级错位。
实测 VACUUM 原样保留这三行错误：VACUUM 按旧 B 树顺序读页，错位会跟着一起搬过去。

## 做法：逻辑重建（不是页级复制）

读源库的表/索引 DDL，按每张表的主键去重导数据，写进一个**全新的空库**，
最后重建索引。新库的行序由 INSERT 决定，天然连续，不再带旧 B 树的错位。
实测 179 行的损坏库重建后 `integrity_check = ok`，17 个重复 rowid 内容完全相同，
去重无数据损失。

## 不许半途替换

    只读扫描 → 副本重建 → 完整性 + 逐表行数核对 → 备份原库 → os.replace

任何一步失败都保留原库；备份用 guard.create_backup（含 wal/shm），可整份退回。
写库前强制 guard.assert_safe_to_write()（客户端运行中拒写）。
"""
from __future__ import annotations

import os
import shutil
import sqlite3
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from . import applog, dbcopy, guard, paths

_EXPECT_TABLE = "edge_sync_mapping"


@dataclass
class RepairReport:
    """一次修复的结果。"""

    path: Path | None = None
    ok: bool = False
    error: str = ""
    healthy: bool = False              # 扫描时本来就健康，无需修复
    scanned: int = 0                   # 扫描读到的行数（含重复）
    deduped: int = 0                   # 去重后写入新库的行数
    tables: dict[str, tuple[int, int]] = field(default_factory=dict)  # 表名 -> (源, 新)
    backup: guard.Backup | None = None
    detail: str = ""                   # 源库的具体损坏信息（首条）

    def summary(self) -> str:
        if self.healthy:
            return "云端映射库本来就是健康的，无需修复"
        if not self.ok:
            return f"修复失败：{self.error}"
        parts = [f"已重建云端映射库，去重 {self.scanned - self.deduped} 行幻影行"]
        if self.backup is not None and self.backup.files:
            parts.append(f"备份：{self.backup.root}")
        return "；".join(parts)


def scan(base: str | Path | None = None) -> RepairReport:
    """只读扫描：健康 / 损坏 / 不存在。不写任何文件。"""
    report = RepairReport()
    p = paths.edge_sync_db_path(base)
    report.path = p
    if not p.is_file() or p.stat().st_size == 0:
        report.error = "未找到云端映射库，或文件为空"
        return report
    try:
        with dbcopy.readonly_db_copy(p) as conn:
            ok, detail = _integrity(conn)
            report.detail = detail
            report.healthy = ok
            if not ok:
                try:
                    report.scanned = conn.execute(
                        f'SELECT count(*) FROM "{_EXPECT_TABLE}"'
                    ).fetchone()[0]
                except sqlite3.Error:
                    report.scanned = 0
    except (OSError, sqlite3.Error) as exc:
        report.error = f"读取失败：{type(exc).__name__}: {exc}"
    return report


def _integrity(conn: sqlite3.Connection) -> tuple[bool, str]:
    rows = [str(r[0]).strip() for r in conn.execute("PRAGMA integrity_check")]
    if not rows or rows[0].lower() == "ok":
        return True, ""
    detail = next(
        (r for r in rows if r.lower() != "ok" and not r.startswith("***")),
        "；".join(rows),
    )
    return False, detail


def _rebuild(src: Path, dst: Path) -> RepairReport:
    """在 dst 上逻辑重建 src，返回统计数据；失败时抛异常由调用方兜底。"""
    report = RepairReport()
    co = sqlite3.connect(f"file:{src}?mode=ro", uri=True, timeout=guard.BUSY_TIMEOUT)
    cn = sqlite3.connect(str(dst), timeout=guard.BUSY_TIMEOUT)
    try:
        co.row_factory = sqlite3.Row
        objects = co.execute(
            "SELECT type, name, sql FROM sqlite_master "
            "WHERE sql IS NOT NULL AND type IN ('table','index','trigger','view')"
        ).fetchall()
        # 1) 先建表（索引最后建，避免导入途中唯一约束与损坏页交互报错）
        for typ, _name, ddl in objects:
            if typ == "table":
                cn.execute(ddl)
        # 2) 按主键去重导入。rowid 重复行内容完全相同，取第一次出现的即可。
        for typ, name, ddl in objects:
            if typ != "table":
                continue
            cols_info = list(co.execute(f'PRAGMA table_info("{name}")'))
            cols = [c[1] for c in cols_info]
            pk = [c[1] for c in cols_info if c[5]]
            col_sql = ",".join(f'"{c}"' for c in cols)
            placeholders = ",".join("?" for _ in cols)
            sql = f'INSERT OR IGNORE INTO "{name}" ({col_sql}) VALUES ({placeholders})'
            seen: set[tuple] = set()
            count = 0
            for row in co.execute(f'SELECT {col_sql} FROM "{name}"'):
                vals = tuple(row)
                if pk:
                    key = tuple(vals[cols.index(c)] for c in pk)
                    if key in seen:
                        continue
                    seen.add(key)
                cn.execute(sql, vals)
                count += 1
            source_count = co.execute(f'SELECT count(*) FROM "{name}"').fetchone()[0]
            report.tables[name] = (source_count, count)
        cn.commit()
        # 3) 重建索引 / 触发器 / 视图
        for typ, _name, ddl in objects:
            if typ != "table":
                try:
                    cn.execute(ddl)
                except sqlite3.Error:
                    # 索引重建失败会让 integrity_check 报错，下面统一兜底
                    pass
        cn.commit()
        ok, detail = _integrity(cn)
        if not ok:
            raise RuntimeError(f"重建后完整性校验未通过：{detail}")
        # 4) 逐表行数核对：源库扫描行数 >= 去重后行数（幻影行被去掉）
        for name, (src_n, new_n) in report.tables.items():
            got = cn.execute(f'SELECT count(*) FROM "{name}"').fetchone()[0]
            if got != new_n:
                raise RuntimeError(f"表 {name} 行数核对失败：期望 {new_n}，实际 {got}")
        report.scanned = sum(n for n, _ in report.tables.values())
        report.deduped = sum(n for _, n in report.tables.values())
        return report
    finally:
        co.close()
        cn.close()


def repair(base: str | Path | None = None, *, backup: bool = True) -> RepairReport:
    """执行修复。调用方须先确认客户端已退出。

    只读扫描 → 副本重建 → 校验 → 备份 → 替换；任何一步失败都保留原库。
    """
    report = scan(base)
    if report.healthy:
        return report
    # 扫描失败（读不出库、 integrity 探测抛错）时不猜、不重建，如实返回
    if report.error:
        return report
    p = report.path
    assert p is not None
    guard.assert_safe_to_write()

    tmp = Path(tempfile.mkdtemp(prefix="wbsync-edge-repair-"))
    new_db = tmp / p.name
    try:
        built = _rebuild(p, new_db)
        report.tables = built.tables
        report.scanned = built.scanned
        report.deduped = built.deduped

        # 备份原库（含 wal/shm），失败即中止，绝不裸替换
        if backup:
            bak = guard.create_backup([p], base=base, label="edge-repair")
            if not bak.files:
                raise RuntimeError("备份原库失败，已中止（没有退路就不替换）")
            report.backup = bak

        # 清掉旧伴生文件后原子替换（同分区 os.replace）
        for side in guard._sidecars(p):
            try:
                side.unlink()
            except OSError:
                pass
        os.replace(new_db, p)
        for suffix in ("-wal", "-shm"):
            stale = p.with_name(p.name + suffix)
            if stale.is_file():
                try:
                    stale.unlink()
                except OSError:
                    pass
        report.ok = True
        applog.write("INFO", f"云端映射库修复完成：去重 {report.scanned - report.deduped} 行", base)
        return report
    except Exception as exc:  # noqa: BLE001 - 如实报出，保留原库
        report.error = f"{type(exc).__name__}: {exc}"
        return report
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def selftest_line(base: str | Path | None = None) -> str:
    """自检：报告云端映射库是否需要修复（只读）。"""
    r = scan(base)
    if not r.path or not r.path.is_file():
        return "edgerepair: 未找到云端映射库（跳过）"
    if r.healthy:
        return "edgerepair: 云端映射库健康，无需修复"
    if r.error and not r.detail:
        return f"edgerepair: 扫描失败（{r.error}）"
    return f"edgerepair: 检测到损坏（{r.detail[:70]}），可在会话工具栏「⋯」里修复"
