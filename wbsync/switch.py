"""切换登录账号 —— 备份 → 关客户端 → 搬数据 → 写认证 → 拉起。

## 为什么这一套是可能的（推翻之前的结论）

早期结论是「客户端不支持外部切换账号，只能重新登录」，依据是 asar 里
`switchAccount()` 走 `/v2/login/enterprise`（那是重新登录）以及
`file-authentication-storage` 只存当前这一份 session。

**漏掉的是**：那份 session 就是一个明文 JSON —— `workbuddy-desktop.info`，
四个顶层键 `{account, auth, accounts, allAccounts}`。既然它是文件，就能被写；
既然另一份账号的 `{account, auth}` 能被存下来（vault），就能被写回去。
客户端启动时读它、用它 —— 身份就是这么定的，不需要任何网络交互。

所以本模块干的事很朴素：**换掉那个文件里的两段 JSON**。剩下的活都是保险。
凭据来源不限明文或加密信封：客户端字段解码器对明文原样接收、下次自己重新
封装，与参考项目 `write_account_to_auth_file` 一致；`lastRefreshTime` /
`expiresIn` 与默认字段按参考实现重算补齐，并清掉客户端登出标记。

## 顺序即语义（每一步失败意味着什么）

    1. 采集当前账号  → 失败可视作无事发生（下次启动还会再采一次）
    2. 备份认证文件  → 失败**中止**：这是唯一能把登录态退回原状的东西
    3. 关闭客户端    → 失败**中止**：认证文件是客户端启动时读、运行中也可能回写，
                        热写会让两边打架，结果不可预测
    4. 同步删除状态  → 可选，失败只警告：族内一致性是锦上添花，不该阻断切换
    5. 复制会话      → 有硬失败**中止**：数据没搬成却切了身份，用户会以为"什么都没有"
    6. 补齐人格      → 失败只警告：只补目标账号缺失的文件，已存在的一概不动
    7. 合并记忆      → 失败只警告：记忆是锦上添花，不该阻断身份切换
    8. 写认证文件    → 失败则回滚（把备份写回去）并重启，用户还是原来的账号
    9. 拉起客户端    → 失败只报告：身份已经切好了，只是没自动开

## 为什么人格文件要单列一步（而设置项不用）

人格文件（SOUL / IDENTITY / USER / BOOTSTRAP）在 `user-<uid>-personal/` 下，
**按账号隔离**：切到新 uid 后客户端读的是那个账号自己的目录，缺文件就是空人格。
这是"切过去感觉设置没跟着走"的真正来源之一。

设置项 / 技能 / 界面偏好则存在 `~/.workbuddy` 根下，是这台机器共用的一份，
切换账号前后是同一份文件，搬它等于把文件写回它自己 —— 因此不列迁移项。
工作空间记忆在 `<项目目录>/.workbuddy/memory/`，跟项目目录走，与账号无关，同样不列。

人格补齐沿用账号对齐既有的"只补不覆盖"语义，并直接复用 `align.persona_dir_of`
的定位逻辑（多账号机器上 `config_items.persona_dir()` 只返回第一个，会拿错人）。
它只写入目标不存在的文件，天然不覆盖用户内容，因此无需备份。

## 与导入流程共用同一条铁律

客户端运行中一律不写库、不写认证文件。这条不因为「只改一个 json 文件」而放宽 ——
客户端在退出时会把内存里的登录态**回写**到同一个文件，谁先谁后不可控。
"""
from __future__ import annotations

import os
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import (
    accounts,
    align,
    authfile,
    closeflow,
    config_items,
    copysession,
    deletionsync,
    logwatch,
    memorymerge,
    uistate,
    vault,
    winproc,
)


@dataclass
class PersonaReport:
    """人格文件补齐结果。只补目标缺失的文件，不覆盖任何已存在的。"""

    added: list[str] = field(default_factory=list)       # 实际补入的文件名
    conflicts: list[str] = field(default_factory=list)   # 目标已有且内容不同，未覆盖
    same: list[str] = field(default_factory=list)        # 两端一致，无需动作
    warnings: list[str] = field(default_factory=list)

    @property
    def changed(self) -> bool:
        return bool(self.added)

    def summary(self) -> str:
        if not self.changed:
            return "人格文件无需补齐"
        parts = [f"补入 {len(self.added)} 个人格文件"]
        if self.conflicts:
            parts.append(f"{len(self.conflicts)} 个目标已有、未覆盖")
        return "，".join(parts)


