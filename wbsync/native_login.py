"""客户端原生扫码登录 —— 引导/触发客户端自己登录，再采集信封快照。

## 为什么不再由软件签发长期桌面会话

2026-12-20 排查结论：软件内官方扫码登录产出的明文凭据写入认证文件后，客户端
首次刷新成功也会被服务端通过 `auth.session.revoked` 吊销整族会话；实测稳定的
是客户端自己原生扫码登录写出的**加密信封**会话。因此 P1-1 起：

- 新增账号、或切换到还没有原生凭据的账号时，不再把软件签发 / 外部导入的明文
  凭据直接写进认证文件；
- 改为先保存当前账号凭据 → 退出当前账号 → 打开客户端登录页 → 用户在客户端里
  用目标账号扫码登录；
- 客户端写回信封态认证文件后，由 `vault.capture_current` 采集这份快照；
- 之后切换只写客户端自己产出过的信封快照。

本模块只做「判定 / 触发 / 等待 / 采集」，不依赖 Qt，便于离线测试。
"""
from __future__ import annotations

import shutil
import time
from dataclasses import dataclass
from pathlib import Path

from . import applog, authfile, closeflow, uistate, vault, winproc

# 等待用户在客户端扫码登录的默认上限（秒）。二维码会过期，超时后让用户重新
# 触发；等待期间不修改会话数据，迁移类操作已经在此之前完成。
NATIVE_LOGIN_TIMEOUT = 180.0
NATIVE_LOGIN_POLL = 0.5


@dataclass
class TriggerOutcome:
    """触发「退出当前账号并打开客户端登录页」的结果。"""

    ok: bool
    message: str = ""
    backup: Path | None = None
    exe_path: str = ""
    # 原认证文件确实被清走了。取消引导时要靠它判断「该不该把登录态放回去」：
    # 没清走过（原本就没登录 / 中止在清走之前）就没有可恢复的东西。
    cleared_auth: bool = False
    # 触发前的认证文件路径。★ 必存：文件被清走后 `authfile.auth_path` 会按
    # 「新路径不存在 → 回退旧路径」重新判定，恢复到它返回的位置就会写进
    # CodeBuddy 旧目录，客户端读不到，表现为「取消后依然要求重新登录」。
    auth_path: Path | None = None


def is_native_credential(cred: vault.Credential | None) -> bool:
    """该凭据是否是客户端原生登录快照（且可写回认证文件）。"""
    return cred is not None and cred.is_native_session and cred.can_switch


# 「这个账号必须去客户端重登」的判定依据集中在这里，别再让各处自己拼关键词：
# 同一条原因（服务端不认凭据）曾经在签到、刷新积分、刷新 Token 三处各写一句，
# 措辞不一样、结论也不一样，用户看到的是「有时说已过期，有时说凭据不完整」。
_RELOGIN_NEEDLES = (
    "重新扫码登录",
    "重新登录",
    "登录已失效",
    "登录已过期",
    "凭据不完整",
    "凭据已失效",
    "不再认可",
    "revoked",
    "invalid_grant",
)


def needs_relogin(message: str) -> bool:
    """这句失败原因是否表示「凭据已经不能用了，只能去客户端重登」。

    只认明确指向凭据失效的说法：网络超时、限流、结构变化都不算，
    把它们也引到「重新登录」会让用户白扫一次码。
    """
    text = message or ""
    return any(needle in text for needle in _RELOGIN_NEEDLES)


def relogin_target(
    uid: str,
    message: str = "",
    base: str | Path | None = None,
) -> str:
    """从失败结果里取出「该去重登哪个账号」：认证文件只存一个账号，
    所以只有它是当前登录身份时才值得自动带过去，其余账号由用户在列表里点。

    `message` 目前不参与判定，保留是为了让调用方不必分支就能把整条失败结果
    交进来。返回 uid 或空串（空串 = 没有可以自动带入的目标）。
    """
    if not uid:
        return ""
    try:
        return uid if authfile.current_uid(base) == uid else ""
    except (OSError, ValueError):
        return ""


def clear_auth_for_login(base: str | Path | None = None) -> None:
    """清走认证文件，让客户端下次启动进入扫码登录页。

    调用前必须已经备份 / 采集当前账号；失败抛 OSError 由调用方决定回滚。
    """
    path = authfile.auth_path(base)
    if path.is_file():
        path.unlink()


