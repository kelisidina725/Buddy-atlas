"""账号可用积分 —— 只读复用 Buddy Switch 已落盘的观察快照。

## 数据来源

部分账号切换工具会把「每个账号最近一次观察到的积分」写到本地
`~/.buddy-switch/credit_usage_snapshots.json`（示例结构）：

    [{"accountId": "...", "accountName": "...", "remaining": 1000.0,
      "total": 1200.0, "ts": 1700000000000}, ...]

同一目录的 `accounts.json` 每行同时带 `id`（Buddy Switch 内部 id，对应快照的
`accountId`）与 `uid`（WorkBuddy 真实 uid，也就是本工具的账号 uid）。两张表拼起来
就能把积分落到本工具的账号卡上，无需重新实现计费接口。

## 逐批到期明细（hover 用）

第三方快照**只有余额没有到期时间**。到期明细由本工具「刷新积分」自己拉
（`get-user-resource-free-packages`，见 `credits_refresh.py`），以可选字段
`expiringBatches: [{"expireAt": 毫秒, "remaining": 该批剩余}]` 写进同一份快照。
旧快照没有这个字段时 `batches` 为空 —— 界面只显示「暂无到期明细」，不猜到期日。

## 边界（改这里之前先读完）

1. **不联网、不解密、不读凭据**：只读 `accounts.json` 的 `id/uid` 与快照的
   `accountId/remaining/total/ts` 共六个白名单字段。那份文件里还有
   `access_token` / `refresh_token` / `auth_raw` / `profile_raw`，一律不碰。
   本工具的产品定位是离线兜底，实时查余额需要解密客户端加密信封并外发请求，
   那属于另一个需要用户单独授权的能力，不能顺手做进来。
2. **显示的是最近一次观察值，不是实时余额**：界面必须带上观察时间，否则
   「可用积分」会被当成此刻精确的账户余额。
3. **缺失即降级**：文件不存在、损坏、类型不对、负数 / NaN，一律返回 `None`
   让界面显示「—」。绝不用 0 冒充「没积分」——那是最容易误导人的假数据。
"""
from __future__ import annotations

import json
import math
import os
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

STORE_DIRNAME = ".buddy-switch"
ACCOUNTS_FILE = "accounts.json"
SNAPSHOT_FILE = "credit_usage_snapshots.json"
# 本项目「刷新积分」自建的快照（同格式，accountId 直接是真实 uid）
LOCAL_SNAPSHOT_FILE = "wbsync-credit-snapshots.json"


@dataclass(frozen=True)
class Credit:
    """一个账号最近一次被观察到的积分。"""

    remaining: float
    total: float
    observed_at: int  # 毫秒时间戳
    # 逐批到期明细 (到期毫秒时间戳, 该批剩余积分)，按到期升序；第三方快照没有这块
    batches: tuple[tuple[int, float], ...] = ()
    # 明细的来源观察时刻（与 observed_at 可能不同：第三方更新余额时不会带明细）
    batches_at: int = 0

    @property
    def value_text(self) -> str:
        return f"{self.remaining:,.2f}"

    @property
    def time_text(self) -> str:
        return _clock(self.observed_at)

    def upcoming(self, limit: int | None = None) -> list[tuple[int, float]]:
        """未来才到期、且还有剩余的批次，按到期升序；limit 截断（None 表示全部）。

        已过期 / 剩余为 0 / 时间不是数的批次一律剔除 —— 与上游 `summarizeExpiring`
        同口径：算不准的批次不展示，绝不推测一个到期日出来。
        """
        now = int(time.time() * 1000)
        rows = [
            (int(expire_at), float(amount))
            for expire_at, amount in self.batches
            if expire_at > now and amount > 0
        ]
        rows.sort(key=lambda row: row[0])
        return rows if limit is None else rows[:limit]


def change_delta(before: float | None, after: float | None) -> float | None:
    """刷新前后的积分差；缺旧值或差值在两位小数下为 0 时返回 None（不展示变化）。"""
    if before is None or after is None:
        return None
    delta = float(after) - float(before)
    return delta if abs(delta) >= 0.005 else None


def signed_change(delta: float) -> str:
    """带符号的变化文案，例如 +0.14 / -2.00。"""
    return f"{delta:+,.2f}"