def _persona_files(uid: str, base) -> dict[str, bytes]:
    """读一个账号的人格文件。目录定位复用 align，避免取错账号。"""
    d = align.persona_dir_of(uid, base)
    out: dict[str, bytes] = {}
    for name, _label in config_items.PERSONA_FILES:
        p = d / name
        if p.is_file():
            try:
                out[name] = p.read_bytes()
            except OSError:
                continue
    return out


def preview_persona(source_uid: str, target_uid: str, base) -> tuple[list[str], list[str]]:
    """只读预览：返回 (待补文件名, 目标已有且不同)。"""
    if not source_uid or not target_uid or source_uid == target_uid:
        return [], []
    src = _persona_files(source_uid, base)
    if not src:
        return [], []
    dst = _persona_files(target_uid, base)
    add = [name for name in src if name not in dst]
    conflict = [name for name in src if name in dst and dst[name] != src[name]]
    return add, conflict


def execute_persona(source_uid: str, target_uid: str, base) -> PersonaReport:
    """把源账号的人格文件补进目标账号：只补缺失，已存在的一概不覆盖。"""
    report = PersonaReport()
    if not source_uid or not target_uid or source_uid == target_uid:
        report.warnings.append("源账号与目标账号相同，或缺少账号，未补人格文件")
        return report
    src = _persona_files(source_uid, base)
    if not src:
        report.warnings.append("源账号没有人格文件，跳过")
        return report
    dst = _persona_files(target_uid, base)
    add = [name for name in src if name not in dst]
    report.conflicts = [name for name in src if name in dst and dst[name] != src[name]]
    report.same = [name for name in src if name in dst and dst[name] == src[name]]
    if not add:
        return report

    dst_dir = align.persona_dir_of(target_uid, base)
    try:
        dst_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        report.warnings.append(f"创建目标人格目录失败（{exc.strerror or exc}），未补人格文件")
        return report
    for name in add:
        target = dst_dir / name
        # 再查一次：扫描到写入之间目标可能被客户端补上了，此时不覆盖
        if target.exists():
            report.warnings.append(f"{name} 在写入前已出现，跳过以免覆盖")
            continue
        try:
            tmp = target.with_name(target.name + ".wbsync-tmp")
            tmp.write_bytes(src[name])
            os.replace(tmp, target)
            report.added.append(name)
        except OSError as exc:
            report.warnings.append(f"补 {name} 失败：{exc.strerror or exc}")
    return report


@dataclass
class SwitchPlan:
    """切换计划。`plan_switch` 只读，不写任何东西。"""

    target_uid: str = ""
    target_name: str = ""
    current_uid: str = ""
    current_name: str = ""
    credential: vault.Credential | None = None
    copy_plan: copysession.CopyPlan | None = None
    do_persona: bool = False
    persona_add: list[str] = field(default_factory=list)       # 待补的人格文件名
    persona_conflict: list[str] = field(default_factory=list)  # 目标已有且不同，不覆盖
    do_memory: bool = False
    memory_preview: memorymerge.MergeReport | None = None
    # 是否把各账号的删除标记同步成一致（族内任一份删除 → 其余副本一起软删）
    sync_delete: bool = False
    deletion_plan: deletionsync.DeletionPlan | None = None
    # 阻止执行的原因（空串 = 可以执行）
    block_reason: str = ""
    warnings: list[str] = field(default_factory=list)
    restart: bool = True

    @property
    def ready(self) -> bool:
        return not self.block_reason

    @property
    def same_account(self) -> bool:
        return bool(self.current_uid) and self.current_uid == self.target_uid

    def steps(self) -> list[str]:
        """给确认页用的人话步骤列表。"""
        out = [f"关闭 WorkBuddy（当前登录：{self.current_name or '未识别'}）"]
        if self.sync_delete and self.deletion_plan is not None and self.deletion_plan.count:
            out.append(
                f"同步软删除 {self.deletion_plan.count} 条已删除会话"
                f"（{self.deletion_plan.families} 个会话族，各账号存留一致）"
            )
        if self.copy_plan is not None and self.copy_plan.copyable:
            out.append(f"复制 {len(self.copy_plan.copyable)} 条会话到「{self.target_name}」")
        if self.do_persona and self.persona_add:
            out.append(f"补齐 {len(self.persona_add)} 个人格文件到「{self.target_name}」")
        if self.do_memory:
            out.append(f"合并长期记忆到「{self.target_name}」")
        out.append(f"把登录身份写成「{self.target_name}」")
        out.append("重新启动 WorkBuddy" if self.restart else "不再自动启动（请稍后手动打开 WorkBuddy）")
        return out


