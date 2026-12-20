"""官方认证文件 `workbuddy-desktop.info` 的定位与读写 —— 账号切换的唯一落点。

## 登录态到底存在哪

    Windows  %LOCALAPPDATA%\\CodeBuddyExtension\\Data\\Public\\auth\\workbuddy-desktop.info
    macOS    ~/Library/Application Support/CodeBuddyExtension/Data/Public/auth/...

它**不在** `~/.workbuddy` 里。这是本模块存在的理由：早期只在数据目录里翻，
于是得出「客户端登录态不可改、切换账号必须重新登录」的错误结论 —— 而文件
一直摆在那里，明文 JSON、四个顶层键：

    {"account": {...}, "auth": {...}, "accounts": [...], "allAccounts": [...]}

`account.uid` 就是当前登录账号；`auth.accessToken/refreshToken` 就是它的凭据。
把另一份 `{account, auth}` 写进去，客户端下次启动就是那个账号 —— 切换不需要
联网、不需要重新扫码。前提是**你事先存下了那个账号的这一对区块**（见 vault.py）。

## 加密信封：原样搬运；需要明文时由 atreast 解锁

WorkBuddy 5.6 起，`nickname` / `phoneNumber` / `accessToken` / `refreshToken`
被存成字段级信封：

    {"$wbEncrypted": 1, "envelope": "<base64(suite|keyId|nonce|tag|ciphertext)>"}

本模块写入时**原样搬运**：信封写回信封、明文写回明文。信封是本机同一把钥匙
封的，客户端自己解得开；明文它也照收（字段解码器是
`isEncryptedFieldWrapper(v) ? 解密 : 当作明文`，下次写回自己重新封装）。
签到 / 刷新积分 / 刷新 Token 需要明文 Bearer 时，由 `atreast` 在本机调用
客户端原生模块取密钥解锁（不联网），见 `atreast.py`。

因此切换不再挑来源：客户端采集的信封、官方登录或外部导入的明文都可写回；
只有缺少 token 或刷新已被服务端拒绝（`needs_relogin`）才会被切换层拦住。

## 写入的三道保险

1. **写前备份**：整份文件复制到 `wbsync-backup/<stamp>-auth/`；
2. **原子写**：临时文件 + `os.replace`，中途失败原文件不动；
3. **写后按值校验**：重新解析，逐项比对 `account.uid` 与 `auth.accessToken`，
   并清掉客户端登出标记 `<文件名>.logged-out`。

   第 3 条特别强调**按值**：token 可能是字符串、也可能是信封对象。若用
   `str(v or "")` 取，两种形态都被折成 `""`，两侧都空 ⇒ 校验恒真 ⇒ 等于给
   「token 已写坏」盖章放行。假阳性比没有校验更坏。
"""
from __future__ import annotations

import json
import os
import shutil
import time
from pathlib import Path
from typing import Any

AUTH_FILENAME = "workbuddy-desktop.info"

# 相对于「home / AppData 根」的旧候选目录（按优先级），5.12.3 及以下的落点
_REL_CANDIDATES = (
    ("AppData", "Local", "CodeBuddyExtension", "Data", "Public", "auth"),
    ("AppData", "Roaming", "CodeBuddyExtension", "Data", "Public", "auth"),
)

# 客户端从该版本起把认证根目录迁到 `<配置根>/auth`（对齐参考项目 AUTH_RELOCATED_SINCE）
AUTH_RELOCATED_SINCE = (5, 13, 0)

_ENVELOPE_KEY = "$wbEncrypted"
_ENVELOPE_BODY = "envelope"


# ---------------------------------------------------------------- 路径


def is_envelope(value: Any) -> bool:
    """是否是字段级加密信封（`{"$wbEncrypted":1,"envelope":"..."}`）。

    严格按客户端的 `isStandardEncryptedFieldWrapper` 判定：恰好两个键、
    `$wbEncrypted === 1`、`envelope` 是字符串。多一个键就不认 —— 认错了会把
    一个普通对象当密文写到别处。
    """
    if not isinstance(value, dict):
        return False
    if set(value.keys()) != {_ENVELOPE_KEY, _ENVELOPE_BODY}:
        return False
    return value.get(_ENVELOPE_KEY) == 1 and isinstance(value.get(_ENVELOPE_BODY), str)


