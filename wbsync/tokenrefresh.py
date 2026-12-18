"""单账号刷新 token —— 复用 qoder-trae-workbuddy-switch 的 refresh.rs 链路。

    POST https://www.codebuddy.cn/v2/plugin/auth/token/refresh
    Headers: Authorization: Bearer <明文 access_token>, X-User-Id,
             X-Domain, X-Refresh-Token: <明文 refresh_token>
    Body: {}

## 边界

- 只处理 vault 里 `source="oauth"` 的明文凭据；信封 / 其它来源前置短路。
- 成功更新 vault 条目的 accessToken / refreshToken / expiresAt / refreshExpiresAt；
  不写官方认证文件，不写第三方账号库。
- 失败区分 transient（网络 / 5xx，不改凭据）与凭据被拒（401/403/12153，
  界面提示需重新登录）。
"""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from dataclasses import dataclass

from . import authfile, vault

BASE = "https://www.codebuddy.cn"
REFRESH_PATH = "/v2/plugin/auth/token/refresh"
HTTP_TIMEOUT = 30
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/152.0.0.0 Safari/537.36"
)
MAX_RELATIVE_SECONDS = 10 * 365 * 86400
ENVELOPE_HINT = "凭据是 WorkBuddy 加密信封，无法刷新；请用「添加账号 → 官方扫码登录」登一次该账号"
NO_RT_HINT = "没有 refresh token，无法刷新；请用「添加账号 → 官方扫码登录」登一次该账号"
# 「刷新积分&token」的按需刷新阈值：access token 剩余有效期低于此天数才续期。
# 只为合并按钮服务；独立「刷新 Token」按钮走 refresh_one，不受此阈值约束。
DUE_THRESHOLD_DAYS = 3
# 批量按需刷新时，实际发起刷新的账号之间的间隔（与积分刷新同频，避免撞限流）
PAUSE_BETWEEN = 0.25


@dataclass(frozen=True)
class RefreshResult:
    uid: str
    status: str  # success | transient | rejected | skipped | error
    message: str = ""


def _direct_opener():
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _text(value) -> str:
    return value.strip() if isinstance(value, str) else ""


def _num(value) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return 0
    try:
        return int(float(value))
    except (ValueError, OverflowError):
        return 0


def _expiry(data: dict, key: str, fallback_key: str, now: int) -> int:
    direct = _num(data.get(key) or data.get(fallback_key))
    if direct > 0:
        return direct
    relative = _num(data.get(key.replace("At", "In")))
    if 0 < relative < MAX_RELATIVE_SECONDS:
        return now + relative * 1000
    return 0