@dataclass
class SwitchReport:
    """切换结果。"""

    ok: bool = False
    target_uid: str = ""
    target_name: str = ""
    current_uid: str = ""
    auth_backup: Path | None = None
    auth_written: bool = False
    # 写后校验：认证文件写成功 ≠ 客户端真的跟随（实测客户端会把身份写回原账号）
    # None = 未校验（未重启 / 未启动）；True = 跟随；False = 未跟随
    identity_followed: bool | None = None
    observed_uid: str = ""
    # 客户端日志里查到了服务端吊销 / 刷新被拒的证据。
    # True 时「未跟随」的原因就不是写入错误，也不能靠重试解决 —— 必须重登。
    revoked: bool = False
    copy_report: copysession.CopyReport | None = None
    deletion_report: deletionsync.DeletionReport | None = None
    persona_report: PersonaReport | None = None
    memory_report: memorymerge.MergeReport | None = None
    restarted: bool = False
    error: str = ""
    warnings: list[str] = field(default_factory=list)

    def summary(self) -> str:
        if not self.ok:
            return self.error or "切换未完成"
        if self.identity_followed is False:
            if self.revoked:
                # 说清是服务端吊销：用户照做的是「重登一次」，不是「再切一次」。
                parts = [
                    f"登录身份已写入「{self.target_name}」，"
                    "但该会话被服务端吊销，客户端已退回原账号"
                ]
            else:
                parts = [f"登录身份已写入「{self.target_name}」，但客户端未跟随"]
        else:
            parts = [f"已切换到「{self.target_name}」"]
        if self.copy_report is not None and self.copy_report.copied:
            parts.append(f"复制 {len(self.copy_report.copied)} 条会话")
        if self.deletion_report is not None and self.deletion_report.marked:
            parts.append(f"同步删除 {self.deletion_report.marked} 条会话")
        if self.persona_report is not None and self.persona_report.changed:
            parts.append(f"补齐 {len(self.persona_report.added)} 个人格文件")
        if self.memory_report is not None and self.memory_report.changed:
            parts.append("已合并长期记忆")
        if not self.restarted:
            parts.append("请手动启动 WorkBuddy")
        return "，".join(parts)


def credential_block_reason(cred: vault.Credential) -> str:
    """目标凭据不能写回认证文件时的统一说明（计划与执行层共用）。

    对齐参考项目：明文与加密信封都可写回；只有「没有 access token」或
    「刷新已被服务端拒绝（needs_relogin）」才拦，并给出可直接照做的重登指引。
    """
    if cred.needs_relogin:
        detail = f"（{cred.needs_relogin_reason}）" if cred.needs_relogin_reason else ""
        return (
            f"目标账号「{cred.nickname or cred.uid[:8]}」的登录凭据已被服务端拒绝{detail}，"
            "自动刷新无法恢复。\n"
            "请先在 WorkBuddy 客户端内用该账号重新扫码登录一次"
            "（可点切换向导里的「在客户端扫码登录…」），登录后会自动采集新凭据。"
        )
    return (
        f"目标账号的凭据缺少可用的 accessToken（来源：{cred.source_text}，"
        f"凭据形态：{cred.token_form}），无法写入认证文件。\n"
        "请先在 WorkBuddy 客户端内用该账号扫码登录一次"
        "（可点切换向导里的「在客户端扫码登录…」），登录后会自动采集凭据。"
    )


