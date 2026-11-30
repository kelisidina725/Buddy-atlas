"""会话的空间引用（`sessions.space_id`）本机化。

## 为什么需要

`spaces` 表存的是「本机有哪些工作空间」，`sessions.space_id` 指过去。跨机导入只搬
`sessions` 表，源机的空间 id 会被原样带进来 —— 本机没有那行空间，客户端就挂不上分组。
实测（2026-11-14）：本机 20 条未删除会话里 12 条的 `space_id` 指向不存在的空间，
客户端只渲染了其中 4 条，其余既不在侧边栏、也不进快照。

反过来也有正面证据：三个 `space_id` 全为 NULL 的账号，侧边栏照常全量显示 ——
客户端能按 cwd 兜底归组。所以这里把外来引用换算成本机可用值：

    原 id 在本机 spaces 里存在        → 保留
    按 cwd 匹配到本机同名目录的空间    → 换成那个 id（remap）
    都匹配不到                        → 置 NULL（让客户端按 cwd 兜底）

## 边界

- `spaces` 表不存在（老客户端）→ `load()` 返回 None，调用方一律原样保留，不改数据。
- `spaces.deleted_at` 不参与过滤：本机两行的值都是 -1 而客户端照常显示它们，
  按它过滤会把唯一两个真实空间判成不存在。

## 补建空间（`create_and_attach`）

换账号 / 跨账号复制之后，「当前账号名下没有对应目录的空间」是常态：`localize()`
把引用置空后客户端只能按 cwd 兜底，渲染成「工作区」分组 —— 那种分组**没有**
「新建任务」按钮（实测判定见 `FlatSpaceHeader`：`!!spaceMeta && !isClawPath`，
分组挂不上 `spaces` 行就没有 spaceMeta）。

这里允许在满足三个前提下替客户端补一行空间：
  1. 会话的 cwd 是本机真实存在的目录，且不是客户端自己建的时间戳工作区；
  2. 当前账号名下确实没有指向该目录的空间（有就交给 `localize()` remap）；
  3. 调用方显式确认（界面里是勾选后的确认框，不是自动跑）。

字段取值不是猜的，按客户端自己写的行对齐：`device_id` 取本机 `~/.workbuddy/device-id`
（与 `spaces` 里本机行逐字节相同）；`create_folder_path` 按客户端惯例在
`~/WorkBuddy/spaces/<时间戳>` 新建一个专属空目录 —— 不能拿项目目录顶上，
客户端删空间时会连那个目录一起处理；真实目录另记 `space_folders`，
`primary_folder_path` 就是它。`sort_order` 取该账号最大值 +1。
"""
from __future__ import annotations

import os
import re
import sqlite3
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from . import dbcopy, guard, paths, rehome

# localize() 的三种结局
KEPT = "kept"          # 原引用在本机有效（或本来就为空）
REMAP = "remapped"     # 按 cwd 换成了本机空间 id
CLEAR = "cleared"      # 本机找不到对应空间，置 NULL


def path_key(raw: object) -> str:
    """路径的比较键：`rehome.normalize` 之后整体小写。

    Windows 路径不区分大小写，`C:/x` 与 `c:/x` 必须算同一个空间，
    否则同一个目录会裂成两个同名分组（历史上踩过）。
    """
    return rehome.normalize(str(raw or "")).lower()


@dataclass(frozen=True)
class Space:
    id: str
    name: str = ""
    path: str = ""
    uid: str = ""


@dataclass
class SpaceIndex:
    """本机空间清单 + 按目录路径反查。"""

    spaces: list[Space] = field(default_factory=list)
    by_path: dict[str, str] = field(default_factory=dict)
    # (账号, 目录键) -> 空间 id：复制会话到另一个账号时，优先用它自己名下的空间
    by_uid_path: dict[tuple[str, str], str] = field(default_factory=dict)
    owner: dict[str, str] = field(default_factory=dict)
    # 空间 id -> 它指向的全部目录（space_folders 的真实目录 + create/primary）。
    # `Space.path` 只记一个，而真实项目目录常常只出现在 space_folders 里
    # （create_folder_path 是临时工作区），按源空间换分组时必须看全。
    paths_by_id: dict[str, list[str]] = field(default_factory=dict)

    @property
    def ids(self) -> set[str]:
        return {s.id for s in self.spaces}

    def __bool__(self) -> bool:
        return bool(self.spaces)