def refresh_one(
    uid: str,
    store: vault.Vault | None = None,
    opener=None,
) -> RefreshResult:
    """刷新单个账号。只动 vault，不动官方认证文件。"""
    s = store if store is not None else vault.Vault.load()
    cred = s.get(uid)
    if cred is None:
        return RefreshResult(uid, "error", "凭据库里没有这个账号")
    if cred.source != vault.SOURCE_OAUTH:
        return RefreshResult(uid, "skipped", ENVELOPE_HINT)
    token = _text(cred.auth.get("accessToken"))
    rt = _text(cred.auth.get("refreshToken"))
    if authfile.is_envelope(cred.auth.get("accessToken")):
        return RefreshResult(uid, "skipped", ENVELOPE_HINT)
    if not token or not rt:
        return RefreshResult(uid, "skipped", NO_RT_HINT)

    req = urllib.request.Request(
        f"{BASE}{REFRESH_PATH}", data=b"{}", method="POST"
    )
    for key, value in (
        ("User-Agent", USER_AGENT),
        ("Accept", "application/json"),
        ("Content-Type", "application/json"),
        ("Authorization", f"Bearer {token}"),
        ("X-Refresh-Token", rt),
    ):
        req.add_header(key, value)
    if cred.domain:
        req.add_header("X-Domain", cred.domain)
    if cred.uid:
        req.add_header("X-User-Id", cred.uid)

    try:
        with (opener or _direct_opener()).open(req, timeout=HTTP_TIMEOUT) as resp:
            result = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.HTTPError, urllib.error.URLError, OSError,
            ValueError, UnicodeDecodeError) as exc:
        return RefreshResult(uid, "transient", str(exc))
    if not isinstance(result, dict):
        return RefreshResult(uid, "error", "官方响应不是 JSON 对象")

    code = result.get("code")
    message = _text(result.get("message") or result.get("msg")) or str(code)
    if code not in (0, 200):
        transient = code < 0 or 500 <= (code if isinstance(code, int) else 0) <= 599
        return RefreshResult(uid, "transient" if transient else "rejected", message)

    data = result.get("data") if isinstance(result.get("data"), dict) else {}
    new_at = _text(data.get("accessToken") or data.get("access_token"))
    if not new_at:
        return RefreshResult(uid, "error", "刷新响应缺少 accessToken")

    now = int(time.time() * 1000)
    cred.auth["accessToken"] = new_at
    new_rt = _text(data.get("refreshToken") or data.get("refresh_token"))
    if new_rt:
        cred.auth["refreshToken"] = new_rt
    for field, key, fallback in (
        ("expiresAt", "expiresAt", "expires_at"),
        ("refreshExpiresAt", "refreshExpiresAt", "refresh_expires_at"),
    ):
        value = _expiry(data, key, fallback, now)
        if value:
            cred.auth[field] = value
    cred.auth["lastRefreshTime"] = now
    cred.captured_at = now
    if store is not None:
        try:
            store.save()
        except OSError as exc:
            return RefreshResult(uid, "error", f"已刷新但写库失败：{exc}")
    return RefreshResult(uid, "success")


def refresh_due(
    uids: list[str],
    store: vault.Vault | None = None,
    opener=None,
) -> list[RefreshResult]:
    """批量按需刷新：只对「临近过期」的账号打刷新接口，其余跳过并说明原因。

    判定只看剩余有效期这一个条件（`expiresAt - now < DUE_THRESHOLD_DAYS` 天）：
    有效期充足 -> skipped，不产生任何网络请求；信封 / 非 oauth / 无 refresh
    token / 无到期时间 -> 同样 skipped，各带回原因。真正需要刷的账号之间留
    `PAUSE_BETWEEN` 间隔，避免连着打接口撞服务端的「请求处理中」。

    与 `refresh_one` 的关系：那个是「点一次刷一次」的强制入口，供详情面板的
    独立「刷新 Token」按钮使用；本函数是「刷新积分&token」的限频入口，二者
    共用底层请求与写库逻辑，只在「是否发起请求」这一层分开。
    """
    s = store if store is not None else vault.Vault.load()
    now = int(time.time() * 1000)
    threshold_ms = DUE_THRESHOLD_DAYS * 86400 * 1000
    results: list[RefreshResult] = []
    refreshed = 0
    for uid in uids:
        cred = s.get(uid)
        if cred is None:
            results.append(RefreshResult(uid, "skipped", "凭据库里没有这个账号"))
            continue
        if cred.source != vault.SOURCE_OAUTH:
            results.append(RefreshResult(uid, "skipped", ENVELOPE_HINT))
            continue
        if authfile.is_envelope(cred.auth.get("accessToken")):
            results.append(RefreshResult(uid, "skipped", ENVELOPE_HINT))
            continue
        if not _text(cred.auth.get("refreshToken")):
            results.append(RefreshResult(uid, "skipped", NO_RT_HINT))
            continue
        expires = _num(cred.auth.get("expiresAt"))
        if expires <= 0:
            results.append(RefreshResult(uid, "skipped", "凭据没有到期时间，无法确定是否临近过期"))
            continue
        if expires - now >= threshold_ms:
            days = (expires - now) // 86400000
            results.append(RefreshResult(uid, "skipped", f"登录态有效期充足（剩余约 {days} 天），未刷新"))
            continue
        if refreshed:
            time.sleep(PAUSE_BETWEEN)
        results.append(refresh_one(uid, store=s, opener=opener))
        refreshed += 1
    return results


def selftest_line() -> str:
    return "tokenrefresh: 单账号刷新模块就绪（信封凭据前置短路，只写凭据库）"