def plan_switch(
    target_uid: str,
    copy_cids: list[str] | None = None,
    do_persona: bool = False,
    do_memory: bool = False,
    base: str | Path | None = None,
    restart: bool = True,
    copy_all: bool = False,
    sync_delete: bool = False,
) -> SwitchPlan:
    """算出一份切换计划。**只读**（人格与记忆合并只做 dry-run 预览）。

    `copy_cids` 非空 = 复制这些会话；`copy_all=True` = 复制源账号全部会话；
    两者都不给 = 不复制。`sync_delete=True` = 同时把族内已删除的副本一起软删，
    并让复制阶段跳过这些会话（否则删除会在下次切换时被带回来）。
    """
    plan = SwitchPlan(
        target_uid=target_uid,
        restart=restart,
        do_persona=do_persona,
        do_memory=do_memory,
        sync_delete=sync_delete,
    )
    labels = accounts.AccountLabels.load(base)
    plan.target_name = labels.label(target_uid) if target_uid else ""
    # 当前登录身份必须与界面同一口径：走 detect_primary_uid 的时间戳仲裁结果
    # （labels.primary_uid），不再直读认证文件。认证文件与客户端快照可能分叉，
    # 直读会把「快照才是真身、认证文件滞后」的目标账号误判成 same_account
    # 而拒绝切换（实测：界面显示克里斯蒂娜，认证文件停在元东，导致元东切不过去）。
    # 认证文件只作仲裁无结果时的兜底。
    plan.current_uid = labels.primary_uid or authfile.current_uid(base)
    plan.current_name = labels.label(plan.current_uid) if plan.current_uid else ""

    if not target_uid:
        plan.block_reason = "未选择目标账号"
        return plan

    # 「目标就是当前账号」先判：这种情况不需要凭据，也不需要任何动作
    if plan.same_account:
        plan.block_reason = "目标账号就是当前登录账号，无需切换"
        return plan

    store = vault.Vault.load(base)
    plan.credential = store.get(target_uid)
    if plan.credential is None:
        plan.block_reason = (
            "本机没有该账号的登录凭据，无法切换。\n"
            "请先在 WorkBuddy 客户端内用该账号扫码登录一次（本工具会自动采集凭据），"
            "或点「添加账号 → 在客户端扫码登录」；登录完成后该账号即成为当前登录身份。"
        )
        return plan
    if not plan.credential.can_switch:
        plan.block_reason = credential_block_reason(plan.credential)
        return plan

    if copy_cids or copy_all:
        plan.copy_plan = copysession.plan_copy(
            target_uid=target_uid,
            source_uid=plan.current_uid,
            cids=None if copy_all else copy_cids,
            base=base,
            # 删除同步打开时，复制阶段必须绕开已删除的族，否则删了又回来
            skip_deleted_family=sync_delete,
        )
        plan.warnings.extend(plan.copy_plan.warnings)
        if plan.copy_plan.same_account:
            plan.copy_plan = None
        else:
            # 与切换对话框预览同口径：目标账号已有同一段对话的旧版本时，
            # 把增量追加进那条，不再新建第二条会话。
            align.annotate_appends(plan.copy_plan, target_uid, base)

    if sync_delete:
        plan.deletion_plan = deletionsync.plan_sync(base)
        plan.warnings.extend(plan.deletion_plan.warnings)

    if do_persona:
        plan.persona_add, plan.persona_conflict = preview_persona(
            plan.current_uid, target_uid, base
        )
        if not plan.current_uid:
            plan.warnings.append("未识别当前登录账号，无法预览人格文件补齐")

    if do_memory:
        plan.memory_preview = memorymerge.merge(
            plan.current_uid, target_uid, base=base, dry_run=True
        )
        plan.warnings.extend(plan.memory_preview.warnings)

    if not authfile.auth_path(base).is_file():
        plan.block_reason = f"找不到认证文件：{authfile.auth_path(base)}"
    return plan