def secret_text(value: Any) -> str:
    """从字段里取可读文本：明文原样返回，信封返回空串（不解密，也不猜）。"""
    if isinstance(value, str):
        return value
    return ""


def has_secret(value: Any) -> bool:
    """该字段是否含有可用于登录的东西（明文或信封都算）。"""
    if isinstance(value, str):
        return bool(value.strip())
    return is_envelope(value) and bool(value.get(_ENVELOPE_BODY))


def _config_root(root: str | os.PathLike[str] | None = None) -> Path:
    """客户端配置根：`WORKBUDDY_CONFIG_DIR`（非空优先），否则 `<home>/.workbuddy`。

    `root` 用于单测注入假 home（此时**不读**环境变量，否则单测会打到真实目录）。
    """
    if root is None:
        env = os.environ.get("WORKBUDDY_CONFIG_DIR", "").strip()
        if env:
            return Path(env)
    home = Path(root) if root is not None else Path(os.path.expanduser("~"))
    return home / ".workbuddy"


def relocated_auth_path(root: str | os.PathLike[str] | None = None) -> Path:
    """5.13.0 起的认证文件路径：`<配置根>/auth/<文件名>`。"""
    return _config_root(root) / "auth" / AUTH_FILENAME


def _legacy_candidates(root: str | os.PathLike[str] | None = None) -> list[Path]:
    """旧路径（≤5.12.3）的全部候选，顺序与改造前逐项一致。"""
    if root is not None:
        base = Path(root)
        return [base.joinpath(*rel) / AUTH_FILENAME for rel in _REL_CANDIDATES]

    out: list[Path] = []
    home = Path(os.path.expanduser("~"))
    local = os.environ.get("LOCALAPPDATA")
    roaming = os.environ.get("APPDATA")
    if local:
        out.append(Path(local) / "CodeBuddyExtension" / "Data" / "Public" / "auth" / AUTH_FILENAME)
    if roaming:
        out.append(Path(roaming) / "CodeBuddyExtension" / "Data" / "Public" / "auth" / AUTH_FILENAME)
    for rel in _REL_CANDIDATES:
        p = home.joinpath(*rel) / AUTH_FILENAME
        if p not in out:
            out.append(p)
    return out


def _version_at_least(version: str, want: tuple[int, int, int] = AUTH_RELOCATED_SINCE) -> bool:
    """版本号是否 ≥ want（只比前三段；解析失败按「不满足」处理）。"""
    parts = str(version or "").strip().split(".")
    try:
        got = tuple(int(parts[i]) for i in range(3))
    except (IndexError, ValueError):
        return False
    return got >= want


def _client_supports_relocated(root: str | os.PathLike[str] | None = None) -> bool | None:
    """已安装客户端是否 ≥ 5.13.0；不可知返回 None。

    版本来源按可靠性依次尝试 `last-launch.json` / `startup-seed-version.json`
    （对齐参考项目；两者都由客户端每次启动写入）。
    """
    cfg = _config_root(root)
    for name in ("last-launch.json", "startup-seed-version.json"):
        try:
            doc = json.loads((cfg / name).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, ValueError):
            continue
        if not isinstance(doc, dict):
            continue
        version = doc.get("version") or doc.get("appVersion")
        if version:
            return _version_at_least(str(version))
    return None


def resolve_auth_path(root: str | os.PathLike[str] | None = None) -> Path:
    """判定当前应使用的认证文件路径（**唯一判定点**，读/写/备份/校验都走它）。

    判定顺序（文件系统探测优先，版本兜底最后，对齐参考项目
    `resolve_auth_file_path_for`）：

    1. 新路径 `.info` 在（含客户端登出标记 `.logged-out`）→ 新路径；
    2. 新路径 `.migrated` 在（旧路径已被客户端废弃，永不再读）→ 新路径；
    3. 旧主路径 `.info` 在（≤5.12.3 的正常态）→ 旧路径；
    4. 两边都没有 → 按版本决定，不可知回落旧主路径。

    ★ 新旧并存时认新路径：客户端已迁走，旧文件只是残留，回退会把
      「已登出 / 上一次切换前」的账号读回来 —— 这正是「重新添加账号后仍
      显示未登录 / 切换看似成功却不生效」的根因。
    """
    relocated = relocated_auth_path(root)
    legacy = _legacy_candidates(root)
    legacy_primary = legacy[0] if legacy else relocated

    if relocated.exists() or Path(str(relocated) + ".logged-out").exists():
        return relocated
    if Path(str(relocated) + ".migrated").exists():
        return relocated
    if legacy_primary.exists():
        return legacy_primary
    return relocated if _client_supports_relocated(root) is True else legacy_primary


