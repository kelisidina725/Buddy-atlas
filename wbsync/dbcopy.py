"""安全地读取 WorkBuddy 的 SQLite 数据库。

## 为什么不直接连原库

实测：SQLite 打开 WAL 模式的库需要**写** `-wal` / `-shm` 边车文件；客户端运行时持有锁，
连**只读挂载**都会被拒绝。直接连不仅会失败，还有并发写损坏的风险。

## 做法

把 db 本体连同 `-wal` / `-shm` 一起复制到临时目录，再打开副本。
复制件带 WAL 时，SQLite 打开副本会自动 checkpoint，因此能读到最新数据。

原库全程只读，一个字节都不写。
"""
from __future__ import annotations

import os
import shutil
import sqlite3
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

# 对照参考项目 open_db 的 busy_timeout(5s) / Python sqlite3.connect(timeout=5)
BUSY_TIMEOUT_SECONDS = 5.0

# 需要一起复制的 SQLite 边车文件。
# ⚠️ 只有 -wal：-shm 是**易失**的共享内存索引（SQLite 官方明令不做备份的一部分），
#    它记录的是「哪个页面在 wal 的第几帧」——那是运行时状态。原样搬到副本上，
#    副本会带着一份指向别人 wal 的索引打开，checkpoint 时可能把错位的页写回主库，
#    结果就是 integrity_check 报 `wrong # of entries in index ...`。
#    不带 -shm 时 SQLite 会按 -wal 自己重建，这是官方推荐的恢复路径。
_SIDECARS = ("-wal",)


def copy_db_to(src: Path, dest_dir: Path) -> Path:
    """复制 db 本体与存在的边车文件到 dest_dir，返回副本路径。"""
    src = Path(src)
    if not src.is_file():
        raise FileNotFoundError(f"数据库不存在：{src}")
    dest_dir.mkdir(parents=True, exist_ok=True)
    dst = dest_dir / src.name
    shutil.copy2(src, dst)
    for suffix in _SIDECARS:
        side = src.with_name(src.name + suffix)
        if side.is_file():
            shutil.copy2(side, dst.with_name(dst.name + suffix))
    return dst


def heal_session_indexes(conn: sqlite3.Connection) -> str:
    """在**副本**上检测并重建 `sessions` 的索引。

    返回：
      - `"ok"`      健康，未改动
      - `"healed"`  检出了索引损坏，已重建
      - `"broken"`  损坏超出索引范围（页级 / 数据页），REINDEX 救不回来
      - `"skipped"` 探测本身失败（没有 sessions 表、库被锁等），不做判断

    ## 为什么需要

    客户端异常退出后（数据目录里那份 `workbuddy.db.needs-recovery` 就是它的标记），
    `sessions` 的索引可能残留「条目数不符」状态：**表数据本身是好的**，但任何
    回表查询都会抛 `database disk image is malformed`。切换账号第一步就是
    `WHERE user_id = ? ORDER BY ...`，查询计划恰好选中 `idx_sessions_space_group`，
    于是整个对话框崩在只读盘点 —— 用户看到的就是「切换账号报错」。

    副本是一次性的临时文件，在上面 `REINDEX` 即可；源库一个字节都不碰。

    ## 为什么判据是 quick_check

    试过更便宜的路子，都不成立：`SELECT count(*) ... INDEXED BY <idx>` 遍历索引
    不报错 —— 索引条目与表行**数量不符**时 B 树结构仍是完好的，
    直到按索引里的 rowid 回表取列，才会撞上不存在的页。要触发回表就得读真实列，
    那和跑一次业务查询没区别，反而漏判。`quick_check` 会逐行列出
    「wrong # of entries in index ...」，判据直接、结论完整（620 KB 的库实测 11 ms）。

    只有首行落在索引问题上才尝试修复：页级损坏重建索引也救不回来，硬修会把
    「库坏了」伪装成「库是空的」。
    """
    try:
        row = conn.execute("PRAGMA quick_check").fetchone()
    except sqlite3.Error:
        return "skipped"
    if row is None:
        return "skipped"
    problem = str(row[0]).strip().lower()
    if problem == "ok":
        return "ok"
    if "index" not in problem:
        return "broken"
    try:
        conn.execute('REINDEX "sessions"')
        conn.commit()
    except sqlite3.Error:
        return "broken"
    return "healed"


# 已确认健康的库：路径 -> (mtime, size)。同一次运行里 24 个读取入口会打开同一个库，
# 健康检查只该付一次代价；客户端写过库（mtime/size 变）就重新检查。
_HEALTH_CACHE: dict[str, tuple[float, int]] = {}


def _needs_health_check(db_path: Path) -> bool:
    try:
        st = db_path.stat()
    except OSError:
        return True
    return _HEALTH_CACHE.get(str(db_path)) != (st.st_mtime, st.st_size)


def _remember_healthy(db_path: Path) -> None:
    try:
        st = db_path.stat()
    except OSError:
        return
    _HEALTH_CACHE[str(db_path)] = (st.st_mtime, st.st_size)


@contextmanager
def readonly_db_copy(
    db_path: str | os.PathLike[str],
    workdir: str | os.PathLike[str] | None = None,
    timeout: float = BUSY_TIMEOUT_SECONDS,
    health: dict | None = None,
) -> Iterator[sqlite3.Connection]:
    """在临时副本上打开只读连接；退出时自动清理临时目录。

    用法::

        with readonly_db_copy(paths.workbuddy_db_path()) as conn:
            rows = conn.execute("select id, title from sessions").fetchall()

    `health` 传一个 dict 时，会写入本次健检结论（`health["state"]` 为
    `ok` / `healed` / `broken` / `skipped`），供调用方决定要不要提醒用户。
    """
    tmp = tempfile.mkdtemp(prefix="wbsync-db-", dir=str(workdir) if workdir else None)
    try:
        dst = copy_db_to(Path(db_path), Path(tmp))
        conn = sqlite3.connect(str(dst), timeout=timeout)
        try:
            conn.row_factory = sqlite3.Row
            # 索引损坏的库在副本上自愈后再交出连接：调用方全是只读盘点，
            # 不该因为一份可修的索引而整条流程失败
            state = "skipped"
            if _needs_health_check(Path(db_path)):
                state = heal_session_indexes(conn)
                if state == "healed":
                    # 重建后再核一次：确认副本真干净了，同时把健康状态记下来，
                    # 免得同一次运行里其余 20 多个读取入口各查一遍
                    state = "healed" if heal_session_indexes(conn) == "ok" else state
                if state == "ok":
                    _remember_healthy(Path(db_path))
            if health is not None:
                health["state"] = state
            yield conn
        finally:
            conn.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def table_exists(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=? LIMIT 1", (name,)
    ).fetchone()
    return row is not None


def column_exists(conn: sqlite3.Connection, table: str, column: str) -> bool:
    """列是否存在。用于防御性读取 —— sessions 表已历经十几次 migration，列会变。"""
    if not table_exists(conn, table):
        return False
    cols = {r[1] for r in conn.execute(f'PRAGMA table_info("{table}")')}
    return column in cols
