"""一键签到 —— 复用 qoder-trae-workbuddy-switch 的 checkin.rs 链路。

## 端点（CN；国际版不支持，本工具只面向 CN）

    POST https://www.codebuddy.cn/v2/billing/meter/checkin-activity-status
    POST https://www.codebuddy.cn/v2/billing/meter/checkin-status      (回退)
    POST https://www.codebuddy.cn/v2/billing/meter/daily-checkin

请求体 `{}`，鉴权头 `Authorization: Bearer <明文 token>` + `X-User-Id` / `X-Domain`。

## 凭据边界

信封 token 先用 `atreast` 解锁成明文（对齐参考项目 at_rest.rs），解不开才短路，
绝不发空 Bearer。签到源只读两类：

1. vault 里全部账号凭据（客户端采集的信封 / 官方登录 / 外部导入，按需解锁；
   已标记 `needs_relogin` 的跳过）；
2. `~/.buddy-switch/accounts.json` 的明文 token（只读，不改第三方文件）。

## 结果

success / already / error / skipped（无可用明文凭据）。日志写在本项目数据目录，
不写第三方工具的 `auto_checkin_logs.json`。
"""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import paths, vault

BASE = "https://www.codebuddy.cn"
CHECKIN_PREFIX = "/v2/billing/meter"
STATUS_PATH = f"{CHECKIN_PREFIX}/checkin-activity-status"
STATUS_FALLBACK = f"{CHECKIN_PREFIX}/checkin-status"
SUBMIT_PATH = f"{CHECKIN_PREFIX}/daily-checkin"

HTTP_TIMEOUT = 30
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/152.0.0.0 Safari/537.36"
)
ENVELOPE_HINT = (
    "凭据是加密信封态且软件内无法解锁（需要本机已安装 WorkBuddy 客户端）；"
    "请直接在 WorkBuddy 客户端内确认登录（失效时重新扫码）"
)
LOG_NAME = "wbsync-checkin-log.json"
LOG_KEEP_DAYS = 30
LOG_MAX = 500

# ---- 节流参数（别调小，除非先看过上游日志）
# 服务端对「上一次请求还没处理完」直接回「请求处理中，请勿重复操作」：
# 那不是失败，也不是次数配额，等两秒再发一次基本都能过。
BUSY_HINT = "请勿重复操作"
BUSY_RETRY_DELAY = 2.0
# 429 才是真限流：按 Retry-After 等，没有该头就退避 3 秒，上限 5 秒
RATE_LIMIT_MAX_WAIT = 5.0
RATE_LIMIT_FALLBACK = 3.0
# 账号之间拉开的最小间隔。上游工具日志里「同一秒 4 个账号一起打」全部撞在
# 「请求处理中」（11-18 00:03:39–42、11-20 00:30:15–18 各一组），
# 串行加间隔比事后重试便宜得多。
PAUSE_BETWEEN = 0.25
BUSY_FINAL_HINT = "服务端仍在处理上一次请求，请稍后再试"


@dataclass(frozen=True)
class Target:
    uid: str
    nickname: str
    token: str
    domain: str
    source: str


@dataclass(frozen=True)
class Result:
    uid: str
    nickname: str
    status: str  # success | already | error | skipped
    error: str = ""
    reward: float | None = None


@dataclass(frozen=True)
class DayStatus:
    """账号列表展示用的今日签到状态（只读本机日志，不联网）。

    state 取 signed / unsigned / unknown：
      * signed   —— 今日有 success 或 already 记录；
      * unsigned —— 今日有 error 或 skipped 记录（明确没签成）；
      * unknown  —— 今日没有记录，不猜「官方未签」。
    """
    state: str
    detail: str = ""


def _direct_opener():
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if number > 0 and number == number and number != float("inf") else None


def _first(data: dict, *keys: str) -> Any:
    for key in keys:
        if key in data and data[key] is not None:
            return data[key]
    return None


def is_busy_reply(payload: Any) -> bool:
    """服务端「上一次请求还在处理」的应答，不是失败。"""
    if not isinstance(payload, dict):
        return False
    message = _text(payload.get("message") or payload.get("msg"))
    return BUSY_HINT in message or "too many requests" in message.lower()