def capture_ready(
    base: str | Path | None = None,
    expect_uid: str = "",
) -> tuple[str, vault.Credential | None]:
    """探测当前认证文件是否已有可采集的客户端原生登录快照。

    返回 `(status, cred)`：
      - `missing`：没有可读的认证文件（已登出 / 写入中间态）；
      - `plaintext`：读到了账号，但 accessToken 还不是加密信封（等客户端完成封装）；
      - `ok`：信封快照已采集进 vault（且 uid 匹配 `expect_uid`，若指定）；
      - `wrong_uid`：信封登录已采集，但 uid 不是 `expect_uid`；
      - `not_native`：采集结果连可用 token 都没有（防御性兜底，继续等）。
    """
    rec = authfile.current_record(base)
    if rec is None or not rec.get("uid"):
        return "missing", None
    auth = rec.get("auth") if isinstance(rec.get("auth"), dict) else {}
    if not authfile.is_envelope(auth.get("accessToken")):
        return "plaintext", None

    cred: vault.Credential | None = None
    try:
        cred, changed = vault.Vault.load(base).capture_current(base)
    except OSError:
        cred = None
        changed = False
        # 落盘失败不阻止把这份已读到的信封快照拿回内存（capture_current 只吞
        # save 的 OSError，走到这里说明连读取阶段都异常了）——继续等下一次事件。
    if cred is None or not cred.has_token:
        return "not_native", None
    if changed:
        applog.write(
            "INFO",
            f"native_login: 已采集账号 {cred.uid[:8]} 的客户端信封快照（source={cred.source}）",
        )
    if expect_uid and cred.uid != expect_uid:
        return "wrong_uid", cred
    return "ok", cred


def wait_for_native_login(
    base: str | Path | None = None,
    expect_uid: str = "",
    timeout: float = NATIVE_LOGIN_TIMEOUT,
    poll: float = NATIVE_LOGIN_POLL,
    on_tick=None,
    sleep=time.sleep,
    clock=time.monotonic,
) -> tuple[str, vault.Credential | None]:
    """轮询等待客户端完成原生扫码登录并采集信封快照。

    返回 `(status, cred)`：`ok` / `wrong_uid` / `timeout`。
    `on_tick(status, elapsed)` 每次轮询调用，供界面更新「等待扫码…」进度。
    """
    started = clock()
    deadline = started + max(0.0, float(timeout))
    while True:
        status, cred = capture_ready(base, expect_uid)
        if status in ("ok", "wrong_uid"):
            return status, cred
        elapsed = clock() - started
        if on_tick is not None:
            try:
                on_tick(status, elapsed)
            except Exception:  # noqa: BLE001 - 进度回调失败不影响登录等待
                pass
        if clock() >= deadline:
            return "timeout", None
        sleep(poll)


def trigger_native_login(
    base: str | Path | None = None,
    close_client=None,
    launch_client=None,
) -> TriggerOutcome:
    """保存当前账号 → 关闭客户端 → 备份并清走认证文件 → 打开客户端登录页。

    关闭 / 启动均可注入，便于离线测试。任何一步失败都尽量把客户端原样拉起；
    只有「启动登录页失败」才把备份的认证文件写回去。
    """
    # 1. 先保存当前账号：退出登录后就再也读不到它了
    try:
        vault.Vault.load(base).capture_current(base)
    except (OSError, ValueError):
        pass

    # 2. 关闭客户端（没在运行也算成功，继续下一步）
    close = close_client or closeflow.prepare_import
    try:
        outcome = close()
    except Exception as exc:  # noqa: BLE001 - 关客户端异常要翻译成界面文案
        return TriggerOutcome(False, f"关闭 WorkBuddy 失败：{type(exc).__name__}: {exc}")
    if not outcome.ok:
        return TriggerOutcome(False, f"关闭 WorkBuddy 失败：{outcome.message}")

    def _exe() -> str:
        try:
            return outcome.exe_path or winproc.resolve_client_exe(
                remembered=lambda: uistate.load_client_exe(base)
            )
        except Exception:  # noqa: BLE001 - 找不到路径按「未找到客户端」处理
            return outcome.exe_path or ""

    launch = launch_client or closeflow.restart

    def _relaunch() -> bool:
        """中止流程时把刚关掉的客户端重新拉起来；失败不抛给界面。"""
        exe = _exe()
        if not exe:
            return False
        try:
            return bool(launch(exe))
        except Exception:  # noqa: BLE001
            return False

    # 3. 备份并清走认证文件：客户端下次启动会进入登录页
    auth_p = authfile.auth_path(base)
    had_auth = auth_p.is_file()
    backup = None
    if had_auth:
        try:
            backup = authfile.backup(base=base, label="auth")
        except Exception:  # noqa: BLE001 - 备份异常同样必须中止并拉起客户端
            backup = None
    if had_auth and backup is None:
        # 备份失败不能删唯一能退回原登录态的文件；先把客户端拉起来
        _relaunch()
        return TriggerOutcome(False, "备份认证文件失败，已中止并重新打开客户端")
    try:
        if had_auth:
            auth_p.unlink()
    except OSError as exc:
        _relaunch()
        return TriggerOutcome(False, f"无法清除当前登录态：{exc}")

    # 4. 打开客户端登录页
    exe = _exe()
    launched = False
    if exe:
        try:
            launched = bool(launch(exe))
        except Exception:  # noqa: BLE001 - 按启动失败处理并恢复原登录态
            launched = False
    if not launched:
        # 起不来就把备份写回去，别让用户卡在「没有客户端也没有登录态」
        restored = False
        if backup is not None:
            try:
                auth_p.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(backup, auth_p)
                restored = True
            except OSError:
                restored = False
        if backup is None:
            state = "（此前没有认证文件可恢复）"
        elif restored:
            state = "，已恢复原登录态"
        else:
            state = "，且恢复原登录态失败，请检查备份文件"
        failed = TriggerOutcome(
            False,
            f"无法打开 WorkBuddy 客户端（{exe or '未找到客户端程序'}）{state}",
            backup=backup,
        )
        applog.write("WARNING", f"native_login: 触发客户端登录失败：{failed.message}")
        return failed
    try:
        uistate.save_client_exe(exe, base)
    except OSError:
        pass
    applog.write("INFO", "native_login: 已关闭并重新打开客户端到登录页（等待原生扫码采集）")
    return TriggerOutcome(
        True,
        "已打开客户端登录页，请在客户端中用目标账号扫码登录（本窗口会自动采集）",
        backup=backup,
        exe_path=exe,
        cleared_auth=had_auth,
        auth_path=auth_p,
    )


