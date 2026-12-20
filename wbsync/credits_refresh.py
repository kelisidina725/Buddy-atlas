"""刷新积分 —— 参考 qoder-trae-workbuddy-switch 的 credits.rs 实现。

    POST https://www.workbuddy.cn/billing/meter/get-user-resource-summary
    或  https://www.codebuddy.cn/billing/meter/get-user-resource-summary
    Headers: Authorization: Bearer <明文 token>, X-User-Id, X-Domain,
             X-Client-Platform: web, Origin, Referer
    Body: {}

## 逐批到期明细（hover 用）

余额接口不含到期时间，明细另取两个包接口（与上游 credits.rs 一致）：

    POST /billing/meter/get-user-resource-free-packages   免费包（每天的发放在这里）
    POST /billing/meter/get-user-resource-paid-packages   付费包
    Body: PageNumber / PageSize / Status[0,3] / PackageCodes（含上游商品码）

每个包给 `DeductionEndTime`（毫秒）/ `ExpiredTime`（墙钟串）/ `CycleCapacityRemain`。
只收「未来到期且还有剩余」的包，按到期升序写入快照的 `expiringBatches`。
明细是**增强**：这两个请求失败只是没有明细，不会把已拿到的余额判成失败。

## 落点（只读第三方、只写自己的快照）

刷新结果写 `~/.workbuddy/wbsync-credit-snapshots.json`，与
buddy-switch 的 `credit_usage_snapshots.json` 格式相同（数组 + 五个字段）。
credits.py 优先读本项目快照，读不到才回退第三方文件。

## 边界

- 信封 token 前置短路，不发空 Bearer。
- 只写本项目数据目录，不改第三方工具的任何文件。
- 积分只取上游字段，不臆造；缺失显示「—」。
"""
from __future__ import annotations

import json
import math
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from . import authfile, credits, vault

SUMMARY_PATH = "/billing/meter/get-user-resource-summary"
FREE_PACKAGES_PATH = "/billing/meter/get-user-resource-free-packages"
PAID_PACKAGES_PATH = "/billing/meter/get-user-resource-paid-packages"
WEB_ENDPOINT = "https://www.workbuddy.cn"
API_ENDPOINT = "https://www.codebuddy.cn"
HTTP_TIMEOUT = 30
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/152.0.0.0 Safari/537.36"
)
SNAPSHOT_NAME = credits.LOCAL_SNAPSHOT_FILE  # 快照落点见 credits.local_snapshot_path
ENVELOPE_HINT = (
    "凭据是 WorkBuddy 加密信封且软件内无法解锁（需要本机已安装 WorkBuddy 客户端）；"
    "请直接在 WorkBuddy 客户端内确认登录（失效时重新扫码）"
)

# ---- 节流参数（与 checkin 同一套口径：账号之间 250ms、忙时等 2 秒重试一次）
BUSY_HINT = "请勿重复操作"
BUSY_RETRY_DELAY = 2.0
RATE_LIMIT_MAX_WAIT = 5.0
RATE_LIMIT_FALLBACK = 3.0
PAUSE_BETWEEN = 0.25
BUSY_FINAL_HINT = "服务端仍在处理上一次请求，请稍后再试"

# 上游商品码（来自 qoder-trae-workbuddy-switch 的 credits.rs）。解析不依赖它们，
# 只是明细接口必须带 PackageCodes 才肯返回；实际请求还会并上 summary 里出现的码。
FREE_PACKAGE_CODES = (
    "TCACA_code_008_cfWoLwvjU4",
    "TCACA_code_007_nzdH5h4Nl0",
    "TCACA_code_028_NtpWi0jzXs",
    "TCACA_code_029_6wCGEWquYy",
    "TCACA_code_030_BjSt89qTvr",
)
PAID_PACKAGE_CODES = (
    "TCACA_code_002_AkiJS3ZHF5",
    "TCACA_code_023_4xbGhMrE6q",
    "TCACA_code_026_BaESVICNoi",
    "TCACA_code_027_0FCGVA6vSa",
    "TCACA_code_009_0XmEQc2xOf",
    "TCACA_code_038_OhvqZtiPKr",
)

