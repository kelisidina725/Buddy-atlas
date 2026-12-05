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


def selftest_line() -> str:
    return "tokenrefresh: 单账号刷新模块就绪（信封凭据前置短路，只写凭据库）"