def _clock(timestamp_ms: int, *, absolute: bool = False) -> str:
    """毫秒时间戳 → 界面文案；absolute=True 给「YYYY-MM-DD HH:mm」（到期行用）。"""
    if not timestamp_ms:
        return "时间未知"
    try:
        moment = datetime.fromtimestamp(timestamp_ms / 1000)
    except (OSError, OverflowError, ValueError):
        return "时间未知"
    if absolute:
        return f"{moment:%Y-%m-%d %H:%M}"
    if moment.date() == datetime.now().date():
        return f"今天 {moment:%H:%M}"
    return f"{moment:%m-%d %H:%M}"


def clock_text(timestamp_ms: int, *, absolute: bool = False) -> str:
    """界面对外用的时间文案（`_clock` 的公开入口）。

    账号页的到期列表与「检查时间」都要它；不给公开名就得从界面里 import
    带下划线的私有函数，改一次内部实现就会打穿到 UI。
    """
    return _clock(timestamp_ms, absolute=absolute)


def merge_minutes(rows: list[tuple[int, float]]) -> list[tuple[int, float]]:
    """把同一分钟到期的批次并成一行。

    上游的到期时刻精确到秒，而明细只显示到分钟：不合并就会出现两行一模一样的
    「2026-12-08 00:00 · 8.00 / 100.00」，读起来像重复数据。合并只影响展示，
    金额仍然是各批剩余之和。
    """
    merged: dict[int, float] = {}
    for expire_at, amount in rows:
        minute = expire_at // 60_000 * 60_000
        merged[minute] = merged.get(minute, 0.0) + amount
    return sorted(merged.items())


def expiry_tooltip(credit: Credit | None, limit: int = 7) -> str:
    """积分悬停文案：按到期升序，最多 limit 条；不足 limit 条时全部展示。

    ⚠️ 拿不到明细时只说明「没有明细」，**不推算**到期日；也不因为余额有数字就
       编一条「N 天后到期」出来。
    """
    if credit is None:
        return "暂无可用积分数据\n点「刷新积分&token」可获取（需明文凭据账号）"
    batches = merge_minutes(credit.upcoming())
    if not batches:
        if credit.batches_at:
            return f"当前没有未来到期的积分批次\n明细观察 {_clock(credit.batches_at)}"
        return "没有逐批到期明细\n点「刷新积分&token」可获取（加密信封账号拿不到）"
    lines: list[str] = []
    if len(batches) <= limit:
        lines.append(f"积分到期（共 {len(batches)} 批）")
    else:
        lines.append(f"积分到期（最快 {limit} 批 / 共 {len(batches)} 批）")
    for expire_at, amount in batches[:limit]:
        lines.append(f"{_clock(expire_at, absolute=True)} · {amount:,.2f} 积分")
    if len(batches) > limit:
        lines.append(f"…另有 {len(batches) - limit} 批更晚到期")
    lines.append(f"明细观察 {_clock(credit.batches_at)}")
    return "\n".join(lines)


def store_dir(base: str | os.PathLike[str] | None = None) -> Path:
    """第三方积分目录。

    base 统一按「home 根目录」解释（与 `paths.session_data_dir` 同一口径），
    单测传临时 home 就能同时隔离第三方目录与本工具快照目录。
    """
    root = Path(base) if base is not None else Path.home()
    return root / STORE_DIRNAME


def local_snapshot_path(base: str | os.PathLike[str] | None = None) -> Path:
    """本工具「刷新积分」写出的快照路径（会话数据目录）。"""
    from . import paths

    return paths.session_data_dir(base) / LOCAL_SNAPSHOT_FILE


def _load_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        # 文件不在 / 半个写入 / 编码坏了都算「没有数据」，不抛到界面上
        return None


def _number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
    elif isinstance(value, str):
        try:
            number = float(value.strip())
        except ValueError:
            return None
    else:
        return None
    if not math.isfinite(number) or number < 0:
        return None
    return number