def candidates(root: str | os.PathLike[str] | None = None) -> list[Path]:
    """认证文件候选路径，第 0 项 = `resolve_auth_path` 的判定结果。

    判定落在新路径时**列表只有它一项**：客户端 5.13.0+ 已把旧目录当作一次性
    迁移源，再回退旧文件等于把废弃凭据读回来。落在旧路径时保留跨平台回退项，
    行为与改造前一致。
    """
    resolved = resolve_auth_path(root)
    out = [resolved]
    if resolved != relocated_auth_path(root):
        for p in _legacy_candidates(root):
            if p not in out:
                out.append(p)
    return out


def auth_path(root: str | os.PathLike[str] | None = None) -> Path:
    """当前认证文件路径：优先已存在的，都不存在时给第一候选（供报错文案用）。"""
    cands = candidates(root)
    for p in cands:
        if p.is_file():
            return p
    return cands[0]


# ---------------------------------------------------------------- 读取


def read_root(
    root: str | os.PathLike[str] | None = None,
    path: Path | None = None,
) -> dict | None:
    """读认证文件。不存在 / 不是合法 JSON 对象 → None（fail-open，不抛）。

    逐个候选探测：只有「文件不存在」才回退到下一个；文件存在但不可解析时
    **视为该位置权威**并返回 None —— 否则一份损坏的新文件会被旧残留静默盖过。
    """
    for p in ([Path(path)] if path is not None else candidates(root)):
        try:
            text = p.read_text(encoding="utf-8")
        except FileNotFoundError:
            continue
        except OSError:
            return None
        try:
            data = json.loads(text)
        except (json.JSONDecodeError, ValueError):
            return None
        return data if isinstance(data, dict) else None
    return None


def current_record(
    root: str | os.PathLike[str] | None = None,
    path: Path | None = None,
) -> dict | None:
    """从认证文件抽出「一个账号」：`{uid, nickname, domain, account, auth}`。

    uid 取自 `account.uid`（其次 `account.id`、顶层 `uid`）。uid 取不到的
    文件对我们没有意义 —— 无法按账号归档，也就无法写回，直接返回 None。
    """
    doc = read_root(root, path)
    if doc is None:
        return None
    account = doc.get("account") if isinstance(doc.get("account"), dict) else {}
    auth = doc.get("auth") if isinstance(doc.get("auth"), dict) else {}
    uid = ""
    for source in (account, doc):
        for key in ("uid", "id"):
            value = source.get(key)
            if isinstance(value, str) and value.strip():
                uid = value.strip()
                break
        if uid:
            break
    if not uid:
        return None

    nickname = secret_text(account.get("nickname"))
    if not nickname:
        # 信封态昵称读不出来是正常的（要解密），退回手机号/空串
        nickname = secret_text(account.get("phoneNumber"))
    domain = secret_text(auth.get("domain")) or secret_text(doc.get("domain"))

    def _list_of_dicts(value: Any) -> list[dict]:
        if not isinstance(value, list):
            return []
        return [dict(item) for item in value if isinstance(item, dict)]

    return {
        "uid": uid,
        "nickname": nickname,
        "domain": domain,
        "account": account,
        "auth": auth,
        "accounts": _list_of_dicts(doc.get("accounts")),
        "allAccounts": _list_of_dicts(doc.get("allAccounts")),
    }


def current_uid(root: str | os.PathLike[str] | None = None) -> str:
    rec = current_record(root)
    return rec["uid"] if rec else ""


# ---------------------------------------------------------------- 备份


def backup(
    base: str | os.PathLike[str] | None = None,
    path: Path | None = None,
    label: str = "auth",
) -> Path | None:
    """把当前认证文件复制到 `wbsync-backup/<stamp>-<label>/`，返回备份文件路径。

    失败返回 None（调用方据此决定是否继续）—— 但**切换流程里备份失败就是中止**，
    因为这是唯一能把登录态退回原状的凭据。

    ★ `path` 缺省时必须用 `auth_path(base)` 而不是 `auth_path()`：后者会解析到
      **真实** AppData，于是单测跑在假 home 上却备份了真文件、又把它回滚进假 home，
      结果是「测试全绿、行为全错」。这个 bug 真发生过。
    """
    from . import guard

    src = Path(path) if path is not None else auth_path(base)
    if not src.is_file():
        return None
    bak = guard.create_backup([src], base=base, label=label)
    for copy_path, _orig in bak.files:
        return copy_path
    return None


