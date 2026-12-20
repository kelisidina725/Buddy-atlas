"""单账号刷新 token —— 参照 qoder-trae-workbuddy-switch 的 token / refresh 实现。

    POST https://www.workbuddy.cn/v2/plugin/auth/token/refresh
    Headers: Authorization: Bearer <明文 access_token>, X-User-Id,
             X-Domain, X-Refresh-Token: <明文 refresh_token>,
             X-Auth-Refresh-Source: plugin
    Body: {}

## 链路（对齐参考项目 refresh.rs + at_rest.rs）

1. **先解锁再判空**：凭据库里的 token 可能是 WorkBuddy 加密信封；先调用
   `atreast` 解锁成明文（需要本机装有客户端，取钥匙有缓存），解不开才按信封
   短路并说明原因。
2. **先回捕本机客户端最新一代**：同 uid 的认证文件如果已被客户端刷新 / 轮换
   （到期更晚或刷新时间更新），直接把新 token 合并进凭据库并跳过本次网络
   请求 —— 避免拿已作废的旧 refresh token 去刷，触发服务端 reuse detection
   吊销整族会话。
3. 没有再走官方刷新接口；成功写回 vault 的 accessToken / refreshToken /
   expiresAt / refreshExpiresAt / lastRefreshTime / refreshedAt 并清掉
   needs_relogin；凭据被拒（401/403/12153）落 needs_relogin，切换前会被拦；
   网络 / 5xx 只算暂时失败，不动凭据状态。
4. 只动 vault，不写官方认证文件、不写第三方账号库。

## 边界

- 同一时刻界面只允许一个联网任务；模块内仍带最小间隔防护（批量时 PAUSE_BETWEEN）。
- 强制直连：不读环境代理（与参考项目 `.no_proxy()` 对齐）。
"""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from dataclasses import dataclass

from . import applog, atreast, authfile, guard, vault

BASE = "https://www.workbuddy.cn"
REFRESH_PATH = "/v2/plugin/auth/token/refresh"
HTTP_TIMEOUT = 30
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/152.0.0.0 Safari/537.36"
)
MAX_RELATIVE_SECONDS = 10 * 365 * 86400
ENVELOPE_HINT = (
    "凭据是 WorkBuddy 加密信封且软件内无法解锁（需要本机已安装 WorkBuddy 客户端）；"
    "请直接在 WorkBuddy 客户端内确认登录（失效时重新扫码）"
)
NO_RT_HINT = "没有 refresh token，无法刷新；请直接在 WorkBuddy 客户端内重新扫码登录该账号"
STALE_HINT = (
    "客户端已更新这个账号的登录态，凭据库里的旧凭据已失效，已拒绝刷新；"
    "请重启本工具自动采集客户端最新登录态，或直接在 WorkBuddy 客户端内重新扫码登录"
)
# 凭据被服务端拒绝（HTTP 401/403 或业务码 401/403/12153）。这类失败不是网络抖动，
# 重试没用，必须重新登录。给 C 端一句能直接照做的话，而不是暴露英文原始错误。
AUTH_REJECTED_HINT = (
    "这个账号的登录已失效，官方不再认可它的凭据（可能已在别处重新登录）；"
    "请直接在 WorkBuddy 客户端内重新扫码登录该账号"
)
# 「刷新积分&token」的按需刷新阈值：access token 剩余有效期低于此天数才续期。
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


def now_ms() -> int:
    return int(time.time() * 1000)


# ---------------------------------------------------------------- 刷新前置保护


def _client_running() -> bool:
    """客户端是否在运行（独立成函数便于离线测试注入）。"""
    return guard.is_client_running()


def _same_token_value(a, b) -> bool:
    """比较 refreshToken：明文按字符串，信封按 JSON 内容（键序无关）。"""
    if isinstance(a, str) and isinstance(b, str):
        return a.strip() == b.strip()
    try:
        return json.dumps(a, sort_keys=True, ensure_ascii=False) == json.dumps(
            b, sort_keys=True, ensure_ascii=False
        )
    except (TypeError, ValueError):
        return a == b