_TOTAL_KEYS = (
    "CycleCapacitySizePrecise", "CycleCapacitySize", "CycleTotalCapacity",
    "CapacitySizePrecise", "CapacitySize",
    "SlicePeriodCapacitySizePrecise", "SlicePeriodCapacitySize",
)
_REMAIN_KEYS = (
    "CycleCapacityRemainPrecise", "CycleCapacityRemain", "CycleRemainCapacity",
    "CapacityRemainPrecise", "CapacityRemain",
    "SlicePeriodCapacityRemainPrecise", "SlicePeriodCapacityRemain",
)


@dataclass(frozen=True)
class CreditResult:
    uid: str
    nickname: str
    status: str  # success | skipped | error
    remaining: float | None = None
    total: float | None = None
    message: str = ""
    # 逐批到期明细 (到期毫秒时间戳, 该批剩余)，按到期升序；拿不到就是空元组
    batches: tuple[tuple[int, float], ...] = ()


def _direct_opener():
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _text(value) -> str:
    return value.strip() if isinstance(value, str) else ""


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        number = float(value)
    except (ValueError, OverflowError):
        return None
    return number if number == number and number != float("inf") and number >= 0 else None


def _endpoint(domain: str) -> str:
    return WEB_ENDPOINT if domain in ("workbuddy.cn", "www.workbuddy.cn") else API_ENDPOINT


