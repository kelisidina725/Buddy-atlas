"""删除同步 —— 让各账号的「会话存留」保持一致。

## 为什么需要它

复制会话是「一条对话在多个账号各有一份」，每份都有自己的 cid。删除只作用于
被删的那一份：在 A 里删掉某条对话后，B 里那份副本依然存活。于是下一次从 B
切回 A 时，它会被当成「源账号独有会话」再复制回来 —— 用户看到的就是
「删过的会话又出现了」。这不是复制逻辑写错，而是删除标记从来没有跨账号传播。

本模块只做一件事：**把族内任意一份的删除，同步成整族的删除**。

## 族怎么认

`wbsync-copies.json` 里记着 `源 cid → 目标账号的新 cid`（新账本另有 `origin_cid`
指向家族根）。沿这条链回溯到根，同一段对话在各账号里的副本就归成一族。
没被本工具复制过的会话自成一族 —— 它们没有任何副本，永远不会被误删。

## 为什么只写 deleted_at

`deleted_at` 是客户端的软删除标记（实测为毫秒时间戳；`IS NULL` 即存活）。
写它等于「在客户端里点了删除」：会话从侧边栏消失，正文与云端映射原样保留，
可以随时用「恢复已删除会话」或备份找回。物理删除不在本模块范围内。

## 两条边界

- **云端会话（`transport == 'cloud'`）一律跳过**：本地删行的信号会被云端
  对账覆盖，删了也可能重新下发（README 记过 26 条一次性回流）。这类会话
  只计数、写进报告，由用户在客户端里删除并等云端同步。
- **族内的云端副本也不作为删除来源**：它们的 `deleted_at` 常为 `-1`（云端
  形态），把它当「用户主动删除」会顺带删掉本地副本。只认本地会话的删除标记。

## 顺序与可回退性

先在只读副本上算计划 → 执行前备份整库 → 在临时副本上改完再原子替换
（`guard.DbEditSession`）→ 写后校验。备份失败即中止：这是会改动既有行的
操作，没有可退回的凭据就不该动手。
"""
from __future__ import annotations

import os
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import copysession, dbcopy, guard, paths


# ---------------------------------------------------------------- 数据结构


@dataclass
class DeletionItem:
    """一条将被软删除的会话（已确认族内有删除标记）。"""

    cid: str
    user_id: str
    title: str = ""
    transport: str = ""


@dataclass
class DeletionPlan:
    """删除同步计划。`plan_sync` 只读，不写任何东西。"""

    targets: list[DeletionItem] = field(default_factory=list)
    cloud_skipped: list[DeletionItem] = field(default_factory=list)
    families: int = 0
    db_path: Path | None = None
    warnings: list[str] = field(default_factory=list)

    @property
    def count(self) -> int:
        return len(self.targets)

    @property
    def cloud_count(self) -> int:
        return len(self.cloud_skipped)

    @property
    def empty(self) -> bool:
        return not self.targets

    def summary(self) -> str:
        if not self.targets and not self.cloud_skipped:
            return "各账号的会话存留已经一致，无需同步删除"
        parts = [f"将软删除 {self.count} 条"]
        if self.cloud_count:
            parts.append(f"云端会话 {self.cloud_count} 条跳过")
        return "，".join(parts)


@dataclass
class DeletionReport:
    """删除同步结果。error 非空 = 一条都没写。"""

    marked: int = 0
    cloud_skipped: int = 0
    backup: guard.Backup | None = None
    verified: bool = True
    error: str = ""
    warnings: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.error

    def summary(self) -> str:
        if self.error:
            return f"删除同步未完成：{self.error}"
        if not self.marked:
            return "无需同步删除"
        parts = [f"已同步软删除 {self.marked} 条"]
        if self.cloud_skipped:
            parts.append(f"云端会话 {self.cloud_skipped} 条跳过")
        return "，".join(parts)


# ---------------------------------------------------------------- 只读盘点