def _stale_with_client(cred: vault.Credential) -> tuple[bool, str]:
    """当前认证文件里的同 UID 凭据是否已比 vault 里的更新。

    只在确实能证明客户端更「新」时返回 True：
    - 认证文件 `lastRefreshTime` 更大；
    - 或时间相同（含都缺失）但 refreshToken 已变 / 客户端已写成信封态。

    vault 自己刷新过（`lastRefreshTime` 更大）时认证文件是旧的，不应误判 stale。
    """
    if not cred.uid:
        return False, ""
    try:
        rec = authfile.current_record()
    except Exception:  # noqa: BLE001 - 读不到认证文件就不拦刷新
        return False, ""
    if not isinstance(rec, dict) or str(rec.get("uid") or "") != cred.uid:
        return False, ""
    file_auth = rec.get("auth") if isinstance(rec.get("auth"), dict) else {}
    if not file_auth:
        return False, ""

    file_at = _num(file_auth.get("lastRefreshTime"))
    vault_at = _num(cred.auth.get("lastRefreshTime"))
    if file_at > vault_at:
        return True, "client_last_refresh_newer"
    if file_at < vault_at:
        return False, ""

    file_rt = file_auth.get("refreshToken")
    vault_rt = cred.auth.get("refreshToken")
    if not _same_token_value(file_rt, vault_rt):
        return True, "client_refresh_token_rotated"
    file_envelope = authfile.is_envelope(file_auth.get("accessToken")) or authfile.is_envelope(file_rt)
    vault_envelope = authfile.is_envelope(cred.auth.get("accessToken")) or authfile.is_envelope(vault_rt)
    if file_envelope and not vault_envelope:
        return True, "client_auth_enveloped"
    return False, ""


def _reconcile_from_client(cred: vault.Credential) -> tuple[vault.Credential, bool]:
    """回捕本机客户端认证文件里同 uid 的更新一代凭据（对齐参考项目）。

    客户端运行时会自己刷新并轮换 refresh token；若文件里这一代到期更晚（或
    刷新时间更新且令牌确实变了），直接合并进 vault，本次不再打网络刷新。
    返回 `(cred, 是否回捕更新)`。
    """
    if not cred.uid:
        return cred, False
    try:
        rec = authfile.current_record()
    except Exception:  # noqa: BLE001 - 读不到认证文件就不回捕
        return cred, False
    if not isinstance(rec, dict) or str(rec.get("uid") or "") != cred.uid:
        return cred, False
    raw_auth = rec.get("auth") if isinstance(rec.get("auth"), dict) else {}
    if not raw_auth:
        return cred, False
    file_auth, err = atreast.unlock_auth(raw_auth)
    if err:
        return cred, False
    cand_at = _text(file_auth.get("accessToken"))
    if not cand_at:
        return cred, False
    cand_rt = _text(file_auth.get("refreshToken"))
    cand_exp = _num(file_auth.get("expiresAt"))
    vault_exp = cred.expires_at()
    file_at = _num(file_auth.get("lastRefreshTime"))
    vault_at = _num(cred.auth.get("lastRefreshTime"))
    same_tokens = (
        cand_at == _text(cred.auth.get("accessToken"))
        and (not cand_rt or cand_rt == _text(cred.auth.get("refreshToken")))
    )
    if same_tokens:
        return cred, False
    newer_expiry = cand_exp > 0 and cand_exp > vault_exp + 1000
    newer_refresh = file_at > vault_at or (not vault_exp and cand_exp > 0)
    if not (newer_expiry or newer_refresh):
        return cred, False

    auth = dict(cred.auth)
    auth["accessToken"] = cand_at
    if cand_rt:
        auth["refreshToken"] = cand_rt
    if cand_exp > 0:
        auth["expiresAt"] = cand_exp
    cand_rt_exp = _num(file_auth.get("refreshExpiresAt"))
    if cand_rt_exp > 0:
        auth["refreshExpiresAt"] = cand_rt_exp
    auth["lastRefreshTime"] = file_at or now_ms()
    updated = vault.Credential(
        uid=cred.uid,
        nickname=cred.nickname,
        domain=cred.domain,
        account=dict(cred.account),
        auth=auth,
        accounts=list(cred.accounts),
        all_accounts=list(cred.all_accounts),
        captured_at=cred.captured_at,
        source=cred.source,
        needs_relogin=False,
        needs_relogin_reason="",
        refreshed_at=now_ms(),
    )
    return updated, True


# ---------------------------------------------------------------- 操作日志


def _uid_tag(uid: str) -> str:
    """日志里只留 uid 前 8 位，绝不写 token / refreshToken。"""
    return (uid or "")[:8] or "unknown"


def _log_result(
    source: str,
    uid: str,
    result: RefreshResult,
    *,
    client_running: bool | None = None,
    precheck: str = "",
    http_status: str = "",
    biz_code: str = "",
) -> None:
    label = {"manual": "手动按钮", "batch": "批量刷新积分附带"}.get(
        source, source or "未知"
    )
    bits = [f"tokenrefresh 来源={label}", f"uid={_uid_tag(uid)}"]
    if client_running is not None:
        bits.append(f"client_running={'true' if client_running else 'false'}")
    if precheck:
        bits.append(f"precheck={precheck}")
    if http_status:
        bits.append(f"http={http_status}")
    if biz_code:
        bits.append(f"biz_code={biz_code}")
    bits.append(f"result={result.status}")
    if result.message:
        bits.append("detail=" + str(result.message).replace("\r", " ").replace("\n", " ")[:160])
    # applog.write 自身写不进去会静默，不会给刷新主流程添异常分支
    applog.write("INFO", " ".join(bits))