def execute_switch(
    plan: SwitchPlan,
    base: str | Path | None = None,
    progress=None,
) -> SwitchReport:
    """执行切换。会先关闭客户端；任一致命失败都返回 ok=False 并说明停在哪一步。"""
    report = SwitchReport(
        target_uid=plan.target_uid,
        target_name=plan.target_name,
        current_uid=plan.current_uid,
        warnings=list(plan.warnings),
    )
    # 写后校验的基线：切换前客户端快照的写入时刻。重启后若快照晚于它，
    # 说明客户端真的重新渲染过、认过一次身份，才拿它来判跟随结果。
    _snap_before = accounts.read_snapshot(base)
    base_snap_at = _snap_before.saved_at if _snap_before is not None else 0
    if not plan.ready:
        report.error = plan.block_reason or "计划不可执行"
        return report

    # ---- 进度口径：先说「第几步 / 共几步」，再说这一步在做什么
    #
    # 原先只报「正在关闭 WorkBuddy…」，用户既不知道后面还有几件事，也不知道
    # 卡在了哪一件。步数按这份计划实际会做的事算，不写死 —— 不复制会话时
    # 报「3/7」而实际只有 6 步，比不报还糟。
    # 步数 = 固定四步（采集凭据 / 备份认证 / 关客户端 / 写身份）+ 可选四步
    #
    # 删除同步的计划在 `plan_switch` 里已经算好；这里再兜一次「执行时才拿到计划」
    # 的情形，让步数与实际 `say()` 的次数始终对得上。
    deletion_plan = plan.deletion_plan
    if plan.sync_delete and deletion_plan is None:
        deletion_plan = deletionsync.plan_sync(base)
    do_delete_sync = bool(plan.sync_delete and deletion_plan is not None and deletion_plan.count)

    total = 4 + (1 if plan.restart else 0)
    total += 1 if (plan.copy_plan is not None and plan.copy_plan.copyable) else 0
    total += 1 if do_delete_sync else 0
    total += 1 if (plan.do_persona and plan.persona_add) else 0
    total += 1 if plan.do_memory else 0
    step_no = 0

    def emit(text: str) -> None:
        if progress is not None:
            progress(text)

    def say(text: str) -> None:
        """推进到下一步。"""
        nonlocal step_no
        step_no = min(step_no + 1, total)
        emit(f"{step_no}/{total} {text}")

    def note(text: str) -> None:
        """同一步内的细粒度进度（复制第几条、等了几秒），不推进步号。"""
        emit(f"{step_no}/{total} {text}")

    # ---- 1. 采集当前账号（保证"还能切回去"）
    say("采集当前账号凭据…")
    store = vault.Vault.load(base)
    try:
        store.capture_current(base)
    except OSError as exc:
        report.warnings.append(f"当前账号凭据采集失败（不影响本次切换）：{exc}")

    # capture_current 可能刚把客户端最新凭据合并进目标条目（例如客户端当前
    # 登录的就是目标账号，或刚刷新过）：重新取一次，别用计划阶段的旧快照。
    cred = store.get(plan.target_uid) or plan.credential
    if cred is None:
        report.error = "目标账号凭据已丢失，请重新采集后再试"
        return report
    if not cred.can_switch:
        # 执行层兜底：失效标记 / 缺 token 的凭据不写认证文件。
        report.error = credential_block_reason(cred)
        return report

    # ---- 2. 备份认证文件（唯一能退回原状的凭据）
    say("备份认证文件…")
    report.auth_backup = authfile.backup(base=base, label="auth")
    if report.auth_backup is None:
        report.error = "备份认证文件失败，已中止（这是唯一能退回原状的凭据）"
        return report

    # ---- 3. 关闭客户端
    say("关闭 WorkBuddy…")
    outcome = closeflow.prepare_import(
        progress=(
            (lambda used, left: note(f"等待 WorkBuddy 退出… {used:.0f}s，剩 {left} 个进程"))
            if progress
            else None
        )
    )
    if not outcome.ok:
        report.error = f"关闭 WorkBuddy 失败：{outcome.message}。已中止，数据与登录态均未改动。"
        return report

    try:
        # ---- 4. 同步删除状态（族内一致性；失败只警告）
        if do_delete_sync and deletion_plan is not None:
            say(f"同步 {deletion_plan.count} 条已删除会话…")
            try:
                report.deletion_report = deletionsync.execute_sync(deletion_plan, base=base)
                report.warnings.extend(report.deletion_report.warnings)
                if not report.deletion_report.ok:
                    report.warnings.append(
                        f"删除同步未完成（已继续切换）：{report.deletion_report.error}"
                    )
            except (OSError, RuntimeError) as exc:
                report.warnings.append(f"删除同步失败（已跳过）：{exc}")

        # ---- 5. 复制会话（有硬失败就中止，别让用户切过去发现"什么都没有"）
        to_copy = copysession.copy_items(plan.copy_plan) if plan.copy_plan else []
        if to_copy:
            say(f"复制 {len(to_copy)} 条会话…")
            report.copy_report = copysession.execute_copy(
                plan.copy_plan,
                base=base,
                progress=(lambda done, total_, label: note(label)) if progress else None,
            )
            report.warnings.extend(report.copy_report.warnings)
            hard = [
                (cid, msg)
                for cid, msg in report.copy_report.failed
                if cid in ("workbuddy.db", "edge-sync-mapping")
            ]
            if hard:
                report.error = (
                    "会话复制失败，已在写入登录身份之前中止（你仍是原账号登录）。\n"
                    + "；".join(f"{m}" for _c, m in hard)
                )
                return report
            if not report.copy_report.copied and plan.copy_plan.copyable:
                report.warnings.append("没有会话被实际复制，其余步骤照常执行")

        # ---- 6. 补齐人格文件（只补缺失，失败只警告）
        if plan.do_persona and plan.persona_add:
            say(f"补齐 {len(plan.persona_add)} 个人格文件…")
            try:
                report.persona_report = execute_persona(
                    plan.current_uid, plan.target_uid, base
                )
                report.warnings.extend(report.persona_report.warnings)
            except (OSError, ValueError) as exc:
                report.warnings.append(f"人格文件补齐失败（已跳过）：{exc}")

        # ---- 7. 合并长期记忆（失败只警告）
        if plan.do_memory:
            say("合并长期记忆…")
            try:
                report.memory_report = memorymerge.merge(
                    plan.current_uid, plan.target_uid, base=base
                )
                report.warnings.extend(report.memory_report.warnings)
            except (OSError, ValueError) as exc:
                report.warnings.append(f"记忆合并失败（已跳过）：{exc}")

        # ---- 8. 写认证文件
        say("写入登录身份…")
        # 单账号快照：account / auth 按参考实现补齐默认字段、重算有效期；
        # accounts / allAccounts 只放目标账号；明文与加密信封都原样写回。
        record: dict = {
            "uid": cred.uid,
            "nickname": cred.nickname,
            "domain": cred.domain,
            "account": cred.account,
            "auth": cred.auth,
        }
        doc = authfile.build_document(record)
        try:
            authfile.write_document(doc, path=authfile.auth_path(base), expect_uid=cred.uid)
        except authfile.AuthWriteError as exc:
            _rollback(report, base)
            report.error = f"{exc}。已回滚到原来的登录账号。"
            return report
        report.auth_written = True

        # 切过去之后，目标账号就是"当前账号"了，顺手更新一次采集
        try:
            store.capture_current(base)
        except OSError:
            pass
    finally:
        # ---- 9. 无论成败都尝试拉起客户端：用户不能因为我们出错而失去客户端
        if plan.restart:
            say("重新启动 WorkBuddy…")
            # 切换前若客户端已被关掉（例如先在工具里修库、或上次没拉起来），
            # outcome.exe_path 会取不到进程映像而为空。兜回记忆里的启动器路径，
            # 与 align.py 同一套口径，别让用户切完身份却停在「客户端没了」的状态。
            exe = outcome.exe_path or winproc.resolve_client_exe(
                remembered=lambda: uistate.load_client_exe(base)
            )
            report.restarted = closeflow.restart(exe)
            if report.restarted and exe:
                uistate.save_client_exe(exe, base)
            if not report.restarted:
                report.warnings.append(
                    f"自动启动失败，请手动打开：{exe or '（未能定位 WorkBuddy.exe）'}"
                )

    report.ok = report.auth_written

    # ---- 10. 写后校验：认不认这份身份，客户端重启后自己说了算
    # 认证文件写成功不等于切换成功 —— 实测客户端重启后会用自己缓存的会话
    # 把身份写回原账号（快照晚于认证文件）。只读回看，绝不改文件。
    if report.ok and plan.restart and report.restarted:
        # 判定起点要早于重启：吊销可能发生在写入之前那一瞬（客户端启动即刷新）。
        since_revoked = datetime.now(timezone.utc) - timedelta(seconds=5)
        observed = _verify_followed(base, plan.target_uid, timeout=8.0)
        report.observed_uid = observed
        if observed is None:
            # 客户端迟迟没回写快照 —— 无法自动确认，如实说明，不谎报成功
            report.identity_followed = None
            note = logwatch.revocation_note(since_revoked, base)
            report.revoked = bool(note)
            if note:
                # 有日志证据时把话说准：是服务端吊销，不是「客户端没跟上」。
                report.warnings.append(note + "请重新在客户端里用目标账号扫码登录一次。")
            else:
                report.warnings.append(
                    "认证文件已写好，但客户端尚未回写登录快照，无法自动确认它是否已经跟随。"
                    "请打开客户端后在右上角核对当前账号；若不是「" + plan.target_name + "」，"
                    "完全退出后重新打开一次。"
                )
        else:
            report.identity_followed = observed == plan.target_uid
            if not report.identity_followed:
                note = logwatch.revocation_note(since_revoked, base)
                report.revoked = bool(note)
                if note:
                    # 最容易被误诊的一类：写入正确、客户端也读了，但会话被服务端
                    # 吊销后客户端退回上一个可用身份。笼统说「被缓存覆盖」会把
                    # 用户引向反复切换，而正解只有一次：去客户端重新扫码登录。
                    report.warnings.append(
                        note
                        + "客户端因此退回「"
                        + _label_of(observed, base)
                        + "」。请在 WorkBuddy 客户端里用「"
                        + plan.target_name
                        + "」重新扫码登录一次，不要再重复切换。"
                    )
                else:
                    report.warnings.append(
                        "客户端重启后的登录身份仍是「"
                        + _label_of(observed, base)
                        + "」，未跟随本次切换：认证文件已写好，但被客户端自己的会话缓存覆盖。"
                        "请完全退出客户端后重新打开；若仍是原账号，需在该账号下重新登录一次。"
                    )
    return report