# ---------------------------------------------------------------- 写入


class AuthWriteError(RuntimeError):
    """认证文件写入/校验失败。"""


def _numeric(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return 0
    try:
        return int(float(value))
    except (TypeError, ValueError, OverflowError):
        return 0


def _secret_or_empty(value: Any) -> Any:
    """token 字段：明文 / 信封原样保留，其余缺失值落空串（对齐参考实现）。"""
    if isinstance(value, str):
        return value
    if is_envelope(value):
        return dict(value)
    return ""


def build_account_obj(record: dict) -> dict:
    """从凭据库记录构造官方 `account` 字段（对齐参考项目 build_account_obj）。

    - 原样保留采集到的账号对象（profile_raw 里的企业 / 类型 / 区域等字段）；
    - 补齐客户端 account-scoped 登录写出的默认字段；
    - 目标账号 `lastLogin` 恒为 true：客户端按账号对象选登录身份，单账号快照
      里它就是当前登录者。
    """
    account = record.get("account") if isinstance(record.get("account"), dict) else {}
    out: dict = dict(account)
    uid = str(record.get("uid") or out.get("uid") or out.get("id") or "").strip()
    if uid:
        out["uid"] = uid
    nickname = out.get("nickname")
    if not isinstance(nickname, (str, dict)) or (isinstance(nickname, str) and not nickname):
        record_nick = record.get("nickname")
        if isinstance(record_nick, str) and record_nick:
            out["nickname"] = record_nick
        elif "nickname" not in out:
            out["nickname"] = ""
    defaults: dict[str, Any] = {
        "type": "personal",
        "accountType": "",
        "idp": "",
        "oneidAccountId": "",
        "areaInfoComplete": False,
        "isCurrentOneIdEnterprise": False,
        "isCurrentOneIdPersonal": False,
        "isFirstLogin": False,
        "isCreator": False,
        "isAdmin": False,
        "uin": "",
        "phoneNumber": "",
        "lastLogin": True,
        "pluginEnabled": True,
        "deployStatus": {"statusCode": 0, "statusMsg": "", "detailMsg": ""},
        "sso": {"domain": "", "domainModifiedTimes": 0},
    }
    for key, value in defaults.items():
        if key == "lastLogin":
            out[key] = True
        else:
            out.setdefault(key, value)
    return out


def build_auth_obj(record: dict) -> dict:
    """从凭据库记录构造官方 `auth` 字段（对齐参考项目 build_auth_obj）。

    - 以采集到的 `auth` 为底，原样保留 `scope` / `sessionState` 等客户端字段；
    - `accessToken` / `refreshToken` 明文或加密信封都**原样写回**（客户端自己解）；
    - `lastRefreshTime` 写当前时刻，`expiresIn` / `refreshExpiresIn` 按绝对
      过期时间重算；缺绝对时间时保留旧到期字段（不臆测）。
    """
    auth_in = record.get("auth") if isinstance(record.get("auth"), dict) else {}
    out: dict = dict(auth_in)
    out["accessToken"] = _secret_or_empty(auth_in.get("accessToken"))
    out["refreshToken"] = _secret_or_empty(auth_in.get("refreshToken"))
    token_type = auth_in.get("tokenType") or auth_in.get("token_type") or "Bearer"
    out["tokenType"] = str(token_type)
    domain = str(record.get("domain") or auth_in.get("domain") or "").strip()
    out["domain"] = domain
    now = int(time.time() * 1000)
    out["lastRefreshTime"] = now
    expires_at = _numeric(auth_in.get("expiresAt"))
    if expires_at > 0:
        out["expiresAt"] = expires_at
        out["expiresIn"] = max(0, (expires_at - now) // 1000)
        refresh_exp = _numeric(auth_in.get("refreshExpiresAt")) or expires_at
        out["refreshExpiresAt"] = refresh_exp
        out["refreshExpiresIn"] = max(0, (refresh_exp - now) // 1000)
    else:
        out.setdefault("expiresIn", 0)
        out.setdefault("refreshExpiresIn", 0)
    out.setdefault("notBeforePolicy", 0)
    out.setdefault("sessionState", "")
    out.setdefault("scope", "openid profile offline_access email")
    return out


def build_document(record: dict, existing: dict | None = None) -> dict:
    """组装要写入的认证文档。

    对齐参考实现 `write_account_to_auth_file` 的**单账号快照**口径：

        {"account": target, "auth": target_auth,
         "accounts": [target], "allAccounts": [target]}

    官方认证文件是「当前账号的单账号快照」，不是本工具的账号库镜像。旧实现把
    历史账号合并进 `accounts` / `allAccounts`，等于让客户端同时看到多个账号，
    形成不必要的账号关联面；全部账号仍由本机凭据库保管，这里只把目标账号
    交给客户端。`record` 自带的旧列表字段不再参与组装（`existing` 仅为兼容
    调用签名保留）。
    """
    account = record.get("account")
    auth = record.get("auth")
    if not isinstance(account, dict) or not isinstance(auth, dict):
        raise AuthWriteError("账号记录缺少 account / auth 区块，无法写入")
    account_obj = build_account_obj(record)
    auth_obj = build_auth_obj(record)
    return {
        "account": account_obj,
        "auth": auth_obj,
        "accounts": [dict(account_obj)],
        "allAccounts": [dict(account_obj)],
    }


def write_document(
    doc: dict,
    path: Path | None = None,
    expect_uid: str = "",
) -> None:
    """原子写入认证文件并做写后校验。

    ★ 这里**不备份**：备份由调用方在流程开始时做一次（`backup()`），
      避免「关进程前备一份、写之前再备一份」把凭据留在两个地方。
    """
    target = Path(path) if path is not None else auth_path()
    target.parent.mkdir(parents=True, exist_ok=True)

    payload = json.dumps(doc, ensure_ascii=False, indent=2)
    tmp = target.with_name(target.name + ".wbsync-tmp")
    try:
        tmp.write_text(payload, encoding="utf-8")
        os.replace(tmp, target)
    except OSError as exc:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise AuthWriteError(f"写入认证文件失败：{exc.strerror or exc}") from exc

    written = read_root(path=target)
    if written is None:
        raise AuthWriteError("认证文件写后不可解析，已中止")
    got_uid = ""
    account = written.get("account")
    if isinstance(account, dict):
        got_uid = str(account.get("uid") or "")
    if expect_uid and got_uid != expect_uid:
        raise AuthWriteError(
            f"认证文件写后校验失败：account.uid 期望 {expect_uid[:8]}，实际 {got_uid[:8] or '空'}"
        )

    # ★ 按值比对：字符串与信封对象必须用 `==`，不能各自 `.get()` 后当字符串比
    want = doc.get("auth", {}).get("accessToken") if isinstance(doc.get("auth"), dict) else None
    got = written.get("auth", {}).get("accessToken") if isinstance(written.get("auth"), dict) else None
    if want != got:
        raise AuthWriteError("认证文件写后校验失败：accessToken 与待写值不一致")

    # 客户端登出会在认证文件旁留 `<文件>.logged-out` 标记；目标账号写回后
    # 该标记必须清掉，否则客户端仍按「已登出」启动（对齐参考实现）。
    marker = Path(str(target) + ".logged-out")
    try:
        marker.unlink()
    except FileNotFoundError:
        pass
    except OSError:
        pass  # 清理标记失败不阻塞切换（写入已校验通过）


# ---------------------------------------------------------------- 自检


def selftest_line(base: str | os.PathLike[str] | None = None) -> str:
    """供 `--selftest` 用：只读探测认证文件，不打印任何凭据内容。"""
    p = auth_path(base)
    if not p.is_file():
        return f"auth: 未找到认证文件（{p.parent}）"
    rec = current_record(base)
    if rec is None:
        return f"auth: 认证文件存在但无法解析账号（{p.name}, {p.stat().st_size} 字节）"
    token = rec["auth"].get("accessToken")
    form = "信封" if is_envelope(token) else ("明文" if isinstance(token, str) else "缺失")
    return f"auth: 认证文件就绪, 账号 {rec['uid'][:8]}, 凭据形态 {form}"


def stamp() -> str:
    return time.strftime("%Y%m%d-%H%M%S")