def load(conn: sqlite3.Connection) -> SpaceIndex | None:
    """读本机空间。表不存在返回 None（老客户端，调用方按「无空间概念」处理）。"""
    if not dbcopy.table_exists(conn, "spaces"):
        return None
    try:
        rows = list(conn.execute('SELECT * FROM "spaces"'))
    except sqlite3.Error:
        return None
    if not rows:
        return SpaceIndex()

    # space_folders 才是「空间归哪个真实目录」的权威表。create_folder_path
    # 有时是临时工作区目录（实测 A 的 Buddy-atlas 等），只按它建键会让按 cwd
    # 反查失败，退到全局命中别的账号的同名空间。
    folder_paths: dict[str, list[str]] = {}
    if dbcopy.table_exists(conn, "space_folders"):
        try:
            for fr in conn.execute('SELECT space_id, path FROM "space_folders"'):
                fd = dict(fr)
                folder_paths.setdefault(str(fd.get("space_id") or ""), []).append(
                    str(fd.get("path") or "")
                )
        except sqlite3.Error:
            pass

    out = SpaceIndex()
    for r in rows:
        d = dict(r)
        sid = str(d.get("id") or "")
        if not sid:
            continue
        # create_folder_path 是客户端建空间时用的目录；primary 是历史列，取之一
        raw_path = d.get("create_folder_path") or d.get("primary_folder_path") or ""
        path = rehome.normalize(str(raw_path))
        uid = str(d.get("user_id") or "")
        raw_paths = [path] if path else []
        raw_paths.extend(
            rehome.normalize(fp) for fp in folder_paths.get(sid, []) if str(fp or "").strip()
        )
        # 目录归属对「已删空间」也保留：复制时源会话可能还挂在一条已删空间上，
        # 靠它的目录仍能推断该归到目标账号的哪个分组。
        out.paths_by_id[sid] = raw_paths
        # 已删空间只作「目录线索」，绝不当挂载目标：spaces 的存活值是 -1（客户端
        # 删除时写毫秒数）。留在 by_uid_path 里，重新挂分组就可能挂到死空间上，
        # 侧栏里看不见 —— 会话「复制过去却消失」的老毛病就是这么来的。
        dl = d.get("deleted_at")
        try:
            if dl is not None and int(dl) > 0:
                continue
        except (TypeError, ValueError):
            pass
        out.spaces.append(Space(id=sid, name=str(d.get("name") or ""), path=path, uid=uid))
        out.owner[sid] = uid
        # 一个空间可以有多个目录键：space_folders 的真实目录 + create + primary，
        # 缺一不可 —— 老客户端没有 space_folders 表时仍退回 create/primary。
        keys = {path_key(path)}
        keys.update(path_key(fp) for fp in folder_paths.get(sid, []))
        for key in keys:
            if key:
                out.by_path.setdefault(key, sid)
                if uid:
                    out.by_uid_path.setdefault((uid, key), sid)
    return out


