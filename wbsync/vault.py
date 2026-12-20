"""账号凭据库 —— 「切回去」所需的那一对区块。

## 为什么必须有这个库

官方认证文件只存**当前**登录账号的那一份凭据（`accounts` / `allAccounts`
只是展示用的账号对象，里面没有 token）。所以想从 A 切到 B，必须先**在 B 登录时
把它的 `{account, auth}` 存下来**，否则没有任何东西可写。

这个库就是那本账：`~/.workbuddy/wbsync-vault.json`

    {"version": 1,
     "accounts": {"<uid>": {"uid": ..., "nickname": ..., "domain": ...,
                            "account": {...}, "auth": {...},
                            "capturedAt": 1793454248793, "source": "client"}}}

## 凭据从哪来（四种路，按使用频率）

1. **自动采集 / 从客户端导入**：启动、外部切号监听与显式「从客户端导入」读取
   客户端认证文件（`import_from_client` 会拒收本地即可判死的过期凭据）。
2. **官方 OAuth 登录**（添加账号主路径，`source=oauth`）：不依赖客户端运行，
   浏览器完成授权后由 `official_login` 取回明文凭据写入；同 uid 覆盖旧记录。
3. **导入账号备份文件**：兼容参考项目导出数组、`{accounts:[...]}` 账号库与
   本工具 vault JSON；同 uid 覆盖并清除 `needs_relogin`，缺 token 的记录跳过。
4. **旧外部账号库**：`~/.buddy-switch/accounts.json` 的只读兼容导入保留。

## 不解密、不落明文（除非来源本来就是明文）

从客户端采集到的 `accessToken` 是加密信封，我们**原样存**。好处是整条链路
零加密依赖、零明文暴露；坏处是信封只有本机这把钥匙解得开（跨机导入的账号
因此需要重新登录 —— 这一条写进界面提示，不藏在代码里）。

## 这个文件不进同步包

`wbsync-vault.json` 是本机秘密，被 `pack.has_secret` 这类判定排除在同步范围外。
往另一台机器搬凭据是**用户不该被默认替做**的决定。
"""
from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import applog, authfile, paths

VAULT_NAME = "wbsync-vault.json"
VAULT_VERSION = 1

# 外部工具的账号库（存在时提供「一键导入」）
EXTERNAL_STORE = Path(".buddy-switch") / "accounts.json"

SOURCE_CLIENT = "client"
SOURCE_EXTERNAL = "buddy-switch"
SOURCE_OAUTH = "oauth"

_SOURCE_TEXT = {
    SOURCE_CLIENT: "客户端采集",
    SOURCE_EXTERNAL: "账号备份导入",
    SOURCE_OAUTH: "官方 OAuth 登录",
}


def vault_path(base: str | os.PathLike[str] | None = None) -> Path:
    return paths.session_data_dir(base) / VAULT_NAME


def now_ms() -> int:
    return int(time.time() * 1000)


@dataclass
class Credential:
    """一个账号的登录凭据（`account` + `auth` 两个区块，原样保存）。"""

    uid: str
    nickname: str = ""
    domain: str = ""
    account: dict = field(default_factory=dict)
    auth: dict = field(default_factory=dict)
    # 客户端 account-scoped 登录会连同 accounts / allAccounts 一起写入认证文件；
    # 官方 OAuth 登录也产出同样的账号快照，切回时按它写，避免两边账号列表不一致。
    accounts: list[dict] = field(default_factory=list)
    all_accounts: list[dict] = field(default_factory=list)
    captured_at: int = 0
    source: str = SOURCE_CLIENT
    # 刷新凭据被服务端拒绝（12153 / 401 / 403）时落盘的失效标记：切换前必须
    # 先在客户端重登；客户端出现更新一代凭据或刷新成功时清除（对齐参考项目）。
    needs_relogin: bool = False
    needs_relogin_reason: str = ""
    refreshed_at: int = 0

    @property
    def source_text(self) -> str:
        return _SOURCE_TEXT.get(self.source, self.source or "未知来源")

    @property
    def token_form(self) -> str:
        """凭据形态：信封 / 明文 / 缺失。界面用它解释「为什么可能还要重新登录」。"""
        token = self.auth.get("accessToken")
        if authfile.is_envelope(token):
            return "信封"
        return "明文" if authfile.secret_text(token) else "缺失"

    @property
    def has_token(self) -> bool:
        """是否存有可写进认证文件的 accessToken（明文或加密信封都算）。"""
        return authfile.has_secret(self.auth.get("accessToken"))

    @property
    def is_native_session(self) -> bool:
        """是否是客户端登录快照（来源为客户端采集，且带可用 token）。"""
        return self.source == SOURCE_CLIENT and self.has_token

    @property
    def can_switch(self) -> bool:
        """当前凭据能否直接写回认证文件。

        明文与加密信封都可写：客户端字段解码器对字符串原样接收、下次自己重新
        封装（对齐参考项目）。仅「没有 token」或「已被服务端判定失效」时拒绝。
        """
        return self.has_token and not self.needs_relogin

    def expires_at(self) -> int:
        value = self.auth.get("expiresAt")
        return int(value) if isinstance(value, (int, float)) else 0

    def expiry_text(self) -> str:
        """登录有效期的一句话描述（不猜，只报事实）。"""
        at = self.expires_at()
        if not at:
            return "有效期未知"
        remain = at - now_ms()
        if remain <= 0:
            return "登录已过期，重启后需重新登录"
        days = remain // 86_400_000
        if days >= 1:
            return f"登录有效期剩 {days} 天"
        return f"登录有效期剩 {max(1, remain // 3_600_000)} 小时"