def _verify_followed(base, target_uid: str, timeout: float = 8.0) -> str | None:
    """等客户端重启后"表态"，再回读它实际认的账号。只读。

    ★ 为什么不能写完立刻读：客户端是异步拉起的，重启后要几秒才回写骨架快照。
      此刻若直接读，快照还是切换前的旧值，按时间戳仲裁会误判成"跟随成功"——
      等于给没生效的切换盖章。必须等快照写入时刻超过认证文件，才算客户端表态。

    返回：
      - target_uid / 其它 uid：客户端已表态，认的是谁
      - None：等待窗口内客户端没回写快照，无法确认（不猜、不谎报）
    """
    try:
        auth_ms = int(authfile.auth_path(base).stat().st_mtime * 1000)
    except OSError:
        auth_ms = 0
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        snap = accounts.read_snapshot(base)
        # 快照晚于认证文件 = 客户端启动后确实重新写过身份，可以据此判定
        if snap is not None and snap.uid and snap.saved_at > auth_ms:
            return accounts.detect_primary_uid(base, snapshot=snap)
        time.sleep(0.4)
    return None


def _label_of(uid: str, base) -> str:
    """uid → 显示名（给告警文案用；读不到就回退到 uid 前缀）。"""
    if not uid:
        return "原账号"
    try:
        name = accounts.AccountLabels.load(base).label(uid)
    except Exception:  # noqa: BLE001 - 告警文案不该反过来让切换失败
        name = ""
    return name or uid[:8]