def localize(
    space_id: object,
    cwd: object,
    index: SpaceIndex | None,
    uid: str = "",
    source_space: object = "",
) -> tuple[str | None, str]:
    """把一条会话的空间引用换算成本机可用的值。返回 (新值, 结局)。

    `uid` 是这条会话归属的账号：复制会话到另一个账号时，源账号名下的空间
    对目标账号同样算「不存在」，要按目录改挂到目标账号自己名下的空间上。

    `source_space` 是**源会话所属的空间**（仅复制场景传）。会话的 cwd 可能落在
    自动工作区（`~/WorkBuddy/<时间戳>`，新建任务没选文件夹时的默认落点），
    而分组却挂在项目空间下；只按 cwd 找目标空间必然落空，副本就会失去分组，
    客户端随后按目录名补一个时间戳空间 —— 侧栏里多出一个「2026-xx-xx-xx-xx-xx」
    分组就是这么来的。先按源空间的目录换算，找不到再退回 cwd。
    """
    raw = str(space_id or "").strip()
    if index is None:
        # 老客户端没有空间概念：一个字节都不动
        return (raw or None), KEPT
    if raw and raw in index.ids and (not uid or index.owner.get(raw, "") in ("", uid)):
        return raw, KEPT
    # 源空间目录优先：仅当它指向真实项目目录时才用（自动工作区没有分组意义）。
    # 一个空间可能同时指多个目录（space_folders + create/primary），逐个试。
    src = str(source_space or "").strip()
    if src and uid:
        for path in index.paths_by_id.get(src, []):
            if not path or is_auto_workspace(path):
                continue
            hit = index.by_uid_path.get((uid, path_key(path)))
            if hit:
                return hit, REMAP
    key = path_key(cwd)
    if key:
        if uid:
            hit = index.by_uid_path.get((uid, key))
            if hit:
                return hit, REMAP
        hit = index.by_path.get(key)
        # 全局兜底不能跨账号：若无 uid 归属保证，宁可置 NULL 让客户端按 cwd
        # 兜底，也不能挂到别的账号的空间上（那会让会话在目标账号里消失）。
        if hit and (not uid or index.owner.get(hit, "") in ("", uid)):
            return hit, REMAP
    if not raw:
        return None, KEPT
    return None, CLEAR


def localize_row(
    row: dict, index: SpaceIndex | None, uid: str = "", source_space: object = ""
) -> str:
    """就地改写一行（只在确实需要改时动它），返回结局。"""
    if index is None or "space_id" not in row:
        return KEPT
    new, why = localize(
        row.get("space_id"), row.get("cwd"), index, uid=uid, source_space=source_space
    )
    if why in (REMAP, CLEAR):
        row["space_id"] = new
    return why


@dataclass
class Dangling:
    """一条「指向不存在空间」的会话，以及修好之后会变成什么。"""

    cid: str
    title: str = ""
    cwd: str = ""
    old_space: str = ""
    new_space: str | None = None
    why: str = CLEAR
    uid: str = ""

    @property
    def action_label(self) -> str:
        return "改用本机空间" if self.why == REMAP else "置空（按目录归组）"


def plan(db_path: str | os.PathLike[str]) -> tuple[list[Dangling], SpaceIndex | None]:
    """只读扫描：列出所有需要修的会话。不写任何东西。"""
    db_path = Path(db_path)
    if not db_path.is_file():
        return [], None
    with dbcopy.readonly_db_copy(db_path) as conn:
        index = load(conn)
        if index is None:
            return [], None
        cols = {r[1] for r in conn.execute('PRAGMA table_info("sessions")')}
        if "space_id" not in cols:
            return [], index
        select = ", ".join(
            c for c in ("id", "title", "cwd", "space_id", "user_id") if c in cols
        )
        out: list[Dangling] = []
        for r in conn.execute(f'SELECT {select} FROM "sessions"'):
            d = dict(r)
            sid = str(d.get("space_id") or "")
            if not sid:
                continue
            uid = str(d.get("user_id") or "")
            new, why = localize(sid, d.get("cwd"), index, uid=uid)
            if why == KEPT:
                continue
            out.append(
                Dangling(
                    cid=str(d.get("id") or ""),
                    title=str(d.get("title") or ""),
                    cwd=str(d.get("cwd") or ""),
                    old_space=sid,
                    new_space=new,
                    why=why,
                    uid=uid,
                )
            )
    out.sort(key=lambda x: (x.why != REMAP, x.title))
    return out, index