def _timestamp_ms(value: Any) -> int | None:
    """把上游的到期时间统一成毫秒时间戳。

    实测同一份响应里两种形态并存：`DeductionEndTime` 是毫秒数，`ExpiredTime`
    是墙钟字符串（`2026-12-01 22:04:12`）。空串表示「未设到期」，一律当未知。
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
        if not math.isfinite(number) or number <= 0:
            return None
        # 10 位是秒、13 位是毫秒；两者都见过，按量级判而不是按字段猜
        return int(number * 1000) if number < 1e11 else int(number)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if text.isdigit():
            return _timestamp_ms(int(text))
        for pattern in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
            try:
                return int(datetime.strptime(text, pattern).timestamp() * 1000)
            except ValueError:
                continue
    return None


def _post(origin: str, path: str, body: dict, uid: str, token: str,
          domain: str, opener=None, *, retry: bool = True) -> dict:
    req = urllib.request.Request(
        f"{origin}{path}", data=json.dumps(body).encode("utf-8"), method="POST"
    )
    for key, value in (
        ("User-Agent", USER_AGENT),
        ("Accept", "application/json, text/plain, */*"),
        ("Content-Type", "application/json"),
        ("Authorization", f"Bearer {token}"),
        ("X-User-Id", uid),
        ("X-Domain", domain),
        ("X-Client-Platform", "web"),
        ("Origin", origin),
        ("Referer", f"{origin}/profile/plans-usage"),
    ):
        req.add_header(key, value)
    try:
        with (opener or _direct_opener()).open(req, timeout=HTTP_TIMEOUT) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if retry and exc.code == 429:
            time.sleep(_retry_after_seconds(exc))
            return _post(origin, path, body, uid, token, domain, opener, retry=False)
        raise


def _retry_after_seconds(exc: urllib.error.HTTPError) -> float:
    """429 的等待秒数：优先 Retry-After，缺省退避 3 秒，上限 5 秒。"""
    raw = ""
    try:
        raw = exc.headers.get("Retry-After", "") if exc.headers else ""
    except AttributeError:
        raw = ""
    try:
        wait = float(str(raw).strip())
    except (TypeError, ValueError):
        wait = RATE_LIMIT_FALLBACK
    return max(0.0, min(RATE_LIMIT_MAX_WAIT, wait))


def is_busy_reply(payload: Any) -> bool:
    """服务端「上一次请求还在处理」的应答，不是失败也不是次数配额。"""
    if not isinstance(payload, dict):
        return False
    rows = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    message = _text(payload.get("message") or payload.get("msg")
                    or rows.get("message") or rows.get("msg"))
    return BUSY_HINT in message or "too many requests" in message.lower()


def _pick(data: dict, keys: tuple[str, ...]) -> float | None:
    for key in keys:
        value = _number(data.get(key))
        if value is not None:
            return value
    details = data.get("SlicePeriodUsageDetails") or data.get("slicePeriodUsageDetails")
    if isinstance(details, list) and details and isinstance(details[0], dict):
        for key in keys:
            value = _number(details[0].get(key))
            if value is not None:
                return value
    return None


def _sum_list(rows: dict, keys: tuple[str, ...]) -> tuple[float | None, float | None]:
    """按上游口径把多个资源包累加：快照的 total 就是各包 CycleTotalCapacity 之和。"""
    packages = None
    for key in keys:
        value = rows.get(key)
        if isinstance(value, list):
            packages = value
            break
    if not packages:
        return None, None
    remaining = total = None
    for package in packages:
        if not isinstance(package, dict):
            continue
        remain_value = _pick(package, _REMAIN_KEYS)
        if remain_value is not None:
            remaining = (remaining or 0.0) + remain_value
        total_value = _pick(package, _TOTAL_KEYS)
        if total_value is not None:
            total = (total or 0.0) + total_value
    return remaining, total


def parse_summary(data: dict) -> tuple[float | None, float | None]:
    """从上游 resource-summary 响应取 (remaining, total)。

    实测响应结构是 `data.Packages`（字符串数字），不是旧代码假设的
    `ResourcePackages`；认错字段会让每次刷新都写出一份空快照。
    """
    rows = data.get("data") if isinstance(data.get("data"), dict) else data
    remaining, total = _sum_list(
        rows, ("Packages", "packages", "ResourcePackages", "resourcePackages")
    )
    if remaining is None:
        # 上游同时给了按资源类型分组的 CreditGroups，字段口径与 Packages 一致
        remaining, total = _sum_list(rows, ("CreditGroups", "creditGroups"))
    if remaining is None:
        # 最后兜底：TotalCredits 是「可用总额」，拿不到分包明细时只报 remaining
        remaining = _number(rows.get("TotalCredits"))
        if remaining is None:
            remaining = _number(rows.get("totalCredits"))
    return remaining, total


_EXPIRE_KEYS = (
    "DeductionEndTime", "deductionEndTime",
    "ExpiredTime", "expiredTime",
    "CycleEndTime", "cycleEndTime",
)


def parse_package_batches(payload: dict, now_ms: int) -> tuple[tuple[int, float], ...]:
    """从资源包明细响应里取逐批到期 (到期毫秒, 该批剩余)，按到期升序。

    只保留「未来到期且还有剩余」的包：已过期的、已用完的不进列表 —— 它们既不是
    用户能用的额度，也不该抢占「先用哪个」的排序位（与上游 `upcomingExpiries` 同口径）。
    同一到期时刻的多个包合并成一批，避免一行流水账。
    """
    rows = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    accounts = rows.get("Accounts") or rows.get("accounts")
    if not isinstance(accounts, list):
        return ()
    merged: dict[int, float] = {}
    for package in accounts:
        if not isinstance(package, dict):
            continue
        remaining = None
        for key in ("CycleCapacityRemainPrecise", "CycleCapacityRemain",
                    "CapacityRemainPrecise", "CapacityRemain"):
            remaining = _number(package.get(key))
            if remaining is not None:
                break
        if not remaining or remaining <= 0:
            continue
        expire_at = None
        for key in _EXPIRE_KEYS:
            expire_at = _timestamp_ms(package.get(key))
            if expire_at:
                break
        if expire_at is None or expire_at <= now_ms:
            continue
        merged[expire_at] = merged.get(expire_at, 0.0) + remaining
    return tuple(sorted(merged.items()))


def _summary_codes(payload: dict) -> list[str]:
    rows = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    packages = rows.get("Packages") or rows.get("packages")
    if not isinstance(packages, list):
        return []
    out: list[str] = []
    for package in packages:
        if not isinstance(package, dict):
            continue
        code = _text(package.get("PackageCode") or package.get("packageCode"))
        if code and code not in out:
            out.append(code)
    return out


def fetch_batches(
    uid: str,
    token: str,
    domain: str,
    summary: dict | None = None,
    opener=None,
    now_ms: int | None = None,
) -> tuple[tuple[int, float], ...]:
    """拉逐包到期明细（免费包 + 付费包）。

    ★ 这是一个**增强**请求：超时、401、结构变化都只是「没有明细」，绝不把已经
      拿到的余额判成失败 —— 到期明细是 hover 用的附加信息，不能反过来拖垮主链路。
    """
    origin = _endpoint(domain)
    moment = datetime.now()
    now = int(time.time() * 1000) if now_ms is None else now_ms
    codes: list[str] = []
    for code in _summary_codes(summary or {}) + list(FREE_PACKAGE_CODES) + list(PAID_PACKAGE_CODES):
        if code and code not in codes:
            codes.append(code)
    slice_span = {
        "SlicePeriodStartTime": moment.strftime("%Y-%m-%d 00:00:00"),
        "SlicePeriodEndTime": moment.strftime("%Y-%m-%d 23:59:59"),
    }
    requests = (
        (FREE_PACKAGES_PATH, {
            "PageNumber": 1, "PageSize": 200, "Status": [0, 3],
            "PackageCodes": codes, **slice_span,
        }),
        (PAID_PACKAGES_PATH, {
            "PageNumber": 1, "PageSize": 200, "Status": [0, 3],
            "PackageCodes": codes, "NeedRenewInfo": True,
        }),
    )
    merged: dict[int, float] = {}
    for index, (path, body) in enumerate(requests):
        # 免费包与付费包两次请求之间也留间隔：同一账号连续两个包查询
        # 同样会撞「请求处理中」
        if index:
            time.sleep(PAUSE_BETWEEN)
        try:
            payload = _post(origin, path, body, uid, token, domain, opener)
        except Exception:  # noqa: BLE001 - 明细是增强，任何失败都只降级为「没有明细」
            continue
        if not isinstance(payload, dict) or payload.get("code") not in (0, 200):
            continue
        for expire_at, amount in parse_package_batches(payload, now):
            merged[expire_at] = merged.get(expire_at, 0.0) + amount
    return tuple(sorted(merged.items()))


def load_targets() -> list[tuple[str, str, str, str]]:
    """(uid, nickname, token, domain)：vault 全部来源（按需解锁信封）+ buddy-switch 明文。"""
    out: list[tuple[str, str, str, str]] = []
    seen: set[str] = set()
    store = vault.Vault.load()
    for uid, cred in store.entries.items():
        if not uid or uid in seen or cred.needs_relogin:
            continue
        unlocked, _err = vault.unlock_credential(cred)
        token = _text(unlocked.auth.get("accessToken"))
        if authfile.is_envelope(unlocked.auth.get("accessToken")):
            continue
        if token:
            seen.add(uid)
            out.append((uid, unlocked.nickname, token, unlocked.domain))
    rows = credits._load_json(Path.home() / ".buddy-switch" / "accounts.json")
    if isinstance(rows, list):
        for row in rows:
            if not isinstance(row, dict):
                continue
            uid = _text(row.get("uid") or row.get("id"))
            token = _text(row.get("access_token"))
            if not uid or not token or uid in seen:
                continue
            seen.add(uid)
            out.append((uid, _text(row.get("nickname")), token, _text(row.get("domain"))))
    return out


def target_for(uid: str) -> tuple[str, str, str, str] | None:
    """按 uid 取一条可用明文凭据（(uid, nickname, token, domain)）。

    单账号「刷新积分」要的是「这个账号能不能刷」，所以找不到就返回 None，
    由界面回一条带原因的 skipped，而不是静默什么都不做。
    """
    if not uid:
        return None
    for row in load_targets():
        if row[0] == uid:
            return row
    return None


def refresh_one(
    uid: str,
    nickname: str,
    token: str,
    domain: str,
    opener=None,
) -> CreditResult:
    if not isinstance(token, str) or not token:
        return CreditResult(uid, nickname, "skipped", message=ENVELOPE_HINT)
    origin = _endpoint(domain)
    try:
        result = _post(origin, SUMMARY_PATH, {}, uid, token, domain, opener)
        # 「请求处理中」等两秒再来一次；429 已在 _post 里退避过
        if is_busy_reply(result):
            time.sleep(BUSY_RETRY_DELAY)
            result = _post(origin, SUMMARY_PATH, {}, uid, token, domain, opener)
    except (urllib.error.HTTPError, urllib.error.URLError, OSError,
            ValueError, UnicodeDecodeError) as exc:
        return CreditResult(uid, nickname, "error", message=str(exc))
    if not isinstance(result, dict):
        return CreditResult(uid, nickname, "error", message="官方响应不是 JSON 对象")
    code = result.get("code")
    if code not in (0, 200):
        if is_busy_reply(result):
            return CreditResult(uid, nickname, "error", message=BUSY_FINAL_HINT)
        message = _text(result.get("message") or result.get("msg")) or str(code)
        return CreditResult(uid, nickname, "error", message=message)
    remaining, total = parse_summary(result)
    if remaining is None:
        return CreditResult(uid, nickname, "error", message="官方响应没有积分字段")
    batches = fetch_batches(uid, token, domain, summary=result, opener=opener)
    return CreditResult(
        uid, nickname, "success", remaining=remaining, total=total,
        message=f"{remaining:,.2f}" + (f" / {total:,.2f}" if total is not None else ""),
        batches=batches,
    )


def uncovered(
    targets: list[tuple[str, str, str, str]],
    all_uids: list[str],
    names: dict[str, str] | None = None,
    store: vault.Vault | None = None,
) -> list[CreditResult]:
    """账号页里有、但没有可用明文凭据的账号：显式回一条 skipped，别静默丢。"""
    covered = {t[0] for t in targets}
    creds = store if store is not None else vault.Vault.load()
    label_of = names or {}
    out: list[CreditResult] = []
    for uid in all_uids:
        if not uid or uid in covered:
            continue
        cred = creds.get(uid)
        name = (cred.nickname if cred is not None else "") or label_of.get(uid, "")
        if cred is None:
            message = "本机没有该账号的凭据，需在 WorkBuddy 客户端内登录该账号一次（本工具会自动采集）"
        elif cred.needs_relogin:
            message = "登录凭据已失效，需在 WorkBuddy 客户端内重新扫码登录"
        elif cred.token_form == "信封":
            message = ENVELOPE_HINT
        else:
            message = "凭据不完整（缺少 access token），需在 WorkBuddy 客户端内重新登录"
        out.append(CreditResult(uid, name, "skipped", message=message))
    return out


def refresh_all(
    targets: list[tuple[str, str, str, str]] | None = None,
    opener=None,
    write: bool = True,
    base: str | Path | None = None,
    all_uids: list[str] | None = None,
    names: dict[str, str] | None = None,
) -> list[CreditResult]:
    rows = targets if targets is not None else load_targets()
    results = []
    for index, (uid, nick, token, domain) in enumerate(rows):
        # 账号之间 250ms：一次全量是「每账号 3 个请求」，连着打最容易撞「处理中」
        if index:
            time.sleep(PAUSE_BETWEEN)
        results.append(refresh_one(uid, nick, token, domain, opener))
    if write:
        save_snapshot(results, base)
    if all_uids:
        results = results + uncovered(rows, all_uids, names)
    return results


def snapshot_path(base: str | Path | None = None) -> Path:
    return credits.local_snapshot_path(base)


def save_snapshot(results: list[CreditResult], base: str | Path | None = None) -> Path:
    """写本项目快照；沿用 buddy-switch 的五字段格式，供 credits.py 直接复用。"""
    path = snapshot_path(base)
    try:
        old = json.loads(path.read_text(encoding="utf-8"))
        rows = old if isinstance(old, list) else []
    except (OSError, ValueError, UnicodeDecodeError):
        rows = []
    now = int(time.time() * 1000)
    by_uid = {row.get("accountId"): row for row in rows if isinstance(row, dict)}
    for result in results:
        if result.status != "success" or result.remaining is None:
            continue
        row = {
            "accountId": result.uid,
            "accountName": result.nickname,
            "remaining": result.remaining,
            "total": result.total if result.total is not None else result.remaining,
            "ts": now,
        }
        # 到期明细是可选字段：拿不到就不写，免得把「没有明细」存成「没有到期积分」
        if result.batches:
            row["expiringBatches"] = [
                {"expireAt": expire_at, "remaining": amount}
                for expire_at, amount in result.batches
            ]
        by_uid[result.uid] = row
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(
        json.dumps(list(by_uid.values()), ensure_ascii=False, indent=2), encoding="utf-8"
    )
    tmp.replace(path)
    return path


def selftest_line() -> str:
    return "credits_refresh: 刷新积分模块就绪（按需解锁信封 / 失效凭据跳过，只写本项目快照）"