def _rollback(report: SwitchReport, base) -> None:
    """把备份的认证文件写回原位。尽力而为，失败要明说。"""
    if report.auth_backup is None:
        report.warnings.append("没有可用的认证文件备份，登录态可能停在未知状态")
        return
    import shutil

    try:
        shutil.copy2(report.auth_backup, authfile.auth_path(base))
    except OSError as exc:
        report.warnings.append(f"回滚认证文件失败：{exc.strerror or exc}")
        return
    if authfile.current_uid(base) != report.current_uid:
        report.warnings.append("回滚后当前账号与切换前不一致，请检查 WorkBuddy 登录状态")


def selftest_line(base: str | Path | None = None) -> str:
    store = vault.Vault.load(base)
    if not store:
        return "switch: 无已存凭据（需先在客户端内为各账号扫码登录一次）"
    current = authfile.current_uid(base)
    others = [u for u in store.uids() if u != current]
    ready = [
        u for u in others
        if store.get(u) is not None and store.get(u).can_switch
    ]
    blocked = [
        u for u in others
        if store.get(u) is not None and store.get(u).needs_relogin
    ]
    return (
        f"switch: 接口就绪, 可切换目标 {len(ready)} 个"
        + (f"（需重新登录 {len(blocked)} 个）" if blocked else "")
        + f", 当前 {current[:8] or '未知'}"
    )