def repair(
    db_path: str | os.PathLike[str],
    items: list[Dangling],
    base: str | os.PathLike[str] | None = None,
) -> tuple[int, guard.Backup | None]:
    """写库：把列表里的空间引用改成本机可用的值。返回 (改动条数, 备份)。"""
    if not items:
        return 0, None
    db_path = Path(db_path)
    guard.assert_safe_to_write()
    backup = guard.create_backup([db_path], base=base, label="space-fix")

    changed = 0
    with guard.DbEditSession(db_path) as conn:
        cols = {r[1] for r in conn.execute('PRAGMA table_info("sessions")')}
        if "space_id" not in cols:
            raise RuntimeError("sessions 表没有 space_id 列，客户端结构可能已变更")
        for it in items:
            cur = conn.execute(
                'SELECT space_id FROM "sessions" WHERE id = ?', (it.cid,)
            ).fetchone()
            if cur is None:
                continue
            # 扫描到写入之间可能被客户端改过：只改仍是那个旧值的行
            if str(cur[0] or "") != it.old_space:
                continue
            conn.execute(
                'UPDATE "sessions" SET space_id = ? WHERE id = ?',
                (it.new_space, it.cid),
            )
            changed += 1
    if not guard.verify_db_readable(db_path, "sessions"):
        raise RuntimeError("写后校验失败：会话库未通过可读性检查，请从备份恢复")
    return changed, backup


CREATED = "created"    # 补建空间后挂过去

# 客户端自己建的临时工作区目录名：2026-11-02-14-14-08 / 2026_11_28_00-21-11
_AUTO_DIR_RE = re.compile(
    r"^\d{4}[-_]\d{2}[-_]\d{2}(?:[-_]\d{2}[-_]\d{2}[-_]\d{2})?$"
)


@dataclass(frozen=True)
class Creation:
    """一条待补建的本机空间：把某个目录在当前账号下登记成空间。

    `members` 是「要挂过去的会话 + 建空间那一刻它原来的 space_id」（空串表示 NULL）。
    旧值一并记住，是为了和 `repair()` 一样有一道乐观锁：扫描到写入之间客户端
    或别的流程动过这条会话，就跳过，不拿旧判断覆盖新状态。
    """

    uid: str
    folder: str
    name: str
    members: tuple[tuple[str, str], ...] = ()

    @property
    def cids(self) -> tuple[str, ...]:
        return tuple(cid for cid, _ in self.members)

    @property
    def count(self) -> int:
        return len(self.members)


def is_auto_workspace(folder: object) -> bool:
    """`~/WorkBuddy/<时间戳>`、`~/WorkBuddy/spaces/<时间戳>` 这类客户端自建目录。

    这些目录归「对话」，客户端不把它们当工作区；给它们补空间等于替用户
    造一个他没建的工程，所以一律排除。
    """
    n = rehome.normalize(str(folder or ""))
    if not n:
        return False
    parts = [p for p in n.split("/") if p]
    if len(parts) < 2 or not _AUTO_DIR_RE.match(parts[-1]):
        return False
    root = [p.lower() for p in rehome.normalize(str(Path.home() / "WorkBuddy")).split("/") if p]
    return [p.lower() for p in parts[: len(root)]] == root