def _retry_after_command(exc: urllib.error.HTTPError) -> float:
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


def load_targets(
    store_dir: str | Path | None = None,
    cred_vault: vault.Vault | None = None,
) -> list[Target]:
    """汇总可用明文凭据，按 uid 去重（vault 全部来源优先，其次 buddy-switch）。"""
    out: list[Target] = []
    seen: set[str] = set()

    v = cred_vault if cred_vault is not None else vault.Vault.load()
    for uid, cred in v.entries.items():
        if not uid or uid in seen or cred.needs_relogin:
            continue
        unlocked, _err = vault.unlock_credential(cred)
        token = _text(unlocked.auth.get("accessToken"))
        if token:
            seen.add(uid)
            out.append(Target(uid, unlocked.nickname, token, unlocked.domain, unlocked.source))

    store = (
        Path(store_dir) if store_dir is not None
        else Path.home() / ".buddy-switch" / "accounts.json"
    )
    try:
        rows = json.loads(store.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        rows = []
    if isinstance(rows, dict):
        rows = rows.get("accounts")
    if isinstance(rows, list):
        for row in rows:
            if not isinstance(row, dict):
                continue
            uid = _text(row.get("uid") or row.get("id"))
            token = _text(row.get("access_token") or row.get("accessToken"))
            if not uid or not token or uid in seen:
                continue
            seen.add(uid)
            out.append(Target(
                uid,
                _text(row.get("nickname")),
                token,
                _text(row.get("domain")),
                "buddy-switch",
            ))
    return out


class CheckinClient:
    """可注入 opener 的签到客户端，便于离线 mock 测试。"""

    def __init__(self, opener=None, base: str = BASE):
        self._opener = opener or _direct_opener()
        self._base = base.rstrip("/")

    def _send(self, path: str, target: Target) -> dict:
        req = urllib.request.Request(
            f"{self._base}{path}", data=b"{}", method="POST"
        )
        req.add_header("User-Agent", USER_AGENT)
        req.add_header("Accept", "application/json")
        req.add_header("Content-Type", "application/json")
        req.add_header("Authorization", f"Bearer {target.token}")
        req.add_header("X-User-Id", target.uid)
        if target.domain:
            req.add_header("X-Domain", target.domain)
        try:
            with self._opener.open(req, timeout=HTTP_TIMEOUT) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            # 449/429 用同一套退避：上游限流时两边都见过
            return {
                "code": -1,
                "message": f"HTTP {exc.code}",
                "_http": int(exc.code),
                "_wait": _retry_after_command(exc),
            }
        except (urllib.error.URLError, OSError, ValueError, UnicodeDecodeError) as exc:
            return {"code": -1, "message": str(exc)}
        return data if isinstance(data, dict) else {"code": -1, "message": "响应不是 JSON 对象"}

    def _json(self, path: str, target: Target) -> dict:
        """一次请求，带两级退避：429 按时长等一次，「处理中」等两秒再发一次。

        592 次实测里没有出现过 429，只有「请勿重复操作」；两级都要有，
        否则换台机器/换个时段就会把限流当成普通失败。
        """
        resp = self._send(path, target)
        if resp.get("_http") == 429:
            time.sleep(float(resp.get("_wait") or RATE_LIMIT_FALLBACK))
            resp = self._send(path, target)
        if is_busy_reply(resp):
            time.sleep(BUSY_RETRY_DELAY)
            resp = self._send(path, target)
        return resp

    def status(self, target: Target) -> dict:
        """查今日状态；首选端点失败时回退一次。"""
        resp = self._json(STATUS_PATH, target)
        code = resp.get("code")
        if code not in (0, 200):
            resp = self._json(STATUS_FALLBACK, target)
            code = resp.get("code")
        if code not in (0, 200):
            if is_busy_reply(resp):
                return {"ok": False, "error": BUSY_FINAL_HINT}
            return {"ok": False, "error": _text(resp.get("message") or resp.get("msg"))
                    or f"code={code}"}
        data = resp.get("data") if isinstance(resp.get("data"), dict) else {}
        return {
            "ok": True,
            "todayCheckedIn": bool(_first(data, "today_checked_in", "todayCheckedIn")),
            "reward": _number(_first(data, "daily_credit", "dailyCredit"))
            or _number(_first(data, "today_credit", "todayCredit")),
        }

    def submit(self, target: Target) -> dict:
        resp = self._json(SUBMIT_PATH, target)
        code = resp.get("code")
        message = _text(resp.get("message") or resp.get("msg"))
        if code in (0, 200):
            return {"ok": True}
        if "已签到" in message or "repeat" in message.lower():
            return {"ok": True, "already": True}
        if is_busy_reply(resp):
            # 重试过一次仍「处理中」：直说稍后再试，别把这句话原样甩给用户
            return {"ok": False, "error": BUSY_FINAL_HINT}
        return {"ok": False, "error": message or f"code={code}"}


def checkin_one(target: Target, client: CheckinClient | None = None) -> Result:
    """单账号完整流程：状态查询 → 已签到/提交 → 结果。"""
    if not isinstance(target.token, str) or not target.token.strip():
        return Result(target.uid, target.nickname, "skipped", ENVELOPE_HINT)
    c = client or CheckinClient()
    state = c.status(target)
    if not state.get("ok"):
        return Result(target.uid, target.nickname, "error", str(state.get("error") or "状态查询失败"))
    if state.get("todayCheckedIn"):
        return Result(target.uid, target.nickname, "already")
    res = c.submit(target)
    if not res.get("ok"):
        return Result(target.uid, target.nickname, "error", str(res.get("error") or "签到失败"))
    if res.get("already"):
        return Result(target.uid, target.nickname, "already")
    return Result(target.uid, target.nickname, "success", reward=state.get("reward"))


def uncovered(
    targets: list[Target],
    all_uids: list[str],
    names: dict[str, str] | None = None,
    store: vault.Vault | None = None,
) -> list[Result]:
    """账号页里有、但拿不到可用明文凭据的账号 —— 必须显式报出来。

    此前这些账号连结果行都没有，界面上看起来就是「一键签到只签了 2 个」，
    用户无法判断是漏签还是签不了。这里按原因分档，交由界面说明补救方式。
    """
    covered = {t.uid for t in targets}
    creds = store if store is not None else vault.Vault.load()
    label_of = names or {}
    out: list[Result] = []
    for uid in all_uids:
        if not uid or uid in covered:
            continue
        cred = creds.get(uid)
        name = (cred.nickname if cred is not None else "") or label_of.get(uid, "")
        if cred is None:
            reason = "本机没有该账号的凭据，需在 WorkBuddy 客户端内登录该账号一次（本工具会自动采集）"
        elif cred.needs_relogin:
            reason = "登录凭据已失效，需在 WorkBuddy 客户端内重新扫码登录"
        elif cred.token_form == "信封":
            reason = ENVELOPE_HINT
        else:
            reason = "凭据不完整（缺少 access token），需在 WorkBuddy 客户端内重新登录"
        out.append(Result(uid, name, "skipped", reason))
    return out


def run_all(
    targets: list[Target] | None = None,
    client: CheckinClient | None = None,
    write_log: bool = True,
    base: str | Path | None = None,
    refresh_credits: bool = True,
    all_uids: list[str] | None = None,
    names: dict[str, str] | None = None,
) -> list[Result]:
    """一键签到：逐账号串行，单个失败不影响其它账号。

    签到只是发放额度，积分数字要等计费接口重新汇总才会变；上游工具也是
    「签到后顺带刷新额度」，所以这里默认对签到过的账号再拉一次积分快照，
    否则界面会停在签到前的余额。

    `all_uids` 传账号页的完整名单时，未进入 `targets` 的账号会补一条
    skipped 结果（只回传界面、不进签到日志），避免静默漏签。
    """
    rows = targets if targets is not None else load_targets()
    c = client or CheckinClient()
    results = []
    for index, target in enumerate(rows):
        # 账号之间拉开 250ms：服务端的「请求处理中」窗口比 1 秒还长，
        # 连续打过去只会拿到一串「请勿重复操作」
        if index:
            time.sleep(PAUSE_BETWEEN)
        results.append(checkin_one(target, c))
    if write_log:
        append_log(results, base)
    if refresh_credits:
        refresh_credits_after(rows, results, base)
    if all_uids:
        results = results + uncovered(rows, all_uids, names)
    return results


def refresh_credits_after(
    targets: list[Target],
    results: list[Result],
    base: str | Path | None = None,
) -> None:
    """对本次签到过的账号刷新积分并写快照；失败只影响积分，不影响签到结论。"""
    from . import credits_refresh

    by_uid = {t.uid: t for t in targets}
    fresh = []
    for result in results:
        if result.status not in ("success", "already"):
            continue
        target = by_uid.get(result.uid)
        if target is None or not target.token:
            continue
        # 签到刚结束就立刻打计费接口同样会撞「处理中」，这里也留间隔
        if fresh:
            time.sleep(PAUSE_BETWEEN)
        fresh.append(credits_refresh.refresh_one(
            target.uid, target.nickname, target.token, target.domain
        ))
    if not fresh:
        return
    try:
        credits_refresh.save_snapshot(fresh, base)
    except OSError:
        # 快照写不进去不该把签到结果变成失败
        pass


def append_log(results: list[Result], base: str | Path | None = None) -> Path:
    """日志只写本项目数据目录，不碰第三方工具的 auto_checkin_logs.json。"""
    path = paths.session_data_dir(base) / LOG_NAME
    try:
        old = json.loads(path.read_text(encoding="utf-8"))
        rows = old if isinstance(old, list) else []
    except (OSError, ValueError, UnicodeDecodeError):
        rows = []
    now = time.time()
    cutoff = (now - LOG_KEEP_DAYS * 86400) * 1000
    rows = [r for r in rows if isinstance(r, dict) and (r.get("ts") or 0) >= cutoff]
    for result in results:
        entry: dict[str, Any] = {
            "ts": int(now * 1000),
            "uid": result.uid,
            "nickname": result.nickname,
            "result": result.status,
        }
        if result.error:
            entry["error"] = result.error
        if result.reward is not None:
            entry["amount"] = result.reward
        rows.append(entry)
    rows = rows[-LOG_MAX:]
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)
    return path


