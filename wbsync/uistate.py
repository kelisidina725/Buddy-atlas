"""界面偏好 —— 这是「这台机器怎么用这个工具」，不参与同步。

## 为什么单独一个文件

`wbsync-accounts.json` 存的是账号别名与客户端昵称缓存，语义是"这些账号在这台机器上
叫什么"；这里是"列表哪几组被我收起来了"。两者都是本地偏好，但改变频率差得远：
别名一年改两次，折叠状态一天点十次。合成一个文件的话，每次点折叠都要
重写一份别名表，写坏一次就把名字丢了。

## 为什么只存折叠的分组名，不存展开的

新增的工作空间默认就应该是展开的 —— 存"展开列表"会导致换个项目后
新组默认收起，用户找不到内容。存"收起名单"是 fail-open 的：
名单里没有的一律展开。
"""
from __future__ import annotations

import json
import os
from pathlib import Path

from . import paths

CONFIG_NAME = "wbsync-ui.json"
CONFIG_VERSION = 1


def _config_path(base: str | os.PathLike[str] | None = None) -> Path:
    return paths.session_data_dir(base) / CONFIG_NAME


def _read_all(base: str | os.PathLike[str] | None = None) -> dict:
    """整份偏好读成一个 dict。缺失/损坏/类型不对一律当空，绝不上抛。"""
    p = _config_path(base)
    if not p.is_file():
        return {}
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def _write_all(data: dict, base: str | os.PathLike[str] | None = None) -> None:
    """整份写回。

    先写临时文件再替换：这个文件在用户每次点折叠、每次改窗口大小时都会被写，
    中途崩一次留下半个 JSON，下次启动就整份偏好读不出来了。
    """
    p = _config_path(base)
    payload = dict(data)
    payload["version"] = CONFIG_VERSION
    tmp = p.with_suffix(".tmp")
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, p)
    except OSError:
        # 偏好存不下来不该阻断任何主流程：下次再改还会尝试保存
        tmp.unlink(missing_ok=True)


def _update(changes: dict, base: str | os.PathLike[str] | None = None) -> None:
    """按 key 合并写回 —— 每个保存函数只碰自己那几个键。

    合并而不是整体覆盖：折叠状态与窗口尺寸由不同时机写入，
    谁后写谁就会把对方的键抹掉，那是「调好的窗口大小过两天又被重置」的成因。
    """
    data = _read_all(base)
    data.update(changes)
    _write_all(data, base)


def load_collapsed(base: str | os.PathLike[str] | None = None) -> set[str]:
    """读回收起的分组名。文件缺失、损坏、字段类型不对都当作"没有收起任何组"。"""
    names = _read_all(base).get("collapsed_groups")
    if not isinstance(names, list):
        return set()
    return {str(n) for n in names if str(n).strip()}


def save_collapsed(names: set[str], base: str | os.PathLike[str] | None = None) -> None:
    """写回收起的分组名（其余偏好原样保留）。"""
    _update({"collapsed_groups": sorted(names)}, base)


def load_expanded(base: str | os.PathLike[str] | None = None) -> set[str]:
    """读回**被主动展开过**的二级分组名。

    三级树里「一级展开、二级收起」是默认态，只记收起名单就不够用了：新出现的
    日期/空间与用户手动展开过的分组在文件里长得一模一样，重开一次又全部缩回去。
    所以二级另存一份「展开过的」名单，默认（不在名单里）就是收起。
    """
    names = _read_all(base).get("expanded_groups")
    if not isinstance(names, list):
        return set()
    return {str(n) for n in names if str(n).strip()}


def save_expanded(names: set[str], base: str | os.PathLike[str] | None = None) -> None:
    """写回展开过的二级分组名（其余偏好原样保留）。"""
    _update({"expanded_groups": sorted(names)}, base)