def plan_creations(
    db_path: str | os.PathLike[str],
    index: SpaceIndex | None,
    exists=None,
    uids: set[str] | None = None,
) -> list[Creation]:
    """只读扫描：哪些 (账号, 目录) 值得补一个本机空间。不写任何东西。

    判定口径与 `localize()` 一致：`localize()` 能 remap 的就不会出现在这里；
    剩下的才按目录归并。`exists` 可注入，单测用来绕开真实磁盘。
    `uids` 限定账号范围 —— 导入/复制只该补自己动过的那一个账号，
    不能顺手给别的账号凭空添空间。
    """
    if index is None:
        return []
    db_path = Path(db_path)
    if not db_path.is_file():
        return []
    isdir = exists or (lambda p: os.path.isdir(p))

    with dbcopy.readonly_db_copy(db_path) as conn:
        cols = {r[1] for r in conn.execute('PRAGMA table_info("sessions")')}
        if not {"id", "cwd", "space_id"} <= cols:
            return []
        deleted_col = "deleted_at" if "deleted_at" in cols else ""
        select = ", ".join(
            c for c in ("id", "cwd", "space_id", "user_id", deleted_col) if c
        )
        groups: dict[tuple[str, str], list[tuple[str, str]]] = {}
        folders: dict[tuple[str, str], str] = {}
        for r in conn.execute(f'SELECT {select} FROM "sessions"'):
            d = dict(r)
            if deleted_col and (d.get(deleted_col) or -1) >= 0:
                continue  # 已删除的会话不占空间
            uid = str(d.get("user_id") or "")
            if not uid or (uids is not None and uid not in uids):
                continue
            cwd = rehome.normalize(str(d.get("cwd") or ""))
            if not cwd or is_auto_workspace(cwd) or not isdir(cwd):
                continue
            key = path_key(cwd)
            sid = str(d.get("space_id") or "")
            if sid and sid in index.ids and index.owner.get(sid, "") in ("", uid):
                continue  # 已经挂在本账号的空间上
            if index.by_uid_path.get((uid, key)):
                continue  # 本账号有同名目录的空间：交给 localize() remap
            hit = index.by_path.get(key)
            if hit and index.owner.get(hit, "") in ("", uid):
                continue
            groups.setdefault((uid, key), []).append((str(d.get("id") or ""), sid))
            folders[(uid, key)] = cwd

    out = [
        Creation(
            uid=uid,
            folder=folders[(uid, key)],
            name=Path(folders[(uid, key)]).name,
            members=tuple(sorted(members)),
        )
        for (uid, key), members in groups.items()
    ]
    out.sort(key=lambda c: (c.uid, c.folder.lower()))
    return out


def _device_id(base: str | os.PathLike[str] | None = None) -> str:
    p = paths.session_data_dir(base) / "device-id"
    try:
        v = p.read_text(encoding="utf-8").strip()
    except OSError:
        v = ""
    if not v:
        raise RuntimeError("读不到本机 device-id，无法登记空间（先启动一次客户端）")
    return v


def _new_space_dir(base: str | os.PathLike[str] | None = None) -> str:
    """按客户端惯例新建空间专属目录，返回 Windows 形式路径。"""
    home = Path(base) if base is not None else Path.home()
    root = home / "WorkBuddy" / "spaces"
    root.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y_%m_%d_%H-%M-%S")
    cand = root / stamp
    i = 2
    while cand.exists():
        cand = root / f"{stamp}-{i}"
        i += 1
    cand.mkdir()
    return str(cand)