def refresh_one(
    uid: str,
    store: vault.Vault | None = None,
    opener=None,
    *,
    source: str = "manual",
) -> RefreshResult:
    """刷新单个账号。只动 vault，不动官方认证文件。"""
    s = store if store is not None else vault.Vault.load()
    cred = s.get(uid)
    if cred is None:
        result = RefreshResult(uid, "error", "凭据库里没有这个账号")
        _log_result(source, uid, result, precheck="no_credential")
        return result
    client_running = _client_running()
    dirty = False

    def persist() -> str:
        try:
            s.save()
            return ""
        except OSError as exc:
            return str(exc)

    def finish(
        result: RefreshResult,
        *,
        precheck: str = "",
        http_status: str = "",
        biz_code: str = "",
        save: bool = False,
    ) -> RefreshResult:
        if save and (dirty or result.status in ("success", "rejected")):
            err = persist()
            if err and result.status == "success":
                result = RefreshResult(uid, "error", f"已刷新但写库失败：{err}")
        _log_result(
            source,
            uid,
            result,
            client_running=client_running,
            precheck=precheck,
            http_status=http_status,
            biz_code=biz_code,
        )
        return result

    # ---- 1. 解锁加密信封（只解锁，不改来源；成功与否都继续判定）
    unlocked, unlock_err = vault.unlock_credential(cred)
    if unlocked is not cred:
        cred = unlocked
        s.entries[uid] = cred
        dirty = True

    # ---- 2. 回捕客户端更新一代（有更新就不发刷新请求，避免复用旧 RT）
    reconciled, adopted = _reconcile_from_client(cred)
    if adopted:
        s.entries[uid] = reconciled
        dirty = True
        return finish(
            RefreshResult(uid, "success", "已从客户端回捕更新的登录态（未发刷新请求）"),
            precheck="client_newer",
            save=True,
        )

    # ---- 3. 仍是信封 / 已标记失效 / 缺 RT，逐类短路
    if authfile.is_envelope(cred.auth.get("accessToken")) or authfile.is_envelope(
        cred.auth.get("refreshToken")
    ):
        hint = ENVELOPE_HINT
        if unlock_err:
            hint += f"（解锁失败：{unlock_err}）"
        return finish(RefreshResult(uid, "skipped", hint), precheck="envelope", save=True)
    if cred.needs_relogin:
        return finish(
            RefreshResult(uid, "rejected", AUTH_REJECTED_HINT),
            precheck="needs_relogin",
            save=True,
        )
    token = _text(cred.auth.get("accessToken"))
    rt = _text(cred.auth.get("refreshToken"))
    if not token or not rt:
        return finish(RefreshResult(uid, "skipped", NO_RT_HINT), precheck="missing_token", save=True)
    stale, why = _stale_with_client(cred)
    if stale:
        return finish(
            RefreshResult(uid, "skipped", STALE_HINT),
            precheck=f"stale:{why}",
            save=True,
        )

    req = urllib.request.Request(
        f"{BASE}{REFRESH_PATH}", data=b"{}", method="POST"
    )
    headers = [
        ("User-Agent", USER_AGENT),
        ("Accept", "application/json"),
        ("Content-Type", "application/json"),
        ("Authorization", f"Bearer {token}"),
        ("X-Refresh-Token", rt),
        ("X-Auth-Refresh-Source", "plugin"),
    ]
    domain = cred.domain or _text(cred.auth.get("domain"))
    if domain:
        headers.append(("X-Domain", domain))
    if cred.uid:
        headers.append(("X-User-Id", cred.uid))
    ent = _text(cred.account.get("enterpriseId")) if isinstance(cred.account, dict) else ""
    if ent:
        headers.append(("X-Enterprise-Id", ent))
        headers.append(("X-Tenant-Id", ent))
    for key, value in headers:
        req.add_header(key, value)

    http_status = ""
    try:
        with (opener or _direct_opener()).open(req, timeout=HTTP_TIMEOUT) as resp:
            try:
                http_status = str(resp.getcode() or "") if hasattr(resp, "getcode") else ""
            except Exception:  # noqa: BLE001 - 仅日志用，取不到不影响
                http_status = ""
            result = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        # HTTPError 是 URLError 的子类，必须单独先捕获。401/403 是凭据被拒，
        # 不是网络抖动 —— 归 rejected 并给可照做的提示，其余 HTTP 错误仍按临时故障。
        if exc.code in (401, 403):
            cred.needs_relogin = True
            cred.needs_relogin_reason = f"HTTP {exc.code}"
            dirty = True
            return finish(
                RefreshResult(uid, "rejected", AUTH_REJECTED_HINT),
                precheck="ok",
                http_status=str(exc.code),
                save=True,
            )
        return finish(
            RefreshResult(uid, "transient", f"服务返回 HTTP {exc.code}，请稍后重试"),
            precheck="ok",
            http_status=str(exc.code),
            save=True,
        )
    except (urllib.error.URLError, OSError, ValueError, UnicodeDecodeError) as exc:
        return finish(
            RefreshResult(uid, "transient", str(exc)),
            precheck="ok",
            http_status=http_status,
            save=True,
        )
    if not isinstance(result, dict):
        return finish(
            RefreshResult(uid, "error", "官方响应不是 JSON 对象"),
            precheck="ok",
            http_status=http_status,
            save=True,
        )

    code = result.get("code")
    biz_code = str(code) if code is not None else ""
    message = _text(result.get("message") or result.get("msg")) or str(code)
    if code not in (0, 200):
        # 业务码里的凭据拒绝同样给可照做的提示，别把英文原文或裸数字丢给 C 端。
        if code in (401, 403, 12153):
            cred.needs_relogin = True
            cred.needs_relogin_reason = f"code={code}"
            dirty = True
            return finish(
                RefreshResult(uid, "rejected", AUTH_REJECTED_HINT),
                precheck="ok",
                http_status=http_status,
                biz_code=biz_code,
                save=True,
            )
        transient = code < 0 or 500 <= (code if isinstance(code, int) else 0) <= 599
        return finish(
            RefreshResult(uid, "transient" if transient else "rejected", message),
            precheck="ok",
            http_status=http_status,
            biz_code=biz_code,
            save=True,
        )

    data = result.get("data") if isinstance(result.get("data"), dict) else {}
    new_at = _text(data.get("accessToken") or data.get("access_token"))
    if not new_at:
        return finish(
            RefreshResult(uid, "error", "刷新响应缺少 accessToken"),
            precheck="ok",
            http_status=http_status,
            biz_code=biz_code,
            save=True,
        )

    now = now_ms()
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
    cred.refreshed_at = now
    cred.needs_relogin = False
    cred.needs_relogin_reason = ""
    dirty = True
    return finish(
        RefreshResult(uid, "success"),
        precheck="ok",
        http_status=http_status,
        biz_code=biz_code,
        save=True,
    )