def load_share_data(base: str | os.PathLike[str] | None = None) -> bool:
    """「让所有账号共用同一份数据」这个开关。

    它记录的是**意愿**，不是数据状态：开着表示用户希望各账号数据一致，
    关掉只表示不再提醒，绝不会删掉任何一条会话。
    """
    return bool(_read_all(base).get("share_data"))


def save_share_data(on: bool, base: str | os.PathLike[str] | None = None) -> None:
    """只改 share_data 这一个键，其余偏好（折叠名单、窗口尺寸）原样保留。"""
    _update({"share_data": bool(on)}, base)


# ---------------------------------------------------------------- 切换账号：删除同步
# 复制会话让一段对话在两个账号里各有一份；删除只作用于被删的那一份，另一份仍在。
# 于是切回去时它会被当成「源账号独有」再复制回来 —— 删过的会话又出现了。
# 这个开关记录的是「切换时要不要把删除标记同步给族内其他副本」。
#
# 默认关闭：升级后第一次切换不该静默改动历史删除状态。用户勾一次之后就记住。


def load_switch_sync_delete(base: str | os.PathLike[str] | None = None) -> bool:
    """读回「切换账号时同步删除状态」。键缺失/类型不对一律当关闭。"""
    return bool(_read_all(base).get("switch_sync_delete", False))


def save_switch_sync_delete(on: bool, base: str | os.PathLike[str] | None = None) -> None:
    """只改 switch_sync_delete 这一个键，其余偏好原样保留。"""
    _update({"switch_sync_delete": bool(on)}, base)


# ---------------------------------------------------------------- 切换账号：切换后是否自动启动
# 切换流程无论如何都会先关闭客户端（认证文件运行中可能被回写，热写会打架），
# 这个开关只控制最后一步「是否把客户端拉起来」。不勾选 = 切完后保持关闭、用户手动打开。
#
# 默认开启：与加开关之前的行为一致（原先固定重启），升级上来的人体验不变。
# 只有用户明确取消勾选才落盘 False。


def load_switch_restart(base: str | os.PathLike[str] | None = None) -> bool:
    """读回「切换后自动启动 WorkBuddy」。键缺失/类型不对一律当开启。"""
    return bool(_read_all(base).get("switch_restart", True))


def save_switch_restart(on: bool, base: str | os.PathLike[str] | None = None) -> None:
    """只改 switch_restart 这一个键，其余偏好原样保留。"""
    _update({"switch_restart": bool(on)}, base)


# ---------------------------------------------------------------- 关闭窗口的默认动作
# 关闭时问过一次「退出还是收进托盘」，用户勾上「不再询问」就把**这次的选择**记住：
# 选托盘的下次直接收进托盘，选退出的下次直接退出，不再弹框。
#
# 空串表示仍然每次询问 —— 这是缺省值，也是「恢复询问」写回去的值。
# 只有用户明确勾选才落盘：老版本升级上来的人不该被静默改成某种行为。
CLOSE_ASK = ""
CLOSE_TRAY = "tray"
CLOSE_QUIT = "quit"


def load_close_action(base: str | os.PathLike[str] | None = None) -> str:
    """读回记住的关闭动作。缺失 / 类型不对 / 未知值一律当「每次询问」。

    ★ 宁可多问一次，也不能把一个看不懂的值当成「直接退出」执行。
    """
    raw = _read_all(base).get("close_action")
    return raw if raw in (CLOSE_TRAY, CLOSE_QUIT) else CLOSE_ASK


def save_close_action(action: str, base: str | os.PathLike[str] | None = None) -> None:
    """写回关闭动作；传空串即恢复「每次询问」。其余偏好原样保留。"""
    _update({"close_action": action if action in (CLOSE_TRAY, CLOSE_QUIT) else CLOSE_ASK}, base)


# ---------------------------------------------------------------- 隐藏的会话
# 「清除已删除」对 `transport=cloud` 的会话是无效的：删掉本地行等于抹掉客户端
# 告诉云端「这条我删了」的唯一信号，客户端重启后对账会把会话重新下发
# （实测 26 条一次性回流：rowid 连续追加在表尾、deleted_at 仍为 -1、云端映射为空）。
# 所以这类目标改为**只在本工具里隐藏**：记下 cid，盘点时排除。
# 磁盘与客户端状态一律不动，误操作可一键恢复显示。