def _id_to_uid(base: str | os.PathLike[str] | None) -> dict[str, str]:
    rows = _load_json(store_dir(base) / ACCOUNTS_FILE)
    if not isinstance(rows, list):
        return {}
    out: dict[str, str] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        # 白名单取值：整行对象不往外传，避免把凭据字段带进调用方
        buddy_id, uid = row.get("id"), row.get("uid")
        if isinstance(uid, str) and uid:
            # buddy-switch 内部 id → 真实 uid（第三方快照用）
            if isinstance(buddy_id, str) and buddy_id:
                out[buddy_id] = uid
            # 真实 uid → 自己：本项目刷新快照直接写真实 uid
            out[uid] = uid
    return out


def _batches(row: dict) -> tuple[tuple[int, float], ...]:
    """读一条快照里的逐批到期明细；没有就返回空元组（第三方快照一律没有）。

    同一到期时刻合并成一批，避免把一次发放拆成多行流水账 —— 与上游
    `summarizeExpiring` 的合并口径一致。
    """
    raw = row.get("expiringBatches")
    if not isinstance(raw, list):
        return ()
    merged: dict[int, float] = {}
    for item in raw:
        if not isinstance(item, dict):
            continue
        expire_at = item.get("expireAt")
        if isinstance(expire_at, bool) or not isinstance(expire_at, (int, float)):
            continue
        amount = _number(item.get("remaining"))
        if amount is None or amount <= 0:
            continue
        merged[int(expire_at)] = merged.get(int(expire_at), 0.0) + amount
    return tuple(sorted(merged.items()))


def _combine(prev: Credit | None, new: Credit) -> Credit:
    """合并同一账号的两条观察：数字取更新的那条，明细取「更新且带明细」的那条。

    第三方快照只写余额、不写明细；如果直接「谁新用谁」，对方刷新一次余额就会把
    我们刚拉到的逐批到期明细抹掉。反过来也不能拿旧明细冒充新余额，所以两部分
    各自记观察时刻，界面同时标出明细的观察时间。
    """
    if prev is None:
        return new
    newest = new if new.observed_at > prev.observed_at else prev
    detail = new if new.batches_at > prev.batches_at else prev
    return Credit(
        remaining=newest.remaining,
        total=newest.total,
        observed_at=newest.observed_at,
        batches=detail.batches if detail.batches_at else (),
        batches_at=detail.batches_at,
    )


def _collect(rows: Any, mapping: dict[str, str], *, local: bool) -> dict[str, Credit]:
    """把一份快照数组折成 uid → 最新 Credit。

    local=True 时 accountId 就是本工具的真实 uid；第三方快照要先过 id→uid 映射。
    """
    latest: dict[str, Credit] = {}
    if not isinstance(rows, list):
        return latest
    for row in rows:
        if not isinstance(row, dict):
            continue
        account_id = row.get("accountId")
        if not isinstance(account_id, str):
            continue
        uid = account_id if local else mapping.get(account_id)
        if not uid:
            continue
        ts = row.get("ts")
        if isinstance(ts, bool) or not isinstance(ts, (int, float)):
            continue
        remaining = _number(row.get("remaining"))
        if remaining is None:
            continue
        total = _number(row.get("total"))
        if total is None:
            total = remaining
        batches = _batches(row)
        latest[uid] = _combine(
            latest.get(uid),
            Credit(
                remaining=remaining,
                total=total,
                observed_at=int(ts),
                batches=batches,
                batches_at=int(ts) if batches else 0,
            ),
        )
    return latest


def read_credits(
    base: str | os.PathLike[str] | None = None,
) -> dict[str, Credit]:
    """按本工具 uid 返回每个账号最新的一条积分快照；没有数据返回空字典。

    ★ 两个来源必须合并，不能「有本地文件就完全不看第三方」：
      v1.18.x 曾因一份空的 `wbsync-credit-snapshots.json` 把第三方观察到
      的积分整体遮蔽，界面一律显示「—」。空文件不是「没有积分」，只是
      「这次刷新没成功」。
    """
    mapping = _id_to_uid(base)
    merged = _collect(_load_json(store_dir(base) / SNAPSHOT_FILE), mapping, local=False)
    local = _collect(_load_json(local_snapshot_path(base)), {}, local=True)
    for uid, credit in local.items():
        merged[uid] = _combine(merged.get(uid), credit)
    return merged


def credit_for(
    uid: str, base: str | os.PathLike[str] | None = None
) -> Credit | None:
    """单个账号的积分；拿不到就返回 None，由界面显示降级文案。"""
    if not uid:
        return None
    return read_credits(base).get(uid)