def refresh_due(
    uids: list[str],
    store: vault.Vault | None = None,
    opener=None,
) -> list[RefreshResult]:
    """批量按需刷新：只对「临近过期」的账号打刷新接口，其余跳过并说明原因。

    判定只看剩余有效期这一个条件（`expiresAt - now < DUE_THRESHOLD_DAYS` 天）：
    有效期充足 -> skipped，不产生任何网络请求；缺 refresh token / 无到期时间
    -> 同样 skipped，各带回原因。真正需要刷的账号之间留 `PAUSE_BETWEEN`
    间隔，避免连着打接口撞服务端的「请求处理中」。

    与 `refresh_one` 的关系：那个是「点一次刷一次」的强制入口；本函数是
    「刷新积分&token」的限频入口，二者共用底层解锁 / 回捕 / 请求 / 写库逻辑。
    """
    s = store if store is not None else vault.Vault.load()
    now = now_ms()
    threshold_ms = DUE_THRESHOLD_DAYS * 86400 * 1000
    results: list[RefreshResult] = []
    refreshed = 0
    client_running = _client_running()

    def skip(uid: str, reason: str, precheck: str) -> RefreshResult:
        result = RefreshResult(uid, "skipped", reason)
        _log_result(
            "batch",
            uid,
            result,
            client_running=client_running,
            precheck=precheck,
        )
        return result

    for uid in uids:
        cred = s.get(uid)
        if cred is None:
            results.append(skip(uid, "凭据库里没有这个账号", "no_credential"))
            continue
        if not _text(cred.auth.get("refreshToken")) and not authfile.is_envelope(
            cred.auth.get("refreshToken")
        ):
            results.append(skip(uid, NO_RT_HINT, "missing_refresh_token"))
            continue
        expires = cred.expires_at()
        if expires <= 0:
            results.append(skip(uid, "凭据没有到期时间，无法确定是否临近过期", "no_expiry"))
            continue
        if expires - now >= threshold_ms:
            days = (expires - now) // 86400000
            results.append(skip(uid, f"登录态有效期充足（剩余约 {days} 天），未刷新", "not_due"))
            continue
        # 真正要刷时由 refresh_one 统一做解锁 / 回捕 / 失效短路并记日志
        if refreshed:
            time.sleep(PAUSE_BETWEEN)
        results.append(refresh_one(uid, store=s, opener=opener, source="batch"))
        refreshed += 1
    return results


def selftest_line() -> str:
    return "tokenrefresh: 刷新模块就绪（信封解锁 / 客户端回捕 / 失效标记 / 只写凭据库）"