def load_hidden(base: str | os.PathLike[str] | None = None) -> set[str]:
    """读回被隐藏的会话 cid。缺失/损坏/类型不对一律当作「没有隐藏任何会话」。"""
    cids = _read_all(base).get("hidden_sessions")
    if not isinstance(cids, list):
        return set()
    return {str(c) for c in cids if str(c).strip()}


def save_hidden(cids, base: str | os.PathLike[str] | None = None) -> None:
    """整体替换隐藏名单（其余偏好原样保留）。

    传空集合即「全部恢复显示」—— 不存在增量接口，避免名单在两处各改一半。
    """
    _update({"hidden_sessions": sorted({str(c).strip() for c in cids if str(c).strip()})}, base)


# ---------------------------------------------------------------- 移出的账号
# 原型里的「删除账号」只承诺一件事：把这个账号**移出本工具账号页**。
# 凭据库、会话库、账号目录、客户端侧边栏快照一律不动 —— 所以这里和
# hidden_sessions 同一套模型：记下 uid，盘点后过滤，随时可恢复。
# 真删凭据是另一件事（会让人再也切不回去），需要单独授权，不能顺手做进来。


def load_hidden_accounts(base: str | os.PathLike[str] | None = None) -> set[str]:
    """读回被移出账号页的 uid。缺失/损坏/类型不对一律当作「没有移出任何账号」。"""
    uids = _read_all(base).get("hidden_accounts")
    if not isinstance(uids, list):
        return set()
    return {str(u) for u in uids if str(u).strip()}


def save_hidden_accounts(uids, base: str | os.PathLike[str] | None = None) -> None:
    """整体替换移出名单（其余偏好原样保留）。

    传空集合即「全部恢复」—— 与会话隐藏同理，不做增量接口，避免名单在两处各改一半。
    """
    _update(
        {"hidden_accounts": sorted({str(u).strip() for u in uids if str(u).strip()})},
        base,
    )


# ---------------------------------------------------------------- 账号回收站
# 回收站 = 移出名单 + 移出时刻，保留 30 天可恢复。这里只记账，不删凭据 / 会话 / 目录：
# 本工具的账号是从四来源动态推导的，没有独立账号库，「真删」无处可删也不该删。
TRASH_TTL_SECONDS = 30 * 24 * 3600


def load_account_trash(base: str | os.PathLike[str] | None = None) -> dict[str, int]:
    """读回收站：uid → 移出时刻（epoch 秒）。损坏 / 类型不对当空。

    自动清理 30 天前的条目：只对**有时间戳**的项生效，旧版只写名单没时间戳的
    记录（值 0）永不自动过期，避免升级后老用户的账号悄悄「过期」。
    """
    import time as _time

    raw = _read_all(base).get("account_trash")
    if not isinstance(raw, dict):
        return {}
    now = int(_time.time())
    kept: dict[str, int] = {}
    for key, value in raw.items():
        uid = str(key).strip()
        if not uid:
            continue
        try:
            at = int(value)
        except (TypeError, ValueError):
            at = 0
        # 只对有时间戳且已满 30 天的项过期；值 0（旧版遗留）永不自动过期
        if at > 0 and now - at >= TRASH_TTL_SECONDS:
            continue
        kept[uid] = at
    # 读函数不写盘：此前在这里 _update 会把 hidden_accounts 按过期项重写一遍，
    # 而 _hidden_accounts() 每次调用都会经过这里 —— 恢复刚清空名单，紧随其后的
    # 一次读取又用旧快照写回，界面就出现「恢复了又变回去」。过期清理解耦到
    # save 侧与启动时统一做，读路径保持纯净。
    return kept