@dataclass
class ClientImportResult:
    """显式「从客户端导入」的结果。"""

    status: str  # added | updated | unchanged | missing | rejected
    uid: str = ""
    nickname: str = ""
    message: str = ""

    @property
    def ok(self) -> bool:
        return self.status in ("added", "updated", "unchanged")


@dataclass
class BackupPreview:
    """备份文件里一条账号记录的预览（不含 token 明文）。"""

    index: int
    uid: str = ""
    nickname: str = ""
    has_token: bool = False
    reason: str = ""

    @property
    def importable(self) -> bool:
        return self.has_token and not self.reason


@dataclass
class BackupImportResult:
    """备份导入计数：imported=新增，overwritten=覆盖同 uid，skipped=跳过。"""

    imported: int = 0
    overwritten: int = 0
    skipped: int = 0
    uids: list[str] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)

    @property
    def total(self) -> int:
        return self.imported + self.overwritten


class Vault:
    """本机账号凭据库。读写都是整份 JSON，条目少（个位数），无需增量。"""

    def __init__(self, path: Path, entries: dict[str, Credential] | None = None):
        self.path = path
        self.entries: dict[str, Credential] = entries or {}

    # ------------------------------------------------------------ 读写
    @classmethod
    def load(cls, base: str | os.PathLike[str] | None = None) -> "Vault":
        p = vault_path(base)
        entries: dict[str, Credential] = {}
        if p.is_file():
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError, ValueError):
                data = {}
            raw = data.get("accounts") if isinstance(data, dict) else None
            if isinstance(raw, dict):
                for uid, node in raw.items():
                    cred = _parse_entry(str(uid), node)
                    if cred is not None:
                        entries[cred.uid] = cred
        return cls(path=p, entries=entries)

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": VAULT_VERSION,
            "accounts": {uid: _entry_json(c) for uid, c in self.entries.items()},
        }
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.path)

    # ------------------------------------------------------------ 查询
    def get(self, uid: str) -> Credential | None:
        return self.entries.get(uid or "")

    def uids(self) -> list[str]:
        return list(self.entries)

    def has(self, uid: str) -> bool:
        return bool(uid) and uid in self.entries

    def __len__(self) -> int:
        return len(self.entries)

    # ------------------------------------------------------------ 采集
    def _credential_from_record(
        self,
        rec: dict,
        base: str | os.PathLike[str] | None = None,
    ) -> Credential:
        """把认证文件解析结果拼成一条凭据（不含合并 / 落盘）。"""
        nickname = rec["nickname"]
        if not nickname:
            # 认证文件里的昵称是加密信封（读不出明文），但客户端把当前账号的
            # 明文昵称写在了 storage/skeleton 快照里 —— 那里才是可读的那份。
            try:
                from . import accounts

                snap = accounts.read_snapshot(base)
                if snap is not None and snap.uid == rec["uid"]:
                    nickname = snap.nickname
            except (OSError, ValueError):
                pass
        return Credential(
            uid=rec["uid"],
            nickname=nickname,
            domain=rec["domain"],
            account=rec["account"],
            auth=rec["auth"],
            accounts=_dict_list(rec.get("accounts")),
            all_accounts=_dict_list(rec.get("allAccounts")),
            captured_at=now_ms(),
            source=SOURCE_CLIENT,
        )

    def _merge_capture(self, cred: Credential, save: bool = True) -> tuple[Credential, bool]:
        """把新采集 / 导入的凭据并入凭据库，返回 (最终条目, 是否有变化)。

        ★ 加密信封不覆盖未过期的健康明文凭据（对齐参考项目 upsert 保护）：
          客户端写出的 accessToken 是信封，已有条目若持有未过期明文（OAuth 扫码
          或我方刷新所得），整份换成信封会让签到 / 积分 / 刷新 Token 需要解密的
          链路退回信封态。命中保护时尝试解锁新信封：确认客户端这份到期更晚才
          采用它（明文落库，再算一次刷新结果）；解不开或没更新就保留旧明文。
          已标记 needs_relogin 的旧条目不算健康，允许被新凭据替换。
        """
        old = self.entries.get(cred.uid)
        if old is not None and authfile.is_envelope(cred.auth.get("accessToken")):
            if _has_unexpired_plain_token(old.auth) and not old.needs_relogin:
                # 已有未过期明文：尝试解锁客户端新信封，到期更晚才接管
                unlocked, _err = unlock_credential(cred)
                if unlocked.token_form != "明文" or not _newer_than(unlocked, old):
                    nickname_changed = bool(cred.nickname) and old.nickname != cred.nickname
                    if nickname_changed:
                        old.nickname = cred.nickname
                        if save:
                            try:
                                self.save()
                            except OSError:
                                pass
                    return old, nickname_changed
                cred = unlocked
            else:
                # 没有可保护的明文：直接把信封快照入库（真正要用时再解锁）
                pass

        changed = (
            old is None
            or not _same_blocks(old, cred)
            or (bool(cred.nickname) and old.nickname != cred.nickname)
            or (old.source != cred.source)
            or (old.needs_relogin != cred.needs_relogin)
            or (old.needs_relogin_reason != cred.needs_relogin_reason)
        )
        if changed:
            # 昵称优先取新的；新的一侧为空（信封态读不出）就保留旧的可读值
            if not cred.nickname and old is not None:
                cred.nickname = old.nickname
            if old is not None and _has_unexpired_plain_token(old.auth) and cred.token_form == "明文":
                cred.source = SOURCE_CLIENT
            self.entries[cred.uid] = cred
            if save:
                try:
                    self.save()
                except OSError:
                    pass  # 落盘失败不影响本次切换，只是下次要重新采集
        elif old is not None:
            return old, False
        return cred, changed

    def capture_current(
        self,
        base: str | os.PathLike[str] | None = None,
        path: Path | None = None,
        save: bool = True,
    ) -> tuple[Credential | None, bool]:
        """采集当前登录账号。返回 (凭据, 是否有变化)。

        ★ 「有变化」的判据是 `account` 与 `auth` **两块内容的 JSON 全等**，
          不是时间戳：客户端每次启动都会重写认证文件（`lastRefreshTime` 变化），
          按 mtime 判会把库写成每启动一次更新一次，让「上次采集于」失去意义。
        """
        rec = authfile.current_record(base, path)
        if rec is None:
            return None, False
        return self._merge_capture(self._credential_from_record(rec, base), save=save)

    # ------------------------------------------------------------ 从客户端显式导入
    def import_from_client(
        self,
        base: str | os.PathLike[str] | None = None,
        save: bool = True,
    ) -> ClientImportResult:
        """读取客户端当前正在使用的登录态并收进凭据库（不关闭客户端）。

        与参考项目 `import_local_for` 对齐：本地即可判死的过期凭据拒收并提示
        重登；可用的才合并入库。已存在的条目按 `_merge_capture` 的保护规则更新。
        """
        rec = authfile.current_record(base)
        if rec is None:
            return ClientImportResult(
                status="missing",
                message="未读取到本地 WorkBuddy 登录信息。请先在客户端登录该账号后再导入。",
            )
        cred = self._credential_from_record(rec, base)
        if not cred.uid:
            return ClientImportResult(
                status="missing",
                message="本地认证文件里没有可用的账号信息，请先在客户端登录后再导入。",
            )
        name = cred.nickname or cred.uid[:8]
        reason = _locally_invalid_reason(cred)
        if reason:
            return ClientImportResult(
                status="rejected",
                uid=cred.uid,
                nickname=cred.nickname,
                message=(
                    f"识别到客户端账号「{name}」，但登录状态已失效（{reason}）—— "
                    "未写入凭据库。请先在客户端重新登录后再导入。"
                ),
            )
        existed = cred.uid in self.entries
        merged, changed = self._merge_capture(cred, save=save)
        if not existed:
            return ClientImportResult(
                status="added",
                uid=merged.uid,
                nickname=merged.nickname,
                message=f"已从客户端导入账号「{name}」，并写入本机凭据库。",
            )
        if changed:
            return ClientImportResult(
                status="updated",
                uid=merged.uid,
                nickname=merged.nickname,
                message=f"已更新账号「{name}」的客户端登录凭据。",
            )
        return ClientImportResult(
            status="unchanged",
            uid=merged.uid,
            nickname=merged.nickname,
            message=f"账号「{name}」已在凭据库中，当前登录态与库内一致，无需更新。",
        )

    # ------------------------------------------------------------ 备份文件导入
    def import_account_backup(
        self,
        text: str,
        indexes: list[int] | set[int] | tuple[int, ...] | None = None,
        save: bool = True,
    ) -> BackupImportResult:
        """导入账号备份 JSON。`indexes=None` 表示导入全部可识别记录。

        兼容三类格式：参考项目导出的 JSON 数组、`{accounts:[...]}` 账号库、
        以及本工具 vault 的 `{accounts:{uid: {...}}}`。同 uid 覆盖并清除
        needs_relogin（对齐参考项目账号级导入的 Overwrite 语义）。
        """
        items = _collect_backup_entries(text)
        wanted = set(indexes) if indexes is not None else None
        result = BackupImportResult()
        for index, cred, reason, uid, name in items:
            if wanted is not None and index not in wanted:
                continue
            if cred is None:
                result.skipped += 1
                label = name or uid or f"第 {index + 1} 项"
                result.reasons.append(f"{label} 跳过：{reason or '不可导入'}")
                continue
            old = self.entries.get(cred.uid)
            if old is not None:
                result.overwritten += 1
            else:
                result.imported += 1
            cred.needs_relogin = False
            cred.needs_relogin_reason = ""
            cred.refreshed_at = 0
            if not cred.captured_at:
                cred.captured_at = now_ms()
            self.entries[cred.uid] = cred
            result.uids.append(cred.uid)
        if save and result.uids:
            self.save()
        return result

    # ------------------------------------------------------------ 导入
    def import_from_buddy_switch(
        self,
        store: Path | None = None,
        save: bool = True,
    ) -> tuple[int, int, list[str]]:
        """从 `~/.buddy-switch/accounts.json` 导入账号。返回 (新增, 更新, 跳过原因)。

        ★ 只读对方文件，不写、不改、不删 —— 那是另一个工具的数据。
        ★ 明文 token 直接存：客户端接受明文，下次它自己重新封装（见 authfile 文档）。
        """
        src = Path(store) if store is not None else Path(os.path.expanduser("~")) / EXTERNAL_STORE
        if not src.is_file():
            return 0, 0, [f"未找到其它工具的账号库：{src}"]
        try:
            data = json.loads(src.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            return 0, 0, [f"账号库无法解析：{exc}"]
        rows = data if isinstance(data, list) else data.get("accounts") if isinstance(data, dict) else None
        if not isinstance(rows, list):
            return 0, 0, ["账号库结构不是数组，已跳过"]

        added = updated = 0
        skipped: list[str] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            cred = _from_external(row)
            if cred is None:
                skipped.append(str(row.get("uid") or row.get("id") or "（无 uid）"))
                continue
            old = self.entries.get(cred.uid)
            if old is not None and not _same_blocks(old, cred):
                # 已有条目：只在本地没有可用 token 时才覆盖，避免把客户端采集的
                # 信封凭据换成明文（两者都能用，但信封更新，且是客户端自己写的）
                if authfile.has_secret(old.auth.get("accessToken")):
                    continue
            if old is None:
                added += 1
            else:
                updated += 1
            if not cred.nickname and old is not None:
                cred.nickname = old.nickname
            self.entries[cred.uid] = cred

        if save and (added or updated):
            try:
                self.save()
            except OSError as exc:
                skipped.append(f"写入账号库失败：{exc.strerror or exc}")
        return added, updated, skipped


# ---------------------------------------------------------------- 凭据有效性 / 备份解析


def _locally_invalid_reason(cred: Credential) -> str:
    """本地即可判死的过期原因（对齐参考项目 imported_credential_invalid_reason）。

    1. accessToken 已过期且没有 refreshToken -> 失效；
    2. accessToken 已过期且 refreshExpiresAt 也已过期 -> 失效；
    3. 其余（含 expiresAt 缺失 / 刷新令牌是加密信封无法读明文）-> 不判失效。
    """
    expires = cred.expires_at()
    if expires <= 0 or expires > now_ms():
        return ""
    refresh = cred.auth.get("refreshToken") if isinstance(cred.auth, dict) else None
    has_refresh = (isinstance(refresh, str) and bool(refresh.strip())) or authfile.is_envelope(refresh)
    if not has_refresh:
        return "访问令牌已过期，且没有可用的刷新令牌"
    refresh_expires = cred.auth.get("refreshExpiresAt")
    if isinstance(refresh_expires, (int, float)) and not isinstance(refresh_expires, bool):
        if refresh_expires > 0 and refresh_expires <= now_ms():
            return "访问令牌与刷新令牌均已过期"
    return ""


def _collect_backup_entries(text: str) -> list[tuple[int, Credential | None, str, str, str]]:
    """解析备份文本，返回 (序号, 凭据或 None, 失败原因, uid, 显示名)。

    支持：
      - JSON 数组（参考项目导出 backup / buddy-switch 账号库行）
      - ``{"accounts": [...]}``
      - ``{"accounts": {"<uid>": {...}}}``（本工具 vault / accounts.json）
      - 单份 ``{account, auth}`` 认证文档
    结构非法（不是 JSON / 顶层不是支持的类型 / 数组元素不是对象）抛 ValueError。
    """
    trimmed = (text or "").strip()
    if not trimmed:
        raise ValueError("备份文件内容为空")
    try:
        doc = json.loads(trimmed)
    except (json.JSONDecodeError, ValueError) as exc:
        raise ValueError(f"备份文件不是合法的 JSON：{exc}") from exc

    rows: list[tuple[str, dict]] = []
    if isinstance(doc, list):
        for idx, item in enumerate(doc):
            if not isinstance(item, dict):
                raise ValueError(f"备份文件第 {idx + 1} 项不是合法的账号对象")
            rows.append(("", item))
    elif isinstance(doc, dict) and isinstance(doc.get("accounts"), list):
        for idx, item in enumerate(doc["accounts"]):
            if not isinstance(item, dict):
                raise ValueError(f"备份文件 accounts 第 {idx + 1} 项不是合法的账号对象")
            rows.append(("", item))
    elif isinstance(doc, dict) and isinstance(doc.get("accounts"), dict):
        for key, node in doc["accounts"].items():
            if not isinstance(node, dict):
                rows.append((str(key), {}))
                continue
            rows.append((str(key), node))
    elif (
        isinstance(doc, dict)
        and isinstance(doc.get("account"), dict)
        and isinstance(doc.get("auth"), dict)
    ):
        rows.append(("", doc))
    else:
        raise ValueError(
            "不是账号备份：应为 JSON 数组、{accounts: [...]}，"
            "或本工具 {accounts: {uid: {...}}} 结构"
        )

    out: list[tuple[int, Credential | None, str, str, str]] = []
    for idx, (hint_uid, row) in enumerate(rows):
        if not row:
            out.append((idx, None, "记录结构不完整", hint_uid, hint_uid))
            continue
        raw_uid = str(row.get("uid") or row.get("id") or hint_uid or "").strip()
        cred: Credential | None = None
        if isinstance(row.get("account"), dict) and isinstance(row.get("auth"), dict):
            cred = _parse_entry(hint_uid, row)
        else:
            cred = _from_external(row)
        uid = (cred.uid if cred is not None else raw_uid) or ""
        nickname = ""
        if cred is not None:
            nickname = cred.nickname or str((cred.account or {}).get("nickname") or "")
        else:
            account = row.get("account")
            if isinstance(account, dict):
                nickname = str(account.get("nickname") or "")
            profile = row.get("profile_raw")
            if not nickname and isinstance(profile, dict):
                nickname = str(profile.get("nickname") or "")
            if not nickname:
                nickname = str(row.get("nickname") or "")
        if cred is None:
            reason = "缺少 uid" if not raw_uid else "缺少可用的 accessToken"
            out.append((idx, None, reason, uid, nickname or uid))
            continue
        if not cred.uid or not authfile.has_secret(cred.auth.get("accessToken")):
            out.append((idx, None, "缺少可用的 accessToken", uid, nickname or uid))
            continue
        out.append((idx, cred, "", cred.uid, nickname or cred.uid[:8]))
    return out


def preview_account_backup(text: str) -> list[BackupPreview]:
    """解析备份并生成 UI 预览（不写凭据库、不含 token 明文）。"""
    previews: list[BackupPreview] = []
    for index, cred, reason, uid, name in _collect_backup_entries(text):
        previews.append(
            BackupPreview(
                index=index,
                uid=uid,
                nickname=name or uid[:8],
                has_token=cred is not None,
                reason=reason,
            )
        )
    return previews


# ---------------------------------------------------------------- 解析辅助


def _has_unexpired_plain_token(auth: dict) -> bool:
    """该 auth 是否持有未过期的明文 accessToken（缺 expiresAt 按有效处理）。"""
    token = auth.get("accessToken") if isinstance(auth, dict) else None
    if not isinstance(token, str) or not token.strip():
        return False
    expires = auth.get("expiresAt")
    if isinstance(expires, bool) or not isinstance(expires, (int, float)):
        return True
    return expires > now_ms()


def _newer_than(candidate: Credential, existing: Credential) -> bool:
    """候选凭据到期时间是否严格晚于现有条目（留 1 秒容差）。"""
    cand_exp = candidate.expires_at()
    old_exp = existing.expires_at()
    if cand_exp <= 0:
        return False
    return cand_exp > old_exp + 1000


def unlock_credential(cred: Credential) -> tuple[Credential, str]:
    """把凭据里的加密信封字段解成明文副本；失败返回原凭据与原因。

    只解锁 `auth` 的 accessToken / refreshToken 与 `account.nickname`；
    解码失败（无客户端、keyId 不符、认证失败）不抛异常，原样返回。
    """
    from . import atreast

    auth, error = atreast.unlock_auth(cred.auth)
    if error:
        return cred, error
    account, _acc_error = atreast.unlock_account(cred.account)
    if auth == cred.auth and account == cred.account:
        return cred, ""
    nickname = cred.nickname
    acc_nick = account.get("nickname") if isinstance(account, dict) else None
    if isinstance(acc_nick, str) and acc_nick.strip():
        nickname = acc_nick.strip()
    return (
        Credential(
            uid=cred.uid,
            nickname=nickname,
            domain=cred.domain,
            account=account,
            auth=auth,
            accounts=list(cred.accounts),
            all_accounts=list(cred.all_accounts),
            captured_at=cred.captured_at,
            source=cred.source,
            needs_relogin=cred.needs_relogin,
            needs_relogin_reason=cred.needs_relogin_reason,
            refreshed_at=cred.refreshed_at,
        ),
        "",
    )


def _same_blocks(a: Credential, b: Credential) -> bool:
    try:
        return json.dumps(a.account, sort_keys=True) == json.dumps(b.account, sort_keys=True) and (
            json.dumps(a.auth, sort_keys=True) == json.dumps(b.auth, sort_keys=True)
        )
    except (TypeError, ValueError):
        return False


def _dict_list(value) -> list[dict]:
    if not isinstance(value, list):
        return []
    return [dict(item) for item in value if isinstance(item, dict)]


def _parse_entry(uid: str, node) -> Credential | None:
    if not isinstance(node, dict):
        return None
    account = node.get("account")
    auth = node.get("auth")
    if not isinstance(account, dict) or not isinstance(auth, dict):
        return None
    real_uid = str(node.get("uid") or account.get("uid") or uid)
    if not real_uid:
        return None
    at = node.get("capturedAt")
    refreshed = node.get("refreshedAt")
    return Credential(
        uid=real_uid,
        nickname=str(node.get("nickname") or ""),
        domain=str(node.get("domain") or ""),
        account=account,
        auth=auth,
        accounts=_dict_list(node.get("accounts")),
        all_accounts=_dict_list(node.get("allAccounts")),
        captured_at=int(at) if isinstance(at, (int, float)) else 0,
        source=str(node.get("source") or SOURCE_CLIENT),
        needs_relogin=bool(node.get("needs_relogin")),
        needs_relogin_reason=str(node.get("needs_relogin_reason") or ""),
        refreshed_at=int(refreshed) if isinstance(refreshed, (int, float)) else 0,
    )


def _entry_json(c: Credential) -> dict:
    out = {
        "uid": c.uid,
        "nickname": c.nickname,
        "domain": c.domain,
        "account": c.account,
        "auth": c.auth,
        "capturedAt": c.captured_at,
        "source": c.source,
    }
    if c.accounts:
        out["accounts"] = c.accounts
    if c.all_accounts:
        out["allAccounts"] = c.all_accounts
    if c.needs_relogin:
        out["needs_relogin"] = True
        if c.needs_relogin_reason:
            out["needs_relogin_reason"] = c.needs_relogin_reason
    if c.refreshed_at:
        out["refreshedAt"] = c.refreshed_at
    return out


def _from_external(row: dict) -> Credential | None:
    """把外部账号库的一行转成我们的条目。

    外部结构：`{uid, nickname, domain, access_token, auth_raw, profile_raw, ...}`
    `auth_raw` 可能是 `{account, auth}` 整份文档，也可能直接就是 `auth` 区块 ——
    两种都见过，所以要判。缺失时退回把顶层的 token 字段拼成 auth 区块。
    """
    uid = str(row.get("uid") or row.get("id") or "").strip()
    if not uid:
        return None

    auth_raw = row.get("auth_raw")
    account: dict = {}
    auth: dict = {}
    if isinstance(auth_raw, dict):
        inner = auth_raw.get("auth")
        if isinstance(inner, dict):
            auth = dict(inner)
            acc = auth_raw.get("account")
            if isinstance(acc, dict):
                account = dict(acc)
        else:
            auth = dict(auth_raw)

    profile = row.get("profile_raw")
    if isinstance(profile, dict):
        account = dict(profile)

    if not account:
        account = {"uid": uid}
    account.setdefault("uid", uid)
    nickname = row.get("nickname")
    if isinstance(nickname, str) and nickname.strip():
        account["nickname"] = nickname.strip()

    if not authfile.has_secret(auth.get("accessToken")):
        token = row.get("access_token")
        if authfile.has_secret(token):
            auth["accessToken"] = token
    if not authfile.has_secret(auth.get("accessToken")):
        return None  # 没有 token 的账号切过去只会是「未登录」，不如不要
    if not authfile.has_secret(auth.get("refreshToken")):
        token = row.get("refresh_token")
        if authfile.has_secret(token):
            auth["refreshToken"] = token

    domain = str(row.get("domain") or auth.get("domain") or "")
    if domain:
        auth["domain"] = domain
    auth.setdefault("tokenType", str(row.get("token_type") or "Bearer"))

    # 外部库只存相对有效期（expiresIn）。客户端读的是绝对时间 expiresAt，
    # 缺了就按「抓取时刻 + expiresIn」补一个 —— 补出来的即使已过期，客户端也会
    # 用 refreshToken 续期，与「本来就过期」走同一条路，不会更糟。
    if not isinstance(auth.get("expiresAt"), (int, float)):
        expires_in = auth.get("expiresIn")
        if isinstance(expires_in, (int, float)) and expires_in > 0:
            auth["expiresAt"] = now_ms() + int(expires_in) * 1000

    expires = auth.get("expiresAt")
    return Credential(
        uid=uid,
        nickname=str(nickname or "").strip(),
        domain=domain,
        account=account,
        auth=auth,
        captured_at=now_ms(),
        source=SOURCE_EXTERNAL,
    )


def external_store_path(store: Path | None = None) -> Path:
    if store is not None:
        return Path(store)
    return Path(os.path.expanduser("~")) / EXTERNAL_STORE


def load_external_entries(store: Path | None = None) -> list[Credential]:
    """只读预览：外部账号库能被识别成哪些账号（不落盘）。"""
    src = external_store_path(store)
    if not src.is_file():
        return []
    try:
        data = json.loads(src.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, ValueError):
        return []
    rows = data if isinstance(data, list) else data.get("accounts") if isinstance(data, dict) else []
    if not isinstance(rows, list):
        return []
    out: list[Credential] = []
    for row in rows:
        if isinstance(row, dict):
            cred = _from_external(row)
            if cred is not None:
                out.append(cred)
    return out


def selftest_line(base: str | os.PathLike[str] | None = None) -> str:
    v = Vault.load(base)
    ext = len(load_external_entries())
    return (
        f"vault: 已存凭据 {len(v)} 个"
        + (f", 可导入 {ext} 个" if ext else "")
        + f"（{v.path.name}）"
    )
