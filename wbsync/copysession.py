"""会话复制 —— 把 A 账号的会话复制成 B 账号的一份**新**会话。

## 为什么必须换新 id

`sessions.id` 是主键，一条会话只能属于一个账号。想让两个账号「都有这条对话」，
唯一办法是**复制**：新的 uuid + 新的正文文件 + 新的云端映射。原会话一个字节不动。

之前得出过「会话没法复制、只能搬移」的结论，是因为只看了主键约束、没看正文命名规则：
正文是 `projects/{workspace}/{cid}.jsonl`，**按 cid 命名**，所以只要换个 cid 就能并出第二份。
同理正文里所有 `sessionId` 引用（实测一条 2.4 MB 的会话里有 1166 处）必须一起换掉，
否则客户端会把副本当成原会话的影子。

## 一条会话的四个落点（复制时缺一不可）

    1) workbuddy.db      -> sessions            索引行（id/user_id/时间戳）
    2) projects/**/      -> <new_cid>.jsonl     正文（cid 已替换）
    3) edge-sync-mapping -> edge_sync_mapping   云端归属 convmsg:{目标 uid}
    4) wbsync-copies.json -> 账本               防重复复制（本工具自有）

`session_usage`（token 用量）**不复制**：它是源账号的消耗账，复制过去等于给目标账号
虚报用量。副本缺这一行只会让用量显示为 0，不影响会话本身。

## 三条拒绝规则（不是保守，是实测）

- **云端会话**（`transport == 'cloud'`）本地没有正文，复制出来是个空壳；
- **Claw 工作区**（`cwd` 末段是 `claw`）绑定的是当前账号的 IM 渠道，复制过去目标账号也用不了；
- **缺正文**的本地会话同样没有可复制的内容。

## 顺序：先正文，再写库

正文先落地，库写失败时最坏是多出几个没人引用的 jsonl（可清理、不损坏任何数据）；
反过来则会造出「库里有行、正文不存在」的坏会话，客户端打开就是报错。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

from . import dbcopy, guard, paths, spacelink
from .fingerprint import digest_of_file, lf_size

LEDGER_NAME = "wbsync-copies.json"
LEDGER_VERSION = 1

# 正文复制的并行度：纯文件 I/O，SSD 上 4 条队列基本吃满；
# 再多只会让同一目录里同时出现更多新文件，收益抵不过目录锁竞争。
_MAX_WORKERS = 4

# 复制时强制改写的列。其余列一律照抄，避免客户端新增字段被我们丢掉。
_OVERRIDE_NOTE = {
    "id": "新 uuid",
    "user_id": "目标账号",
    "created_at": "复制时刻",
    "updated_at": "复制时刻",
    "deleted_at": "清空（副本是活的）",
    "status": "working/active 归一为 completed",
    "unread": "0（副本不该是未读）",
}

_CLAW_DIR = "claw"

# 目标账号判重的读盘门槛：小于这个字节数（LF 口径）的会话不读正文比摘要 ——
# 空会话 / 只有 meta 一两行的会话尺寸必然撞车，比摘要得不偿失。
# 与 align.MIN_DEDUP_BYTES 同值，两处口径保持一致。
_DEDUP_MIN_BYTES = 256


# ---------------------------------------------------------------- 数据结构


@dataclass
class CopyItem:
    """一条待复制会话的实测状态。"""

    cid: str
    title: str = ""
    user_id: str = ""
    cwd: str = ""
    transport: str = ""
    deleted: bool = False
    body: Path | None = None
    body_bytes: int = 0
    updated_at: int = 0
    # 不可复制的原因（空串 = 可复制）
    block_reason: str = ""
    # 已经复制过：目标账号里那条副本的 cid（空串 = 没复制过）
    duplicate_of: str = ""
    # 目标账号里已有**内容等价、只是 cid 不同**的会话（空串 = 没有）。
    # 与 duplicate_of 的区别：这条账本里没记，是靠正文摘要认出来的。
    same_content_of: str = ""
    # 目标账号里已有同一段对话的**旧版本**（它的全文是本次源的前缀，只是更短）。
    # 非空 = 本次把缺的行追加上去，不新建会话。与 same_content_of 的区别：
    # 那个是内容**完全相同**（再复制一份纯属重复），这个是内容**更少**（该补齐）。
    append_to: str = ""
    append_lines: int = 0  # 要补的行数，仅用于文案
    append_common: int = 0  # 目标当前行数，追加前的前置校验值

    @property
    def copyable(self) -> bool:
        return not self.block_reason and not self.duplicate_of

    @property
    def selectable(self) -> bool:
        """能不能让用户勾着复制。

        云端 / Claw / 缺正文的**不能**（复制过去是空壳或不可用）；
        重复的**能** —— 那是「不建议」，不是「做不到」，用户可能执意要再复制一份。
        """
        return not self.block_reason

    @property
    def duplicate(self) -> bool:
        return bool(self.duplicate_of or self.same_content_of)

    @property
    def recommended(self) -> bool:
        """默认勾选：可复制、且不是重复内容。"""
        return self.selectable and not self.duplicate

    @property
    def kind_text(self) -> str:
        if self.block_reason:
            return self.block_reason
        if self.duplicate_of:
            return "已复制过"
        if self.same_content_of:
            return "已有相同内容"
        if self.append_to:
            return f"可追加 {self.append_lines} 行"
        return "有正文"


@dataclass
class CopyPlan:
    """复制计划。`plan_copy` 只读，不写任何东西。"""

    source_uid: str = ""
    target_uid: str = ""
    items: list[CopyItem] = field(default_factory=list)
    db_path: Path | None = None
    edge_db_path: Path | None = None
    warnings: list[str] = field(default_factory=list)
    # 计划范围是不是「用户逐条指定的」。True 时连重复项也照做 —— 勾了就是要复制；
    # False（= 全部会话）时自动跳过目标账号已有的同内容会话。
    explicit_items: bool = False
    # 因族内已有会话被删除而跳过的条数（`skip_deleted_family=True` 时统计）。
    # 不写进 warnings：它每次切换都会出现，只该在界面上说明，不该触发二次确认。
    deleted_family_skipped: int = 0

    @property
    def copyable(self) -> list[CopyItem]:
        return [i for i in self.items if i.copyable]

    @property
    def blocked(self) -> list[CopyItem]:
        return [i for i in self.items if i.block_reason]

    @property
    def duplicates(self) -> list[CopyItem]:
        return [i for i in self.items if i.duplicate_of]

    @property
    def same_content(self) -> list[CopyItem]:
        """目标账号里已有同内容副本（账本没记，靠正文摘要认出来的）。"""
        return [i for i in self.items if i.same_content_of]

    @property
    def body_bytes(self) -> int:
        return sum(i.body_bytes for i in self.copyable)

    @property
    def same_account(self) -> bool:
        return bool(self.source_uid) and self.source_uid == self.target_uid

    @property
    def empty(self) -> bool:
        return not self.copyable

    def summary(self) -> str:
        parts = [f"可复制 {len(self.copyable)} 条"]
        if self.duplicates:
            parts.append(f"已复制过 {len(self.duplicates)} 条")
        if self.same_content:
            parts.append(f"已有相同内容 {len(self.same_content)} 条")
        if self.deleted_family_skipped:
            parts.append(f"已删除 {self.deleted_family_skipped} 条不再复制")
        if self.blocked:
            parts.append(f"不可复制 {len(self.blocked)} 条")
        if self.body_bytes:
            parts.append(f"正文约 {_human_size(self.body_bytes)}")
        return " · ".join(parts)


@dataclass
class CopyReport:
    """复制结果。"""

    copied: list[tuple[str, str]] = field(default_factory=list)  # (源 cid, 新 cid)
    skipped: list[tuple[str, str]] = field(default_factory=list)
    failed: list[tuple[str, str]] = field(default_factory=list)
    backup: guard.Backup | None = None
    body_bytes: int = 0
    edge_registered: int = 0
    orphan_bodies: list[Path] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    # 复制收尾自动补建的空间（目标账号名下没有、但目录在本机存在的那些）。
    # 只留计数：用户要看的是副本落在哪个分组，不是表里多了几行。
    spaces_created: int = 0
    spaces_attached: int = 0
    # 追加进目标账号已有会话的条数 / 行数（不是新建会话，不能算进 copied）
    appended: int = 0
    appended_lines: int = 0

    @property
    def ok(self) -> bool:
        return bool(self.copied or self.appended) and not self.failed

    def summary(self) -> str:
        parts = [f"已复制 {len(self.copied)} 条会话"]
        if self.appended:
            parts.append(f"追加 {self.appended} 条会话的增量（{self.appended_lines} 行）")
        if self.body_bytes:
            parts.append(f"正文 {_human_size(self.body_bytes)}")
        if self.edge_registered and self.edge_registered < len(self.copied):
            parts.append(f"云端映射 {self.edge_registered}/{len(self.copied)}")
        if self.skipped:
            parts.append(f"跳过 {len(self.skipped)} 条")
        if self.failed:
            parts.append(f"失败 {len(self.failed)} 条")
        return "，".join(parts)


def _human_size(n: int) -> str:
    value = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} GB"


# ---------------------------------------------------------------- 账本


def ledger_path(base: str | os.PathLike[str] | None = None) -> Path:
    return paths.session_data_dir(base) / LEDGER_NAME


def load_ledger(base: str | os.PathLike[str] | None = None) -> dict[str, dict]:
    p = ledger_path(base)
    if not p.is_file():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, ValueError):
        return {}
    raw = data.get("copies") if isinstance(data, dict) else None
    return {str(k): v for k, v in raw.items() if isinstance(v, dict)} if isinstance(raw, dict) else {}


def save_ledger(copies: dict[str, dict], base: str | os.PathLike[str] | None = None) -> None:
    p = ledger_path(base)
    p.parent.mkdir(parents=True, exist_ok=True)
    payload = {"version": LEDGER_VERSION, "copies": copies}
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, p)


def ledger_key(source_cid: str, target_uid: str) -> str:
    return f"{source_cid}|{target_uid}"


def lineage(ledger: dict[str, dict]) -> dict[str, str]:
    """副本 cid -> 它的来源 cid。用于追一条会话的「血统」。

    ★ 为什么需要它：并集对齐里，A 的会话被复制到 B 之后，B 名下的那份是个
      **新 cid**。下一轮对齐时，它看起来就是「B 的独有会话」，会被再复制回 A ——
      而 A 本来就有它。跑两轮，每个账号里的副本数量就翻一倍，跑三轮翻三倍。
      按血统把「同一个内容的副本族」认出来，就能判出「目标其实已经有了」。
    """
    out: dict[str, str] = {}
    for key, entry in ledger.items():
        if not isinstance(entry, dict):
            continue
        new_cid = str(entry.get("new_cid") or "")
        # 新账本记着 origin_cid（复制时算好的家族根），一步就能跳到根；
        # 老账本没有这一列，退回按 key 里的直接来源，链路仍然连得上。
        source_cid = str(entry.get("origin_cid") or "") or key.rsplit("|", 1)[0]
        if new_cid and source_cid:
            out[new_cid] = source_cid
    return out


def canonical_cid(cid: str, produced: dict[str, str], _depth: int = 0) -> str:
    """沿账本回溯到最初的那条 cid。带深度上限，坏账本不会把进程拖死。"""
    seen: set[str] = set()
    cur = cid
    while cur in produced and cur not in seen and _depth < 32:
        seen.add(cur)
        cur = produced[cur]
        _depth += 1
    return cur


def session_cids(uid: str, base: str | os.PathLike[str] | None = None) -> set[str]:
    """某账号在库里拥有的全部会话 id（含已删除 —— 删除标记不等于没有过）。

    ⚠️ 判重别用它：已删除的那条用户**前台看不到**，拿它当「目标已有」
    会漏复制（本机实测 4 个账号里有 2 个存在 25 / 37 条这种记录）。
    判重请用 `alive_session_cids`。
    """
    db = paths.workbuddy_db_path(base)
    if not db.is_file() or not uid:
        return set()
    try:
        with dbcopy.readonly_db_copy(db) as conn:
            return {str(r[0]) for r in conn.execute(
                "SELECT id FROM sessions WHERE user_id = ?", (uid,)
            )}
    except sqlite3.Error:
        return set()


def alive_session_cids(uid: str, base: str | os.PathLike[str] | None = None) -> set[str]:
    """某账号**前台看得见**的会话 id（`deleted_at IS NULL`）。

    ★ 「看得见」是本工具所有判定的统一口径：计划页写「该账号已有」、
      同族/内容判重把某条当成「已有」，都必须以用户真正能看到的为准。
      已删除的那条用户切过去也看不到，算作「已有」等于对齐没做到。
    """
    db = paths.workbuddy_db_path(base)
    if not db.is_file() or not uid:
        return set()
    try:
        with dbcopy.readonly_db_copy(db) as conn:
            return {str(r[0]) for r in conn.execute(
                "SELECT id FROM sessions WHERE user_id = ? AND deleted_at IS NULL",
                (uid,),
            )}
    except sqlite3.Error:
        return set()


# ---------------------------------------------------------------- 增量追加


def logical_line_count(text: str) -> int:
    """与 fingerprint / append 同一套行切分：末尾换行不额外算一行。"""
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    return len(lines)


def append_delta(
    src: Path,
    dst: Path,
    src_cid: str,
    dst_cid: str,
    common: int,
) -> int:
    """把 `src` 第 `common` 行之后的增量追加到 `dst`，返回追加的字节数。

    ## 为什么这是唯一会改写已有正文的操作

    复制只新增文件，出错最坏是多几个没人引用的 jsonl。追加是就地改写一条
    **用户正在用的会话**，所以这里：先写临时文件再 `os.replace` 原子替换，
    绝不「以 a 模式追加」——中途失败会留下半行 JSON，客户端打开就报错。

    ## 前置条件（调用方必须保证）

    `common` 必须等于 `dst` 的行数，即「dst 的全文是 src 的前缀」。
    调用方在计划阶段用全量逐行 hash 验过；这里再核一次，不符就不动。

    `src_cid` → `dst_cid`：追加进来的行里嵌的是源的 sessionId，必须换成目标的，
    否则客户端会把这段当成另一条会话的影子。
    """
    try:
        src_text = src.read_text(encoding="utf-8", errors="strict")
        dst_text = dst.read_text(encoding="utf-8", errors="strict")
    except (OSError, UnicodeDecodeError):
        return -1

    src_lines = src_text.split("\n")
    if src_lines and src_lines[-1] == "":
        src_lines.pop()
    dst_lines = dst_text.split("\n")
    if dst_lines and dst_lines[-1] == "":
        dst_lines.pop()

    # 前提校验：dst 必须正好是 src 的前缀。不符说明计划过期或内容已变。
    if len(dst_lines) != common or common > len(src_lines):
        return -2
    delta = src_lines[common:]
    if not delta:
        return 0

    body = "\n".join(_rewrite_cid(line, src_cid, dst_cid) for line in delta) + "\n"
    out = dst_text if dst_text.endswith("\n") or not dst_text else dst_text + "\n"
    tmp = dst.with_name(dst.name + ".wbsync-append")
    try:
        # newline="" 同上：追加会把整份正文重写一遍，默认文本模式会把原本 LF 的
        # 文件整体改成 CRLF —— 一次追加就让这条会话再也判不进「内容重复」。
        tmp.write_text(out + body, encoding="utf-8", newline="")
        os.replace(tmp, dst)
    except OSError:
        try:
            tmp.unlink()
        except OSError:
            pass
        return -1
    return len(body.encode("utf-8"))


# ---------------------------------------------------------------- 只读盘点


def _is_claw(cwd: str) -> bool:
    tail = (cwd or "").replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
    return tail.strip().lower() == _CLAW_DIR


def _title_of(row: dict) -> str:
    for key in ("custom_title", "title"):
        value = row.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _bodies_index(base) -> dict[str, list[Path]]:
    """cid -> 全部同名正文副本（同一 cid 可能在多个工作空间目录下都有）。"""
    root = paths.projects_dir(base)
    out: dict[str, list[Path]] = {}
    if not root.is_dir():
        return out
    for dirpath, _dirnames, filenames in os.walk(root):
        for fn in filenames:
            if fn.endswith(".jsonl"):
                out.setdefault(fn[: -len(".jsonl")], []).append(Path(dirpath) / fn)
    return out


def _read_rows(conn: sqlite3.Connection, uid: str) -> list[dict]:
    cols = {r[1] for r in conn.execute('PRAGMA table_info("sessions")')}
    if not cols:
        return []
    want = [
        c
        for c in (
            "id",
            "user_id",
            "title",
            "custom_title",
            "cwd",
            "transport",
            "deleted_at",
            "updated_at",
            "created_at",
            "last_activity_at",
        )
        if c in cols
    ]
    if "id" not in want:
        return []
    rows = conn.execute(
        f'SELECT {", ".join(want)} FROM "sessions" WHERE user_id = ? '
        "ORDER BY COALESCE(updated_at, 0) DESC",
        (uid,),
    ).fetchall()
    return [dict(r) for r in rows]


def _target_cids(conn: sqlite3.Connection, uid: str) -> dict[str, bool]:
    """目标账号现有会话：cid -> 是否仍存活（未删除）。"""
    try:
        rows = conn.execute(
            'SELECT id, deleted_at FROM "sessions" WHERE user_id = ?', (uid,)
        ).fetchall()
    except sqlite3.Error:
        return {}
    return {str(r[0]): r[1] is None for r in rows}


def _mark_target_duplicates(
    plan: CopyPlan,
    ledger: dict[str, dict],
    bodies: dict[str, list[Path]],
    target_rows: list[dict],
) -> int:
    """把「目标账号里其实已经有这一段对话」的项标成 `same_content_of`。

    ## 为什么要做

    账本按 `(源 cid, 目标账号)` 记账，而每次复制都会换新 cid。A→B→A 往返一次，
    同一段对话就在库里有了两个互不相识的 cid，账本认为「这条没复制过」，于是再来
    一份 —— 用户看到的就是「复制完的会话都有重复的一份」，且每往返一次翻一倍。

    ## 两道判据

    1. **血缘**（零读盘，只用来锁候选）：账本把 `A.cid1 → B.cid2` 记下来了，
       B.cid2 就是 A.cid1 的副本；多跳由 `canonical_cid` 走到家族根，往返链
       （A→B→A）一样认得出来，直接给出该比对的那一条。
    2. **内容**（最终判定，必须比）：副本是 cid 等长替换，LF 字节数必然相同，
       所以先按尺寸撞车预筛，再比归一化全文摘要 —— `digest_of_file(p, cid)`
       会把本会话自己的 cid 换成占位符，两份副本摘要因此相等。

    ★ 血缘只锁候选、不单独定罪：目标里可能是**同一份会话的旧版本**（用户后来在
      另一个账号里继续聊过），内容并不相同。这种情形该由对齐去「追加缺的行」，
      标成「已有相同内容」会把追加吞掉，目标账号就永远停在旧版本。

    ## 边界

    - 只看目标账号**未删除**的会话：已删除的那条用户切过去也看不到，算「已有」
      等于没复制到位（与 `alive_session_cids` 同一口径）。
    - 只做标记、不改计划：`same_content_of` 的项照常列出、可勾选，只是默认不勾
      （`CopyItem.recommended`）—— 用户可能确实想要两份。
    - 不覆盖更确定的判定：已被账本记成 `duplicate_of` 的项直接跳过。
    """
    live = [r for r in target_rows if r.get("deleted_at") is None]
    if not live or not plan.items:
        return 0

    produced = lineage(ledger)
    by_canon: dict[str, str] = {}
    for row in live:
        cid = str(row.get("id") or "")
        if cid:
            by_canon.setdefault(canonical_cid(cid, produced), cid)

    # 尺寸 -> 目标账号里的 cid：账本没记的副本（客户端自身 / 换机搬运造的那种）
    # 只能靠尺寸撞车找出来，只有撞车的项才值得读正文
    by_size: dict[int, list[str]] = {}
    for row in live:
        cid = str(row.get("id") or "")
        body = (bodies.get(cid) or [None])[0]
        if body is None:
            continue
        size = lf_size(body)
        if size is None or size < _DEDUP_MIN_BYTES:
            continue
        by_size.setdefault(size, []).append(cid)

    cache: dict[str, tuple[str, int] | None] = {}

    def digest_of(cid: str) -> tuple[str, int] | None:
        if cid in cache:
            return cache[cid]
        got: tuple[str, int] | None = None
        for p in bodies.get(cid, []):
            # 这里只比 digest：前缀逐行 hash 对本判定无用，却要走纯 Python 的
            # FNV-1a（实测 5.1s 里 4.5s 在它身上）。摘要本身就是 hashlib，
            # 口径与完整指纹逐字节一致，可以安全互比。
            got = digest_of_file(p, cid)
            if got is not None:
                break
        cache[cid] = got
        return got

    marked = 0
    for item in plan.items:
        if item.block_reason or item.duplicate_of or item.deleted:
            continue
        if item.body_bytes < _DEDUP_MIN_BYTES:
            continue
        cands: list[str] = []
        twin = by_canon.get(canonical_cid(item.cid, produced))
        if twin and twin != item.cid:
            cands.append(twin)
        for tc in by_size.get(item.body_bytes, []):
            if tc != item.cid and tc not in cands:
                cands.append(tc)
        if not cands:
            continue
        mine = digest_of(item.cid)
        if mine is None:
            continue
        for tc in cands:
            if digest_of(tc) == mine:
                item.same_content_of = tc
                marked += 1
                break
    return marked


def plan_copy(
    target_uid: str,
    source_uid: str = "",
    cids: list[str] | None = None,
    base: str | os.PathLike[str] | None = None,
    include_deleted: bool = False,
    skip_deleted_family: bool = False,
) -> CopyPlan:
    """算出一份复制计划。**只读**。

    `cids` 为空 = 源账号全部未删除会话。`source_uid` 为空时自动取当前登录账号
    （认证文件优先，其次骨架快照 —— 与 accounts.detect_primary_uid 同判据）。

    `skip_deleted_family=True` 时，族内（按账本血统）已有本地会话被删除的条目
    一律标为不可复制。这是「删除后又被切换带回」的直接堵口：用户在某账号删掉
    一条对话，另一账号里的副本再被当成本次的新增复制回来，等于删除无效。
    """
    plan = CopyPlan(db_path=paths.workbuddy_db_path(base))
    plan.edge_db_path = paths.edge_sync_db_path(base)
    if not target_uid:
        plan.warnings.append("未指定目标账号")
        return plan
    if not source_uid:
        from . import authfile, accounts

        source_uid = authfile.current_uid(base) or accounts.detect_primary_uid(base)
    plan.source_uid = source_uid
    plan.target_uid = target_uid
    if not source_uid:
        plan.warnings.append("未识别到源账号（当前登录账号），无法列出可复制会话")
        return plan
    if plan.same_account:
        plan.warnings.append("源账号与目标账号相同，无需复制")
        return plan
    if not plan.db_path.is_file():
        plan.warnings.append(f"找不到会话数据库：{plan.db_path}")
        return plan

    wanted = {c for c in (cids or []) if c}
    plan.explicit_items = bool(wanted)
    bodies = _bodies_index(base)
    ledger = load_ledger(base)
    produced = lineage(ledger)

    health: dict = {}
    with dbcopy.readonly_db_copy(plan.db_path, health=health) as conn:
        rows = _read_rows(conn, source_uid)
        alive = _target_cids(conn, target_uid)
        # 目标账号的行也要拿来判重：账本只认本工具复制过的副本，客户端自身 /
        # 换机搬运造出来的同内容副本账本里一条都没有。
        target_rows = _read_rows(conn, target_uid)
        # 已删除会话的家族根：用来拦住「删了又被复制回来」。
        # 只认本地会话的删除标记 —— 云端行的 deleted_at 常为 -1（客户端形态），
        # 拿它当删除意图会把仍有正文的本地副本一起判死。
        dead_roots: set[str] = set()
        if skip_deleted_family:
            try:
                dead_rows = conn.execute(
                    'SELECT id, transport FROM "sessions" WHERE deleted_at IS NOT NULL'
                ).fetchall()
            except sqlite3.Error:
                dead_rows = []
            dead_roots = {
                canonical_cid(str(r[0]), produced)
                for r in dead_rows
                if str(r[1] or "").lower() != "cloud"
            }

    # 索引损坏是客户端异常退出的后遗症（表数据完好）：副本上已重建，读得到就继续，
    # 但要让用户知道库本身动过手术 —— 否则下次客户端里出问题会找不到线索
    if health.get("state") == "healed":
        plan.warnings.append(
            "会话库索引已损坏，已在本工具内重建后读取（原库未改动）。"
            "建议完全退出客户端后重新打开，让它自己整理一次。"
        )

    for row in rows:
        cid = str(row.get("id") or "")
        if not cid:
            continue
        if wanted and cid not in wanted:
            continue
        deleted = row.get("deleted_at") is not None
        if deleted and not include_deleted:
            continue

        candidates = bodies.get(cid, [])
        body = candidates[0] if candidates else None
        # ★ 用 LF 口径而不是 st_size：判重走的是内容摘要（换行符不敏感），
        #   预筛若按原始字节数，LF / CRLF 两种写法的同一段对话永远撞不上车。
        size = 0
        if body is not None:
            got = lf_size(body)
            if got is None:
                body = None
            else:
                size = got

        item = CopyItem(
            cid=cid,
            title=_title_of(row),
            user_id=str(row.get("user_id") or ""),
            cwd=str(row.get("cwd") or ""),
            transport=str(row.get("transport") or ""),
            deleted=deleted,
            body=body,
            body_bytes=size,
            updated_at=int(row.get("updated_at") or 0),
        )

        if item.transport.lower() == "cloud":
            item.block_reason = "云端会话，本地没有正文"
        elif body is None:
            item.block_reason = "正文文件缺失"
        elif _is_claw(item.cwd):
            item.block_reason = "Claw 工作区绑定当前账号渠道"

        entry = ledger.get(ledger_key(cid, target_uid))
        if entry:
            new_cid = str(entry.get("new_cid") or "")
            # 副本还在且没被删 → 跳过；已被删 → 允许重新复制
            if new_cid and alive.get(new_cid, False):
                item.duplicate_of = new_cid

        plan.items.append(item)

    _mark_target_duplicates(plan, ledger, bodies, target_rows)

    if dead_roots:
        for item in plan.items:
            if item.block_reason:
                continue
            if canonical_cid(item.cid, produced) in dead_roots:
                item.block_reason = "同一段对话已在本机删除过，不再复制"
                plan.deleted_family_skipped += 1

    if wanted:
        missing = wanted - {i.cid for i in plan.items}
        if missing:
            plan.warnings.append(
                f"有 {len(missing)} 条选中的会话在源账号下不存在（可能属于别的账号或已被物理删除）"
            )
    cloud = sum(1 for i in plan.items if "云端" in i.block_reason)
    if cloud:
        plan.warnings.append(
            f"其中 {cloud} 条是云端会话：正文不在本机，复制过去会是空壳，已列入不可复制。"
            "如需转移，请先在客户端里打开它让正文落地。"
        )
    return plan


# ---------------------------------------------------------------- 执行


def _rewrite_cid(text: str, cid: str, new_cid: str) -> str:
    """把正文里的 cid 换成新 cid。

    ★ 用**边界断言**而不是裸 `str.replace`：实测一个 cid 在正文里出现上千次，
      全部是 `"sessionId":"<cid>"` 这类完整值；一旦某天它作为更长串的一段出现，
      裸替换会静默改坏内容。前后不允许再跟十六进制/连字符，正好卡住这种情形。
    """
    return re.sub(
        r"(?<![0-9A-Za-z_-])" + re.escape(cid) + r"(?![0-9A-Za-z_-])",
        new_cid,
        text,
    )


def rewrite_cid(text: str, cid: str, new_cid: str) -> str:
    """公开入口：把正文里的 cid 换成新 cid（供导入器「保留两份」复用）。

    与 `_rewrite_cid` 同一实现 —— 两边必须用同一套边界断言，否则同一条正文
    在「账号复制」和「分叉保留两份」两条路径上会被改出不同结果。
    """
    return _rewrite_cid(text, cid, new_cid)


def _dest_body_path(src: Path, new_cid: str) -> Path:
    return src.with_name(f"{new_cid}.jsonl")


def _copy_body(src: Path, dst: Path, cid: str, new_cid: str) -> int:
    """复制正文。**必须写 LF**（`newline=""`）。

    ★ 2026-11-03 实测的坑：`Path.write_text` 默认走文本模式，Windows 上把每个
      `\\n` 翻成 `\\r\\n`。同内容的两份副本因此字节数差「行数」个字节，而判重的
      预筛是**按字节数**找候选（见 importer._LocalContent），于是这对副本永远
      撞不上车 —— 换机导入后侧边栏里就多出一条一模一样的会话。
      读侧用的是 universal newlines（`\\r\\n` 已归一成 `\\n`），所以写侧一旦
      转换，两端口径就不一致了。这里显式声明「不转换」，让正文与客户端自己写的
      完全同构。
    """
    text = src.read_text(encoding="utf-8", errors="strict")
    text = _rewrite_cid(text, cid, new_cid)
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_text(text, encoding="utf-8", newline="")
    return len(text.encode("utf-8"))


def _backup_body(root: Path, path: Path) -> None:
    """把即将被追加改写的正文单独存一份进本次备份目录。

    库备份覆盖不到正文文件，而追加是**就地改写**用户已有的会话 ——
    没有这一份，改坏了就只剩客户端里的历史消息可看。与 align 的同名动作同口径。
    """
    dst = root / "bodies" / path.name
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(path, dst)


def _row_values(conn: sqlite3.Connection, cid: str) -> tuple[list[str], list]:
    cur = conn.execute('SELECT * FROM "sessions" WHERE id = ?', (cid,))
    row = cur.fetchone()
    if row is None:
        return [], []
    cols = [d[0] for d in cur.description]
    return cols, list(row)


def _insert_row(
    conn: sqlite3.Connection,
    cols: list[str],
    values: list,
    new_cid: str,
    target_uid: str,
    now: int,
) -> None:
    """插索引行：只改必要列，其余照抄（客户端新增字段不能被我们丢掉）。"""
    dst_cols = {r[1] for r in conn.execute('PRAGMA table_info("sessions")')}
    out_cols: list[str] = []
    out_vals: list = []
    for col, value in zip(cols, values):
        if col not in dst_cols:
            continue
        if col == "id":
            value = new_cid
        elif col == "user_id":
            value = target_uid
        elif col in ("created_at", "updated_at"):
            value = now
        elif col == "deleted_at":
            value = None
        elif col == "status":
            value = "completed" if value in ("working", "active") else value
        elif col == "unread":
            value = 0
        out_cols.append(col)
        out_vals.append(value)
    if not out_cols:
        raise RuntimeError("sessions 表没有可用列")
    # 空间引用本机化：复制过来的会话可能指着源账号/源机才有的空间，
    # 目标账号里挂不上分组就等于复制了个看不见的会话。
    # ★ 同时把**源会话所属空间**传进去：cwd 落在自动工作区（~/WorkBuddy/<时间戳>）
    #   的会话，分组挂在项目空间上，只按 cwd 找目标空间会落空，副本随即失去分组，
    #   客户端再按目录名补一个时间戳空间 —— 侧栏里多出「2026-xx-xx-...」分组。
    if "space_id" in out_cols:
        row = dict(zip(out_cols, out_vals))
        src_space = ""
        if "space_id" in cols:
            i = cols.index("space_id")
            if i < len(values):
                src_space = str(values[i] or "")
        spacelink.localize_row(
            row, spacelink.load(conn), target_uid, source_space=src_space
        )
        out_vals = [row[c] for c in out_cols]
    marks = ", ".join("?" for _ in out_cols)
    conn.execute(
        f'INSERT OR REPLACE INTO "sessions" ({", ".join(out_cols)}) VALUES ({marks})',
        tuple(out_vals),
    )


def _register_edge(conn: sqlite3.Connection, new_cid: str, target_uid: str) -> bool:
    """注册云端归属。表不存在 → False（绝不新建空库）。"""
    if not dbcopy.table_exists(conn, "edge_sync_mapping"):
        return False
    try:
        conn.execute(
            "INSERT OR REPLACE INTO edge_sync_mapping "
            "(session_id, conversation_id, msg_channel, created_at) VALUES (?, ?, ?, ?)",
            (new_cid, new_cid, f"convmsg:{target_uid}", int(time.time())),
        )
    except sqlite3.Error:
        return False
    return True


def copy_items(plan: CopyPlan) -> list[CopyItem]:
    """真正要复制的项：目标账号里已有同内容的会话一律不复制。

    ★ 为什么连「逐条勾选」也要拦（2026-11-30 实测）：切换账号对话框的
      `copy_cids()` 永远把勾选结果当成显式清单传进来，`explicit_items`
      恒为 True。旧逻辑在这条分支上只拦账本命中的 `duplicate_of`、放过
      `same_content_of`，于是每切一次账号就多一份同名同内容的副本
      （实测一轮 14 条，指纹与原件完全一致），用户看到的就是「会话重复」。
      同一段对话在侧边栏出现两次不是用户意图，这个语义只能由这里兜住。
    """
    return [i for i in plan.copyable if not i.same_content_of and not i.append_to]


def execute_copy(
    plan: CopyPlan,
    base: str | os.PathLike[str] | None = None,
    progress=None,
    backup: bool = True,
) -> CopyReport:
    """执行复制。会先断言客户端已退出。

    `backup=False` 供「批量编排」使用（例如本机账号对齐要对多个目标各调用一次，
    每次都备份整库只是把同一份库复制 N 遍）。此时**调用方必须自己先备份**。
    """
    report = CopyReport()
    items = copy_items(plan)
    # 追加项单独走一条路：它们改写目标账号里已有的会话，不新建行、不新建正文
    appends = [i for i in plan.copyable if i.append_to and not i.same_content_of]
    report.warnings.extend(plan.warnings)
    skipped = len(plan.copyable) - len(items) - len(appends)
    if skipped:
        report.warnings.append(
            f"跳过 {skipped} 条：目标账号里已有相同内容的会话（同一段对话不重复复制）。"
        )
    if not items and not appends:
        return report

    # 铁律 1：客户端运行中一律拒写
    guard.assert_safe_to_write()

    db_path = plan.db_path or paths.workbuddy_db_path(base)
    edge_path = plan.edge_db_path or paths.edge_sync_db_path(base)
    now = int(time.time() * 1000)

    # ---- 写前完整性基线：写后校验失败时靠它区分「存量损坏」与「本次写坏」
    # 老版本工具曾在客户端运行时写库，留下过损坏的库；严格校验上线后，这类
    # 存量损坏会被误报成「本次复制失败」并阻断切换。先在写入前留一份基线，
    # 写后才坏才算本次的责任；写前就坏的降级为警告，如实提示但不阻断登录切换。
    # 客户端此刻已关闭（assert_safe_to_write 通过），只读连接口径与写后一致。
    db_ok_before = guard.verify_db_readable(db_path, "sessions")
    edge_exists = edge_path.is_file()
    edge_ok_before = edge_exists and guard.verify_db_readable(edge_path, "edge_sync_mapping")

    # ---- 备份：整批一次（复制只新增文件；追加会改正文，另单独留一份）
    db_files = [p for p in (db_path, edge_path) if p.is_file()]
    if backup:
        try:
            report.backup = guard.create_backup(db_files, base=base, label="copy")
        except OSError as exc:
            report.warnings.append(f"备份失败（继续）：{exc.strerror or exc}")

    # ---- phase 0：把缺的行追加进目标账号已有的旧版本
    #
    # 为什么要有这一步：判重此前只有「账本重复」与「内容完全相同」两级。
    # 目标里是同一段对话的旧版本时（短的那份是长的前缀），内容不相等，
    # 于是被当成新会话再复制一份 —— 侧边栏里同一标题躺着两条，用户无从分辨。
    #
    # 改写用户已有的正文比新增危险，所以：没有备份目录就绝不裸写。
    if appends:
        bodies = _bodies_index(base)
        for item in appends:
            src = (bodies.get(item.cid) or [None])[0]
            tgt = (bodies.get(item.append_to) or [None])[0]
            if src is None or tgt is None:
                report.failed.append((item.cid, "追加失败：找不到源或目标正文"))
                continue
            if report.backup is None:
                report.failed.append((item.cid, "追加失败：本次没有备份目录"))
                continue
            try:
                _backup_body(report.backup.root, tgt)
            except OSError as exc:
                report.failed.append((item.cid, f"追加失败：正文备份失败（{exc.strerror or exc}）"))
                continue
            written = append_delta(src, tgt, item.cid, item.append_to, item.append_common)
            if written < 0:
                # 目标已不是源的前缀（计划过期或内容分叉）——不动它，如实报失败
                report.failed.append((item.cid, "追加失败：目标正文已与源分叉，未改动"))
                continue
            report.appended += 1
            report.appended_lines += item.append_lines
            report.body_bytes += written
            if progress is not None:
                progress(0, len(appends), f"追加 {report.appended}/{len(appends)}")

    # ---- phase A：并行复制正文（纯新增文件，互不相干）
    total = len(items)
    if progress is not None:
        progress(0, total, "复制会话正文…")

    prepared: list[tuple[CopyItem, str, Path | None, int]] = []
    done = 0
    with ThreadPoolExecutor(max_workers=min(_MAX_WORKERS, max(1, total))) as pool:
        futures = {}
        for item in items:
            new_cid = str(uuid.uuid4())
            dst = _dest_body_path(item.body, new_cid) if item.body is not None else None
            prepared.append((item, new_cid, dst, 0))
            if item.body is not None and dst is not None:
                futures[pool.submit(_copy_body, item.body, dst, item.cid, new_cid)] = (
                    item,
                    new_cid,
                    dst,
                )
        sizes: dict[str, int] = {}
        for fut, (item, new_cid, dst) in futures.items():
            try:
                sizes[new_cid] = fut.result()
            except (OSError, UnicodeDecodeError) as exc:
                report.failed.append((item.cid, f"正文复制失败：{exc}"))
                sizes[new_cid] = -1
            done += 1
            if progress is not None:
                progress(done, total, f"复制正文 {done}/{total}")

    # ---- phase B：顺序写库（客户端已关闭，全部 db 写集中在这一段）
    usable: list[tuple[CopyItem, str, Path | None, int]] = []
    for item, new_cid, dst, _ in prepared:
        size = sizes.get(new_cid, 0)
        if size < 0:
            continue  # 正文失败，已在 failed 里
        usable.append((item, new_cid, dst, size))

    ledger = load_ledger(base)
    # 家族根：写进账本后，下一轮（哪怕是 A→B→A 往返）一步就能认出「这条已有」，
    # 不用沿着中间跳数一路回溯。
    produced = lineage(ledger)
    written: list[tuple[str, str]] = []
    try:
        with guard.DbEditSession(db_path) as conn:
            for item, new_cid, dst, size in usable:
                cols, values = _row_values(conn, item.cid)
                if not cols:
                    report.failed.append((item.cid, "源会话行已不存在"))
                    if dst is not None:
                        report.orphan_bodies.append(dst)
                    continue
                _insert_row(conn, cols, values, new_cid, plan.target_uid, now)
                written.append((item.cid, new_cid))
                origin = canonical_cid(item.cid, produced)
                ledger[ledger_key(item.cid, plan.target_uid)] = {
                    "new_cid": new_cid,
                    "source_uid": plan.source_uid,
                    "target_uid": plan.target_uid,
                    "origin_cid": origin,
                    "title": item.title,
                    "at": now,
                }
                produced[new_cid] = origin
                report.copied.append((item.cid, new_cid))
                report.body_bytes += max(0, size)
    except Exception as exc:  # noqa: BLE001 - 交给界面展示
        report.failed.append(("workbuddy.db", f"{type(exc).__name__}: {exc}"))
        # 整库写失败 = 一条都没成功：已 append 的 copied 是事务内的临时记账，
        # 留着会让报告写「已复制 3 条」，而库里一条都没有
        report.copied.clear()
        report.body_bytes = 0
        report.warnings.append(
            "写库失败：库文件未被修改，但新复制的正文文件已留在 projects 目录下（不会被客户端引用）。"
        )
        return report

    # ---- 云端映射：失败不阻断（会话行已写入，客户端重启后仍能看到本地会话）
    if edge_path.is_file():
        try:
            with guard.DbEditSession(edge_path) as conn:
                for _source, new_cid in written:
                    if _register_edge(conn, new_cid, plan.target_uid):
                        report.edge_registered += 1
        except Exception as exc:  # noqa: BLE001
            report.failed.append(("edge-sync-mapping", f"{type(exc).__name__}: {exc}"))
    else:
        report.warnings.append("未找到云端映射库：副本只在本地可见，不会同步到云端。")

    if report.edge_registered and report.edge_registered < len(report.copied):
        report.warnings.append(
            f"{len(report.copied) - report.edge_registered} 条副本未注册云端映射，"
            "它们只在本机可见。"
        )

    # ---- 账本落盘（失败只影响去重，不影响已复制的数据）
    try:
        save_ledger(ledger, base)
    except OSError as exc:
        report.warnings.append(f"复制记账写入失败（下次可能重复复制同一批）：{exc.strerror or exc}")

    # ---- 写后校验：与写前基线比对，区分存量损坏和本次写坏
    # 存量损坏（写前就坏）只警告、不进 failed：它不该阻断登录身份切换，
    # 也不该把"写入已完成"的事实说成"复制失败"。真正的写坏仍进 failed，
    # switch 的硬失败判定语义保持不变。
    if not guard.verify_db_readable(db_path, "sessions"):
        text = "库不可读或 sessions 表丢失"
        if db_ok_before:
            report.failed.append(("workbuddy.db", f"写后校验失败：{text}"))
        else:
            report.warnings.append(f"存量损坏（写前已如此，本次写入未修复）：{text}")
    if edge_exists and not guard.verify_db_readable(edge_path, "edge_sync_mapping"):
        text = "库不可读或表丢失"
        if edge_ok_before:
            report.failed.append(("edge-sync-mapping", f"写后校验失败：{text}"))
        else:
            report.warnings.append(
                "存量损坏（写前已如此，本次写入未修复）：云端映射库不可读或表丢失"
            )

    if report.copied:
        # ---- 空间补建：给目标账号里缺对应目录空间的副本补一行
        # 空间引用匹配不到时会被置 NULL，客户端按 cwd 兜底归到「工作区」分组，
        # 那种分组没有「+新建任务」。目录在本机真实存在、目标账号名下又没有对应
        # 空间时补一行，副本的可操作性和手动切过去的一模一样。
        # ★ 必须在上面那次写库提交之后跑：候选按库里现状扫，事务内扫不到。
        try:
            made, hooked, _ = spacelink.create_missing(
                db_path, uids={plan.target_uid}, base=base, backup=False
            )
            report.spaces_created += made
            report.spaces_attached += hooked
        except Exception as exc:  # noqa: BLE001 - 收尾增强，不拖垮复制
            report.warnings.append(f"空间补建失败（副本已复制，不影响使用）：{exc}")

        report.warnings.append(
            "副本会在客户端重启后出现在目标账号的侧边栏；侧边栏快照由客户端自行重建，本工具不改它。"
        )
    return report


# ---------------------------------------------------------------- 自检


def _integrity_detail(conn: sqlite3.Connection) -> tuple[bool, str]:
    """从 integrity_check 的逐行结果里取 (是否完好, 首条具体问题)。

    integrity_check 出问题时**不抛异常**，而是把问题逐行返回；首行常是
    `*** in database main ***` 这种抬头，真正的原因在后面，取第一条非抬头的行。
    """
    rows = [str(r[0]).strip() for r in conn.execute("PRAGMA integrity_check")]
    if not rows or rows[0].lower() == "ok":
        return True, ""
    detail = next(
        (r for r in rows if r.lower() != "ok" and not r.startswith("***")),
        "；".join(rows),
    )
    return False, detail


def selftest_line(base: str | os.PathLike[str] | None = None) -> str:
    db = paths.workbuddy_db_path(base)
    if not db.is_file():
        return "copysession: 未找到会话数据库（跳过）"
    ledger = load_ledger(base)
    with dbcopy.readonly_db_copy(db) as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        cols = len(list(conn.execute('PRAGMA table_info("sessions")')))
        edge = "有" if "edge_sync_mapping" in tables else "无"

    # 云端映射库是**另一份文件**，旧版自检只看了主库里有没有同名表，从不打开它，
    # 于是这份库被并发写坏后自检照样报「接口就绪」，直到切换才暴露。
    # 这里用只读副本检查，绝不直接连原库（客户端可能正在运行、持有写锁）。
    edge_path = paths.edge_sync_db_path(base)
    if not edge_path.is_file():
        edge_health = "未找到"
    else:
        try:
            with dbcopy.readonly_db_copy(edge_path) as econn:
                ok, detail = _integrity_detail(econn)
            edge_health = "完好" if ok else f"损坏（{detail[:100]}）"
        except (OSError, sqlite3.Error) as exc:
            edge_health = f"校验失败（{type(exc).__name__}: {exc}）"
    return (
        f"copysession: 接口就绪, sessions {cols} 列, 账本 {len(ledger)} 条, "
        f"本库云端映射表 {edge}, 共 {len(tables)} 张表, 云端映射库 {edge_health}"
    )
