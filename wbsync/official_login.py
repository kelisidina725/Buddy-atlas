"""官方扫码登录 —— 复刻 qoder-trae-workbuddy-switch 的 oauth.rs。

## 链路（仅在用户主动点击「官方登录」时联网）

    POST https://www.codebuddy.cn/v2/plugin/auth/state?platform=workbuddy
         -> {"state": "...", "authUrl": "..."}
    GET  /v2/plugin/auth/token?state=<state>
         -> {"accessToken", "refreshToken", "domain", "expiresAt", ...}
    GET  /v2/plugin/login/account?state=<state>   (Bearer + X-Domain)
         -> {"uid", "nickname", ...}

## 边界

- 强制直连：不读环境代理（与参考项目 `.no_proxy()` 对齐）。
- 600 秒登录窗口，超时后 `poll` 返回 timeout。
- 只入 vault，不自动写官方认证文件；解密信封不属于本模块职责。
- OAuth 拿到的 token 是明文，vault 条目标注 `source="oauth"`。
"""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any

from . import vault

BASE = "https://www.codebuddy.cn"
API_PREFIX = "/v2/plugin"
PLATFORM = "workbuddy"
LOGIN_WINDOW_SECONDS = 600
HTTP_TIMEOUT = 30
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/152.0.0.0 Safari/537.36"
)

SOURCE_OAUTH = vault.SOURCE_OAUTH


@dataclass
class LoginSession:
    """一次登录请求。状态由 UI 持有，不做模块级全局表。"""

    login_id: str
    state: str
    auth_url: str
    expires_at: float

    @property
    def expired(self) -> bool:
        return time.time() > self.expires_at


@dataclass
class PollResult:
    status: str  # pending | success | timeout | error
    credential: dict | None = None
    error: str = ""

    @property
    def done(self) -> bool:
        return self.status != "pending"


def _direct_opener():
    """强制直连，避免环境代理把 codebuddy.cn 的 TLS 掐掉。"""
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _ts(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return 0
    try:
        return int(float(value))
    except (TypeError, ValueError, OverflowError):
        return 0


def _build_credential(token_data: dict, account_data: dict, domain: str) -> dict | None:
    """把官方响应拼成 vault 条目；uid 拿不到就返回 None（不能入库）。"""
    uid = str(account_data.get("uid") or account_data.get("id") or "").strip()
    token = str(token_data.get("accessToken") or token_data.get("access_token") or "").strip()
    if not uid or not token:
        return None

    now = int(time.time() * 1000)
    expires_at = _ts(token_data.get("expiresAt") or token_data.get("expires_at"))
    expires_in = _ts(token_data.get("expiresIn") or token_data.get("expires_in"))
    if not expires_at and expires_in:
        expires_at = now + expires_in * 1000
    refresh_at = _ts(
        token_data.get("refreshExpiresAt") or token_data.get("refresh_expires_at")
    )
    refresh_in = _ts(token_data.get("refreshExpiresIn") or token_data.get("refresh_expires_in"))
    if not refresh_at and refresh_in:
        refresh_at = now + refresh_in * 1000

    account = dict(account_data)
    account.setdefault("uid", uid)
    return {
        "uid": uid,
        "nickname": str(account_data.get("nickname") or "").strip(),
        "domain": domain,
        "account": account,
        "auth": {
            "accessToken": token,
            "refreshToken": str(
                token_data.get("refreshToken") or token_data.get("refresh_token") or ""
            ),
            "tokenType": str(
                token_data.get("tokenType") or token_data.get("token_type") or "Bearer"
            ),
            "domain": domain,
            "expiresAt": expires_at,
            "expiresIn": expires_in,
            "refreshExpiresAt": refresh_at,
            "refreshExpiresIn": refresh_in,
            "lastRefreshTime": now,
        },
        "capturedAt": now,
        "source": SOURCE_OAUTH,
    }


class OfficialLogin:
    """可注入 opener 的登录客户端，便于离线 mock 测试。"""

    def __init__(self, opener=None, base: str = BASE, window: int = LOGIN_WINDOW_SECONDS):
        self._opener = opener or _direct_opener()
        self._base = base.rstrip("/")
        self._window = window

    def _json(self, url: str, method: str = "GET", body: dict | None = None,
              headers: dict | None = None) -> dict:
        raw = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(url, data=raw, method=method)
        req.add_header("User-Agent", USER_AGENT)
        req.add_header("Accept", "application/json")
        if raw is not None:
            req.add_header("Content-Type", "application/json")
        for key, value in (headers or {}).items():
            req.add_header(key, value)
        try:
            with self._opener.open(req, timeout=HTTP_TIMEOUT) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except (urllib.error.HTTPError, urllib.error.URLError, OSError,
                ValueError, UnicodeDecodeError) as exc:
            return {"code": -1, "message": str(exc)}
        return data if isinstance(data, dict) else {"code": -1, "message": "响应不是 JSON 对象"}

    def start(self) -> LoginSession:
        """向官方申请 state 与登录页地址。失败抛 RuntimeError（不返回半截会话）。"""
        url = f"{self._base}{API_PREFIX}/auth/state?platform={PLATFORM}"
        resp = self._json(url, method="POST", body={})
        data = resp.get("data") if isinstance(resp.get("data"), dict) else {}
        state = str(data.get("state") or "").strip()
        if not state:
            snippet = json.dumps(resp, ensure_ascii=False)[:200]
            raise RuntimeError(f"官方未返回 state：{snippet}")
        auth_url = (
            data.get("authUrl") or data.get("auth_url") or data.get("url")
            or f"{self._base}/login?state={urllib.parse.quote(state)}"
        )
        return LoginSession(
            login_id=f"wb_{time.time_ns()}",
            state=state,
            auth_url=str(auth_url),
            expires_at=time.time() + self._window,
        )

    def poll(self, session: LoginSession) -> PollResult:
        """轮询一次。未登录返回 pending；拿到 token 后补拉账号信息并入凭据。"""
        if session.expired:
            return PollResult(status="timeout", error="登录超时，请重新发起")

        url = f"{self._base}{API_PREFIX}/auth/token?state={urllib.parse.quote(session.state)}"
        resp = self._json(url)
        code = resp.get("code")
        if code not in (0, 200):
            return PollResult(status="pending")

        data = resp.get("data") if isinstance(resp.get("data"), dict) else {}
        token = str(data.get("accessToken") or data.get("access_token") or "").strip()
        if not token:
            return PollResult(status="pending")

        domain = str(data.get("domain") or "").strip()
        acc_url = f"{self._base}{API_PREFIX}/login/account?state={urllib.parse.quote(session.state)}"
        headers = {"Authorization": f"Bearer {token}"}
        if domain:
            headers["X-Domain"] = domain
        acc_resp = self._json(acc_url, headers=headers)
        acc_data = (
            acc_resp.get("data") if isinstance(acc_resp.get("data"), dict) else {}
        )
        credential = _build_credential(data, acc_data, domain)
        if credential is None:
            return PollResult(status="error", error="官方未返回账号 uid，凭据未入库")
        return PollResult(status="success", credential=credential)


def selftest_line() -> str:
    return "official_login: 官方扫码登录模块就绪（仅主动登录时联网，强制直连）"