def today_status(base: str | Path | None = None) -> dict[str, DayStatus]:
    """读今日签到结果，按 uid 取最新一条；没有记录的账号不在返回字典里。

    账号列表据此显示「已签到 / 未签到 / 未查询」三态。这里只读
    `wbsync-checkin-log.json`，不联网、不写盘，也不把「本机没签到记录」
    当成「官方未签到」—— 用户可能在本工具之外签过。
    """
    path = paths.session_data_dir(base) / LOG_NAME
    try:
        rows = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return {}
    if not isinstance(rows, list):
        return {}

    today = time.localtime()[:3]
    latest: dict[str, tuple[float, DayStatus]] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        uid = _text(row.get("uid"))
        ts = _number(row.get("ts"))
        if not uid or ts is None:
            continue
        try:
            when = time.localtime(ts / 1000)[:3]
        except (OverflowError, OSError, ValueError):
            continue
        if when != today:
            continue

        result = _text(row.get("result"))
        if result in ("success", "already"):
            status = DayStatus("signed", "今日已签到（本工具记录）")
        elif result in ("error", "skipped"):
            reason = _text(row.get("error"))
            detail = reason or (
                "今日签到失败" if result == "error" else "今日未参与签到"
            )
            status = DayStatus("unsigned", detail)
        else:
            continue
        prev = latest.get(uid)
        if prev is None or ts >= prev[0]:
            latest[uid] = (ts, status)
    return {uid: item[1] for uid, item in latest.items()}


def selftest_line() -> str:
    return "checkin: 一键签到模块就绪（按需解锁信封 / 失效凭据跳过，不写第三方日志）"