def _read_sessions(conn) -> list[dict]:
    """读出全部会话的判定所需列。列缺失时按「未删除、非云端」处理。"""
    cols = {r[1] for r in conn.execute('PRAGMA table_info("sessions")')}
    if "id" not in cols:
        return []
    want = [c for c in ("id", "user_id", "title", "custom_title", "transport", "deleted_at") if c in cols]
    rows = conn.execute(f'SELECT {", ".join(want)} FROM "sessions"').fetchall()
    out: list[dict] = []
    for raw in rows:
        d = dict(raw)
        cid = str(d.get("id") or "")
        if not cid:
            continue
        title = ""
        for key in ("custom_title", "title"):
            value = d.get(key)
            if isinstance(value, str) and value.strip():
                title = value.strip()
                break
        transport = str(d.get("transport") or "")
        out.append(
            {
                "cid": cid,
                "user_id": str(d.get("user_id") or ""),
                "title": title,
                "transport": transport,
                "cloud": transport.lower() == "cloud",
                "deleted": d.get("deleted_at") is not None,
            }
        )
    return out


def plan_sync(base: str | os.PathLike[str] | None = None) -> DeletionPlan:
    """算出「哪些存活会话该跟着族内的删除一起软删」。**只读**。"""
    plan = DeletionPlan(db_path=paths.workbuddy_db_path(base))
    db = plan.db_path
    if db is None or not db.is_file():
        plan.warnings.append(f"找不到会话数据库：{db}")
        return plan

    produced = copysession.lineage(copysession.load_ledger(base))
    try:
        with dbcopy.readonly_db_copy(db) as conn:
            rows = _read_sessions(conn)
    except Exception as exc:  # noqa: BLE001 - 只读失败不该拖垮切换
        plan.warnings.append(f"读取会话库失败：{type(exc).__name__}: {exc}")
        return plan

    families: dict[str, list[dict]] = {}
    for row in rows:
        families.setdefault(copysession.canonical_cid(row["cid"], produced), []).append(row)

    for members in families.values():
        # 只认本地会话的删除标记；云端 -1 是客户端形态，不是用户意图
        if not any(m["deleted"] and not m["cloud"] for m in members):
            continue
        plan.families += 1
        for m in members:
            if m["deleted"]:
                continue
            item = DeletionItem(
                cid=m["cid"],
                user_id=m["user_id"],
                title=m["title"],
                transport=m["transport"],
            )
            if m["cloud"]:
                plan.cloud_skipped.append(item)
            else:
                plan.targets.append(item)

    plan.targets.sort(key=lambda i: (i.user_id, i.cid))
    plan.cloud_skipped.sort(key=lambda i: (i.user_id, i.cid))
    return plan


# ---------------------------------------------------------------- 执行


def execute_sync(
    plan: DeletionPlan,
    base: str | os.PathLike[str] | None = None,
    backup: bool = True,
) -> DeletionReport:
    """把计划中的会话写成软删除。会先断言客户端已退出。

    失败语义：`error` 非空表示**一条都没写**（备份失败、打开失败、校验失败）。
    部分行没命中（已被客户端删掉、或行已不存在）不算失败 —— 结果与目标一致。
    """
    report = DeletionReport(cloud_skipped=plan.cloud_count)
    report.warnings.extend(plan.warnings)
    if not plan.targets:
        return report

    guard.assert_safe_to_write()

    db = plan.db_path or paths.workbuddy_db_path(base)
    if backup:
        try:
            report.backup = guard.create_backup([db], base=base, label="delete-sync")
        except OSError as exc:
            report.error = f"备份会话库失败，已中止（{exc.strerror or exc}）"
            return report
        if report.backup.empty:
            report.error = "备份会话库失败（没有文件被备份），已中止"
            return report

    now = int(time.time() * 1000)
    try:
        with guard.DbEditSession(db) as conn:
            for item in plan.targets:
                cur = conn.execute(
                    'UPDATE "sessions" SET deleted_at = ? '
                    "WHERE id = ? AND user_id = ? AND deleted_at IS NULL",
                    (now, item.cid, item.user_id),
                )
                if cur.rowcount and cur.rowcount > 0:
                    report.marked += 1
    except Exception as exc:  # noqa: BLE001 - 交给界面展示
        report.error = f"{type(exc).__name__}: {exc}"
        return report

    report.verified = guard.verify_db_readable(db, "sessions")
    if not report.verified:
        report.error = "写后校验失败：库不可读或 sessions 表丢失"
        return report
    return report


def selftest_line(base: str | os.PathLike[str] | None = None) -> str:
    plan = plan_sync(base)
    if plan.warnings:
        return f"deletionsync: {plan.warnings[0]}"
    return (
        f"deletionsync: 接口就绪, 待同步 {plan.count} 条, "
        f"涉及 {plan.families} 个会话族, 云端跳过 {plan.cloud_count} 条"
    )