def restore_auth_after_cancel(
    outcome: TriggerOutcome,
    base: str | Path | None = None,
    relaunch=None,
) -> tuple[bool, str]:
    """用户放弃扫码登录时，把触发前备份的登录态放回去。

    走到这里说明认证文件已被清走（客户端此刻停在登录页）。不恢复的后果是
    用户平白多出一次登录成本：原本好好的账号被登出了，还得自己在客户端里
    重新扫一次。所以「取消」默认就要恢复，除非客户端已经自己登录成功了。

    返回 `(是否已恢复, 说明文字)`：
      - 客户端已经登录了别的账号 → 不覆盖，返回 (True, 说明)，登录态是好的；
      - 原本就没登录（`cleared_auth` 为假）→ 无事可做；
      - 有备份且写回成功 → (True, ...)；写不回去 → (False, 失败原因)。
    """
    if not outcome.cleared_auth:
        return True, ""
    if not outcome.backup or not Path(outcome.backup).is_file():
        return False, "没有可恢复的登录态备份，请在 WorkBuddy 客户端里重新扫码登录"

    # ★ 认证文件已被清走，此刻 `authfile.auth_path` 会判定回退到 CodeBuddy 旧目录；
    # 恢复必须写回触发前记下的那个路径，否则客户端读不到，等于没恢复。
    auth_p = Path(outcome.auth_path) if outcome.auth_path else authfile.auth_path(base)
    # 判断「客户端是不是已经自己登录成功了」也必须盯这个位置：用会回退的
    # `current_record(base)` 时，旧目录里残留的认证文件会被读成「已登录」，
    # 于是该恢复的登录态被跳过，用户白挨一次登出。
    rec = authfile.current_record(path=auth_p)
    if rec is not None and rec.get("uid"):
        return True, ""  # 客户端已经自己登录成功了，别用旧快照盖掉新登录

    try:
        auth_p.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(outcome.backup, auth_p)
    except OSError as exc:
        applog.write("WARNING", f"native_login: 取消后恢复登录态失败：{exc}")
        return False, f"恢复原登录态失败（{exc.strerror or exc}），请在客户端里重新扫码登录"

    applog.write("INFO", "native_login: 取消引导，已恢复触发前的登录态")
    # 恢复之后客户端还停在登录页，需要重新拉起才会读回这份登录态
    if relaunch is not None:
        exe = outcome.exe_path
        if exe:
            try:
                relaunch(exe)
            except Exception:  # noqa: BLE001 - 拉不起来不影响登录态已恢复这件事
                pass
    return True, ""


def selftest_line() -> str:
    return "native_login: 客户端原生扫码登录 / 信封采集链路就绪（不联网）"