def save_account_trash(
    entries: dict[str, int], base: str | os.PathLike[str] | None = None
) -> None:
    """整体替换回收站时间戳（其余偏好原样保留）。

    写盘时顺带剔除已过期项 —— 清理只发生在写路径，读路径（load_account_trash）
    保持纯净，避免"读一次就改一次盘"把刚恢复的名单又写回去。
    """
    import time as _time

    now = int(_time.time())
    cleaned: dict[str, int] = {}
    for u, t in entries.items():
        uid = str(u).strip()
        if not uid:
            continue
        try:
            at = int(t)
        except (TypeError, ValueError):
            at = 0
        # 值 0 是旧版遗留（只写名单没时刻），保留且不自动过期；
        # 有时刻且满 30 天的这里直接不写，等同于清理。
        if at > 0 and now - at >= TRASH_TTL_SECONDS:
            continue
        cleaned[uid] = at
    _update({"account_trash": cleaned}, base)


# ---------------------------------------------------------------- 窗口尺寸
# 存的是**逻辑像素**的 (x, y, 宽, 高)。设计稿 1114×660 在 125% 缩放的笔记本上
# 比屏幕还高，所以「用户调小过一次」这件事必须记住，否则每次启动都重演。
# 旁边另存 window_geometry_design = 记这份几何时的默认尺寸：默认值一改
# （例如 1440×932 → 1114×660），旧几何就不该再把窗口撑回旧宽度。


def load_window_geometry(base: str | os.PathLike[str] | None = None) -> tuple[int, int, int, int] | None:
    """读回窗口几何。字段缺失或数值不合理一律当没有记录。"""
    item = _read_all(base).get("window_geometry")
    if not isinstance(item, (list, tuple)) or len(item) != 4:
        return None
    try:
        x, y, w, h = (int(v) for v in item)
    except (TypeError, ValueError):
        return None
    # 太小说明写坏了；位置允许为负（副屏在主屏左侧是常态），只卡尺寸
    if w < 600 or h < 400 or w > 20000 or h > 20000:
        return None
    return x, y, w, h


def save_window_geometry(
    rect,
    base: str | os.PathLike[str] | None = None,
    design: tuple[int, int] | None = None,
) -> None:
    """记下几何；`design` 是此刻的默认窗口尺寸，供 restore 判断记录是否过期。

    `base` 保持第二位位置参数不变 —— 既有调用与单测都按 (rect, base) 传。
    两个键一次写回，避免「几何写进去了、版本没写」的半截状态。
    """
    x, y, w, h = (int(v) for v in rect)
    changes: dict = {"window_geometry": [x, y, w, h]}
    if design is not None:
        changes["window_geometry_design"] = [int(design[0]), int(design[1])]
    _update(changes, base)


def load_window_geometry_design(
    base: str | os.PathLike[str] | None = None,
) -> tuple[int, int] | None:
    """读回记几何时的默认尺寸；老文件没有这个键时返回 None（视为过期）。"""
    item = _read_all(base).get("window_geometry_design")
    if not isinstance(item, (list, tuple)) or len(item) != 2:
        return None
    try:
        w, h = (int(v) for v in item)
    except (TypeError, ValueError):
        return None
    if w <= 0 or h <= 0:
        return None
    return w, h


# ---------------------------------------------------------------- 客户端路径
# 「导入完成后自动重启」依赖客户端 exe 路径。进程在跑时可以从进程映像取，
# 一旦用户先手动退出（或上一次导入后没被拉起），进程枚举就什么也拿不到。
# 记住上一次成功定位到的路径，这种情况仍然能把客户端拉起来。


def load_client_exe(base: str | os.PathLike[str] | None = None) -> str:
    path = _read_all(base).get("client_exe")
    return str(path) if isinstance(path, str) and path.strip() else ""


def save_client_exe(path: str, base: str | os.PathLike[str] | None = None) -> None:
    text = (path or "").strip()
    if not text:
        return
    if load_client_exe(base) == text:
        return  # 没变化就不写盘：这个键在每次导入时都会被碰一次
    _update({"client_exe": text}, base)