def create_and_attach(
    db_path: str | os.PathLike[str],
    creations: list[Creation],
    base: str | os.PathLike[str] | None = None,
    backup: bool = True,
) -> tuple[int, int, guard.Backup | None]:
    """写库：补建空间行并把会话挂过去。返回 (空间数, 会话数, 备份)。

    `backup=False` 供导入 / 复制这类「刚给同一个库备份过」的流程使用，
    避免同一份库连备两遍；此时由调用方保证已有本批备份。
    """
    if not creations:
        return 0, 0, None
    db_path = Path(db_path)
    guard.assert_safe_to_write()
    device = _device_id(base)
    bak = guard.create_backup([db_path], base=base, label="space-new") if backup else None

    created = attached = 0
    # ★ 原地事务写，**不走 DbEditSession 的整库替换**。
    #   整库替换会换掉文件身份并删掉 -wal/-shm，2026-11-29 实测触发过一次
    #   客户端启动期 `Fatal error: unable to open database file`（daemon 重试
    #   3 次后放弃，启动链中止）。原地写在事务里改，伴生文件始终是客户端自己
    #   留下的那套，不需要它做任何 WAL 恢复；失败则回滚，原库不动。
    conn = sqlite3.connect(
        str(db_path), timeout=guard.BUSY_TIMEOUT, isolation_level=None
    )
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("BEGIN IMMEDIATE")
        if not dbcopy.table_exists(conn, "spaces"):
            raise RuntimeError("本机没有 spaces 表，无法补建空间")
        cols = {r[1] for r in conn.execute('PRAGMA table_info("spaces")')}
        has_folders = dbcopy.table_exists(conn, "space_folders")
        has_sessions = dbcopy.table_exists(conn, "sessions")
        if not has_sessions:
            raise RuntimeError("本机没有 sessions 表，无法挂接会话")
        now = int(time.time() * 1000)

        for c in creations:
            sid = str(uuid.uuid4())
            order = conn.execute(
                'SELECT MAX(sort_order) FROM "spaces" WHERE user_id = ?', (c.uid,)
            ).fetchone()
            next_order = int(order[0] or 0) + 1 if order else 1
            folder_win = str(Path(c.folder))
            values = {
                "id": sid,
                "user_id": c.uid,
                "device_id": device,
                "name": c.name,
                "primary_folder_path": folder_win,
                "create_folder_path": _new_space_dir(base),
                "pinned": 0,
                "sort_order": next_order,
                "status": "active",
                "transport": "local",
                "conversation_origin": None,
                "deleted_at": -1,
                "created_at": now,
                "updated_at": now,
                "source_kind": "user",
            }
            # 老库可能少几列（source_kind 是后加的）：按实际列裁一遍，别整行硬插
            present = {k: v for k, v in values.items() if k in cols}
            keys = list(present)
            conn.execute(
                'INSERT INTO "spaces" (%s) VALUES (%s)'
                % (",".join(f'"{k}"' for k in keys), ",".join("?" * len(keys))),
                tuple(present[k] for k in keys),
            )
            if has_folders:
                conn.execute(
                    'INSERT OR REPLACE INTO "space_folders" (space_id, path, sort_order)'
                    " VALUES (?, ?, 0)",
                    (sid, folder_win),
                )
            for cid, old in c.members:
                cur = conn.execute(
                    'SELECT space_id FROM "sessions" WHERE id = ?', (cid,)
                ).fetchone()
                if cur is None or str(cur[0] or "") != old:
                    continue  # 扫描后被改过：不覆盖
                conn.execute(
                    'UPDATE "sessions" SET space_id = ? WHERE id = ?', (sid, cid)
                )
                attached += 1
            created += 1

        conn.execute("COMMIT")
        # 交付一个干净的 WAL 状态：客户端启动时不必先做 checkpoint
        try:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        except sqlite3.Error:
            pass
    except BaseException:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    finally:
        conn.close()

    if not guard.verify_db_readable(db_path, "sessions"):
        raise RuntimeError("写后校验失败：会话库未通过可读性检查，请从备份恢复")
    return created, attached, bak


def create_missing(
    db_path: str | os.PathLike[str],
    uids: set[str] | None = None,
    base: str | os.PathLike[str] | None = None,
    backup: bool = True,
) -> tuple[int, int, guard.Backup | None]:
    """扫候选 + 补建，一行调用。给导入 / 复制会话的收尾用。

    ★ 必须在调用方那次写库**提交之后**调用：候选是按库里现状扫的，
      写在同一个事务里的话，刚插进来的会话还没提交，扫不出来。
    ★ 返回 (0, 0, None) 表示无候选 —— 正常情况，不是错误。
    """
    db_path = Path(db_path)
    if not db_path.is_file():
        return 0, 0, None
    with dbcopy.readonly_db_copy(db_path) as conn:
        index = load(conn)
    if index is None:
        return 0, 0, None
    creations = plan_creations(db_path, index, uids=uids)
    if not creations:
        return 0, 0, None
    return create_and_attach(db_path, creations, base=base, backup=backup)


def selftest_line(base: str | os.PathLike[str] | None = None) -> str:
    p = paths.workbuddy_db_path(base)
    if not p.is_file():
        return "spacelink: 未找到会话库（跳过）"
    try:
        items, index = plan(p)
    except Exception as exc:  # noqa: BLE001 - 自检只报告，不阻断
        return f"spacelink: 扫描失败（{type(exc).__name__}: {exc}）"
    if index is None:
        return "spacelink: 老客户端无 spaces 表，跳过"
    n_remap = sum(1 for i in items if i.why == REMAP)
    try:
        n_new = len(plan_creations(p, index))
    except Exception:  # noqa: BLE001
        n_new = 0
    return (
        f"spacelink: 本机空间 {len(index.spaces)} 个，"
        f"悬空引用 {len(items)} 条（可归组 {n_remap}），可补建空间 {n_new} 个"
    )
