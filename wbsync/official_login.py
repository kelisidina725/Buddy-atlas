"""官方 OAuth 登录 —— 不依赖 WorkBuddy 客户端的账号主路径。

## 定位

「添加账号」抽屉的第一张卡（官方 OAuth 登录）与切换向导的同类入口都调用
`OfficialLoginDialog`：在浏览器打开官方授权页，用户登录后本模块轮询取回
明文凭据（`source=oauth`）并写入本机凭据库，供签到、刷新积分、刷新 Token
与切换账号使用。客户端未安装时也可用 —— 设备头能取到就带上，取不到省略。

## 与参考项目对齐的范围

- 授权接口：`POST /v2/plugin/auth/state` → `GET /v2/plugin/auth/token`
  → `GET /v2/plugin/account`（旧版 `/login/account?state=` 兼容回落）；
- 登录成功后按同 uid 覆盖写入凭据库并清除 `needs_relogin`（对齐参考项目
  `save_collected_account` 的采集覆盖语义）。

## 与客户端对齐的点

客户端 `WorkbuddyAuthStateHeaderProvider` 在申请 state 时会带上本机
设备/渠道头，并在登录页地址里带上设备指纹 nonce；缺了它们服务端签发的
会话可能更短命。本模块在客户端已安装时尽力补齐（取不到就省略）：
- `X-Custom-Channel-Id: unknown`
- `X-Device-Token`：调用客户端自带 Turing SDK 取本机设备 token
- `X-Device-Id-List`：读取客户端落盘的 qimei36 / YYB clickId
- `X-Domain` 与 `X-No-*` 系列头
- 登录页地址追加 `version` 与 `ww_device_nonce`

## 链路（仅在用户主动点击「官方 OAuth 登录」时联网）

    POST https://www.workbuddy.cn/v2/plugin/auth/state?platform=workbuddy
         -> {"state": "...", "authUrl": "..."}
    GET  /v2/plugin/auth/token?state=<state>
         -> {"accessToken", "refreshToken", "domain", "expiresAt",
             "scope", "sessionState", ...}
    GET  /v2/plugin/account   (Bearer + X-Domain)
         -> {"uid", "nickname", ...}

客户端 5.13.2 的 WorkBuddy 产品配置是 `account-scoped-external-link`：
`createSession()` 的返回是 `{auth, account, accounts:[account],
allAccounts:[account]}`，其中 `auth` 是 `/auth/token` 响应原样补上
`lastRefreshTime` / 过期时间；本模块按同一形态产出凭据。

## 边界

- 强制直连：不读环境代理（与参考项目 `.no_proxy()` 对齐）。
- 600 秒登录窗口，超时后 `poll` 返回 timeout。
- 只入凭据库，不自动写官方认证文件；解密信封不属于本模块职责。
- OAuth 拿到的 token 是明文，vault 条目标注 `source="oauth"`。
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import vault

BASE = "https://www.workbuddy.cn"
API_PREFIX = "/v2/plugin"
PLATFORM = "workbuddy"
LOGIN_WINDOW_SECONDS = 600
HTTP_TIMEOUT = 30
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/152.0.0.0 Safari/537.36"
)

# 客户端 WorkbuddyAuthStateHeaderProvider 的常量与默认值（5.13.2）
CUSTOM_CHANNEL_ID = "unknown"
DEFAULT_TURING_CHANNEL_ID = 109144
TURING_PRODUCT_NAME = "WorkBuddy"
TURING_TIMEOUT_MS = 4000
TURING_PROCESS_TIMEOUT = 6.0
DEVICE_TOKEN_CACHE_TTL = 240.0
# 登录页/设备相关头。客户端 account-scoped 登录链路固定带这些 no-* 头。
NO_AUTH_HEADERS = {
    "X-No-Authorization": "true",
    "X-No-User-Id": "true",
    "X-No-Enterprise-Id": "true",
    "X-No-Department-Info": "true",
    "X-No-Tenant-Id": "true",
}
ACCOUNT_NO_AUTH_HEADERS = {
    "X-No-User-Id": "true",
    "X-No-Enterprise-Id": "true",
    "X-No-Department-Info": "true",
    "X-No-Tenant-Id": "true",
}

SOURCE_OAUTH = vault.SOURCE_OAUTH

_DEVICE_TOKEN_CACHE: dict[str, tuple[str, float]] = {}

_TURING_SCRIPT = r"""
const mod = require(process.argv[2]);
(async () => {
  try {
    if (!mod.isSupported()) {
      process.stdout.write(JSON.stringify({ ok: false, error: mod.getLoadError() || "unsupported" }));
      process.exit(0);
    }
    mod.configure(Number(process.argv[3]), process.argv[4], process.argv[5]);
    const token = await mod.fetchDeviceToken({
      usingCachedMessage: true,
      includesOutdatedMessage: true,
      includesDeviceInfo: true,
      timeoutMs: Number(process.argv[6]),
    });
    process.stdout.write(JSON.stringify({ ok: true, token: typeof token === "string" ? token : "" }));
  } catch (e) {
    process.stdout.write(JSON.stringify({ ok: false, error: String((e && e.message) || e) }));
  }
  process.exit(0);
})();
"""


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
    """强制直连，避免环境代理把 workbuddy.cn 的 TLS 掐掉。"""
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _ts(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return 0
    try:
        return int(float(value))
    except (TypeError, ValueError, OverflowError):
        return 0


# ---------------------------------------------------------------- 本机设备信息


def _config_root(root: str | os.PathLike[str] | None = None) -> Path:
    if root is not None:
        return Path(root)
    env = os.environ.get("WORKBUDDY_CONFIG_DIR", "").strip()
    if env:
        return Path(env)
    return Path(os.path.expanduser("~")) / ".workbuddy"


def _resolve_client_exe() -> str:
    """定位已安装的 WorkBuddy 客户端（用于加载其原生 Turing SDK）。"""
    try:
        from . import uistate, winproc

        return winproc.resolve_client_exe(remembered=lambda: uistate.load_client_exe())
    except Exception:  # noqa: BLE001 - 定位失败只是省略设备头
        return ""


def _client_version(root: str | os.PathLike[str] | None = None) -> str:
    """客户端版本（对应客户端 openAuthUrl 里的 version 参数）。"""
    cfg = _config_root(root)
    for name in ("last-launch.json", "startup-seed-version.json"):
        try:
            doc = json.loads((cfg / name).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, ValueError):
            continue
        if not isinstance(doc, dict):
            continue
        version = doc.get("version") or doc.get("appVersion")
        if isinstance(version, str) and version.strip():
            return version.strip()

    exe = _resolve_client_exe()
    if exe:
        parent = Path(exe).parent.name
        if re.fullmatch(r"\d+(?:\.\d+){1,3}", parent):
            return parent
    return ""


def _turing_binding_path(exe: str) -> Path | None:
    if not exe:
        return None
    root = Path(exe).resolve().parent
    candidates = (
        root / "resources" / "app.asar.unpacked" / "native" / "turing-sdk" / "index.cjs",
        root / "app.asar.unpacked" / "native" / "turing-sdk" / "index.cjs",
    )
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def _device_token(root: str | os.PathLike[str] | None = None) -> str:
    """调用客户端自带的 Turing SDK 取本机设备 token；任何失败都返回空串。"""
    exe = _resolve_client_exe()
    binding = _turing_binding_path(exe)
    if binding is None:
        return ""
    version = _client_version(root) or "0.0.0"
    cache_key = f"{binding}|{version}"
    cached = _DEVICE_TOKEN_CACHE.get(cache_key)
    if cached and time.time() - cached[1] < DEVICE_TOKEN_CACHE_TTL:
        return cached[0]

    tmp_path = ""
    try:
        fd, tmp_path = tempfile.mkstemp(prefix="wbsync-turing-", suffix=".cjs")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(_TURING_SCRIPT)
        env = os.environ.copy()
        env["ELECTRON_RUN_AS_NODE"] = "1"
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        proc = subprocess.run(
            [
                exe,
                tmp_path,
                str(binding),
                str(DEFAULT_TURING_CHANNEL_ID),
                TURING_PRODUCT_NAME,
                version,
                str(TURING_TIMEOUT_MS),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=TURING_PROCESS_TIMEOUT,
            creationflags=flags,
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        return ""
    finally:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass

    payload: Any = None
    lines = [line.strip() for line in (proc.stdout or "").splitlines() if line.strip()]
    for line in reversed(lines):
        if line.startswith("{") and line.endswith("}"):
            try:
                payload = json.loads(line)
                break
            except ValueError:
                continue
    if not isinstance(payload, dict) or not payload.get("ok"):
        return ""
    token = payload.get("token")
    if not isinstance(token, str) or not token.strip():
        return ""
    token = token.strip()
    _DEVICE_TOKEN_CACHE[cache_key] = (token, time.time())
    return token


def _qimei36(root: str | os.PathLike[str] | None = None) -> str:
    env = os.environ.get("CODEBUDDY_QIMEI36", "").strip()
    if env:
        return env
    try:
        doc = json.loads((_config_root(root) / "qimei-cache.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, ValueError):
        return ""
    if isinstance(doc, dict):
        value = doc.get("qimei36")
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _yyb_click_id() -> str:
    return os.environ.get("CODEBUDDY_YYB_CLICK_ID", "").strip()


def _device_id_list(root: str | os.PathLike[str] | None = None) -> str:
    """组装 X-Device-Id-List；没有可用标识时返回空串（客户端此时省略该头）。"""
    qimei = _qimei36(root)
    click_id = _yyb_click_id()
    payload: dict[str, str] = {}
    if qimei:
        payload["qimei36"] = qimei
    if click_id:
        payload["clickId"] = click_id
        payload["mediaCode"] = "yyb"
    if not payload:
        return ""
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def _login_device_nonce(root: str | os.PathLike[str] | None = None) -> str:
    try:
        return (_config_root(root) / "login-device-nonce").read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _auth_state_headers(
    base: str, root: str | os.PathLike[str] | None = None
) -> dict[str, str]:
    """对齐 WorkbuddyAuthStateHeaderProvider.provide() + fetchAuthState 固定头。"""
    headers: dict[str, str] = {"X-Custom-Channel-Id": CUSTOM_CHANNEL_ID}
    device_token = _device_token(root)
    if device_token:
        headers["X-Device-Token"] = device_token
    device_ids = _device_id_list(root)
    if device_ids:
        headers["X-Device-Id-List"] = device_ids
    authority = urllib.parse.urlsplit(base).netloc
    if authority:
        headers["X-Domain"] = authority
    headers.update(NO_AUTH_HEADERS)
    return headers


def _decorate_auth_url(
    auth_url: str,
    version: str = "",
    device_nonce: str = "",
) -> str:
    """按客户端 openAuthUrl 给登录页追加 version / ww_device_nonce。"""
    parts = urllib.parse.urlsplit(auth_url)
    pairs = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
    if version:
        pairs.append(("version", version))
    if device_nonce:
        pairs = [(k, v) for k, v in pairs if k != "ww_device_nonce"]
        pairs.append(("ww_device_nonce", device_nonce))
    return urllib.parse.urlunsplit(
        (parts.scheme, parts.netloc, parts.path, urllib.parse.urlencode(pairs), parts.fragment)
    )


# ---------------------------------------------------------------- 凭据组装


def _build_credential(token_data: dict, account_data: dict, domain: str) -> dict | None:
    """把官方响应拼成 vault 条目；uid 拿不到就返回 None（不能入库）。"""
    if not isinstance(account_data, dict):
        account_data = {}
    uid = str(account_data.get("uid") or account_data.get("id") or "").strip()
    token = str(token_data.get("accessToken") or token_data.get("access_token") or "").strip()
    if not uid or not token:
        return None

    now = int(time.time() * 1000)

    # 客户端把 /auth/token 的 data 整块保留为 auth，只额外补时间戳与过期时间。
    # 这样 scope / sessionState 等字段不会在软件登录路径里被丢掉。
    auth = dict(token_data)
    auth["accessToken"] = token
    if not auth.get("refreshToken"):
        refresh_token = token_data.get("refresh_token")
        if refresh_token:
            auth["refreshToken"] = str(refresh_token)
    if not auth.get("tokenType"):
        auth["tokenType"] = str(token_data.get("token_type") or "Bearer")

    expires_at = _ts(auth.get("expiresAt") or auth.get("expires_at"))
    expires_in = _ts(auth.get("expiresIn") or auth.get("expires_in"))
    if not expires_at and expires_in:
        expires_at = now + expires_in * 1000
    if expires_at:
        auth["expiresAt"] = expires_at
    if expires_in and "expiresIn" not in auth:
        auth["expiresIn"] = expires_in

    refresh_at = _ts(auth.get("refreshExpiresAt") or auth.get("refresh_expires_at"))
    refresh_in = _ts(auth.get("refreshExpiresIn") or auth.get("refresh_expires_in"))
    if not refresh_at and refresh_in:
        refresh_at = now + refresh_in * 1000
    if refresh_at:
        auth["refreshExpiresAt"] = refresh_at
    if refresh_in and "refreshExpiresIn" not in auth:
        auth["refreshExpiresIn"] = refresh_in

    auth["lastRefreshTime"] = now
    resolved_domain = str(auth.get("domain") or domain or "").strip()
    if resolved_domain:
        auth["domain"] = resolved_domain

    account = dict(account_data)
    account["uid"] = uid
    avatar = account.get("avatarUrl") or account.get("avatar_url")
    if isinstance(avatar, str) and avatar.strip():
        account["avatarUrl"] = avatar.strip()

    nickname = account.get("nickname")
    return {
        "uid": uid,
        "nickname": nickname.strip() if isinstance(nickname, str) else "",
        "domain": resolved_domain,
        "account": account,
        # 客户端 account-scoped 的 toSessionAccountLists() 即 {accounts:[e], allAccounts:[e]}
        "accounts": [dict(account)],
        "allAccounts": [dict(account)],
        "auth": auth,
        "capturedAt": now,
        "source": SOURCE_OAUTH,
    }


class OfficialLogin:
    """可注入 opener 的登录客户端，便于离线 mock 测试。"""

    def __init__(
        self,
        opener=None,
        base: str = BASE,
        window: int = LOGIN_WINDOW_SECONDS,
        config_root: str | os.PathLike[str] | None = None,
    ):
        self._opener = opener or _direct_opener()
        self._base = base.rstrip("/")
        self._window = window
        self._config_root = config_root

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
        headers = _auth_state_headers(self._base, self._config_root)
        resp = self._json(url, method="POST", body={}, headers=headers)
        data = resp.get("data") if isinstance(resp.get("data"), dict) else {}
        state = str(data.get("state") or "").strip()
        if not state:
            snippet = json.dumps(resp, ensure_ascii=False)[:200]
            raise RuntimeError(f"官方未返回 state：{snippet}")
        auth_url = (
            data.get("authUrl") or data.get("auth_url") or data.get("url")
            or f"{self._base}/login?state={urllib.parse.quote(state)}"
        )
        auth_url = _decorate_auth_url(
            str(auth_url),
            version=_client_version(self._config_root),
            device_nonce=_login_device_nonce(self._config_root),
        )
        return LoginSession(
            login_id=f"wb_{time.time_ns()}",
            state=state,
            auth_url=auth_url,
            expires_at=time.time() + self._window,
        )

    def _fetch_account(self, token: str, state: str, domain: str) -> dict:
        headers = {"Authorization": f"Bearer {token}"}
        domain_header = domain or urllib.parse.urlsplit(self._base).netloc
        if domain_header:
            headers["X-Domain"] = domain_header
        headers.update(ACCOUNT_NO_AUTH_HEADERS)

        # 5.13.2 的 account-scoped 提供者：GET /v2/plugin/account（不再带 state）
        url = f"{self._base}{API_PREFIX}/account"
        resp = self._json(url, headers=headers)
        data = resp.get("data")
        if isinstance(data, dict) and (data.get("uid") or data.get("id")):
            return data

        # 兼容旧版 external-link 流程的 /login/account?state=...
        legacy_url = (
            f"{self._base}{API_PREFIX}/login/account?state={urllib.parse.quote(state)}"
        )
        legacy_resp = self._json(legacy_url, headers=headers)
        legacy_data = legacy_resp.get("data")
        return legacy_data if isinstance(legacy_data, dict) else {}

    def poll(self, session: LoginSession) -> PollResult:
        """轮询一次。未登录返回 pending；拿到 token 后补拉账号信息并入凭据。"""
        if session.expired:
            return PollResult(status="timeout", error="登录超时，请重新发起")

        url = f"{self._base}{API_PREFIX}/auth/token?state={urllib.parse.quote(session.state)}"
        resp = self._json(url, headers=dict(NO_AUTH_HEADERS))
        code = resp.get("code")
        if code not in (0, 200):
            return PollResult(status="pending")

        data = resp.get("data") if isinstance(resp.get("data"), dict) else {}
        token = str(data.get("accessToken") or data.get("access_token") or "").strip()
        if not token:
            return PollResult(status="pending")

        domain = str(data.get("domain") or "").strip()
        acc_data = self._fetch_account(token, session.state, domain)
        credential = _build_credential(data, acc_data, domain)
        if credential is None:
            return PollResult(status="error", error="官方未返回账号 uid，凭据未入库")
        return PollResult(status="success", credential=credential)


def selftest_line() -> str:
    return (
        "official_login: 官方 OAuth 登录就绪（浏览器授权 → 轮询取回 → 写入凭据库；"
        "不依赖客户端运行）"
    )
