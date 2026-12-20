"""Buddy-atlas 会话与配置同步工具 —— 入口。

会话：盘点只读，导入写三件套，需先退出客户端。
配置：设置项 / 人格文件 / 技能包，三方比对，冲突需人工拍板。

打包成 exe 后没有控制台，任何未捕获异常都会表现为「窗口一闪就没了」。
所以这里挂了崩溃日志钩子，并提供 `--selftest` 用于验证打包完整性。
"""
from __future__ import annotations

import sys
import traceback
from datetime import datetime, timedelta, timezone
from pathlib import Path

from wbsync import __version__
from wbsync import applog


def _log_dir() -> Path:
    return Path.home() / ".workbuddy"


def _write_log(name: str, text: str) -> Path:
    out = _log_dir() / name
    try:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text, encoding="utf-8")
    except OSError:
        pass
    return out


def _install_crash_log() -> None:
    """未捕获异常写日志 + 弹窗。没有这一步，exe 崩溃时用户拿不到任何线索。"""

    def hook(exc_type, exc, tb) -> None:
        if issubclass(exc_type, KeyboardInterrupt):
            sys.__excepthook__(exc_type, exc, tb)
            return
        detail = "".join(traceback.format_exception(exc_type, exc, tb))
        path = _write_log("wbsync-crash.log", detail)
        # 同时进当天运行日志：崩溃日志每次覆盖，用户导出「近 7 天」时
        # 前面几次的崩溃就没了，只留最后一次不够看出「反复崩」这个特征
        applog.record_exception(exc_type, exc, tb)
        try:
            from PySide6.QtWidgets import QApplication, QMessageBox

            if QApplication.instance() is not None:
                QMessageBox.critical(
                    None,
                    "程序异常",
                    f"{exc_type.__name__}: {exc}\n\n详细信息已写入：\n{path}",
                )
        except Exception:  # noqa: BLE001 - 崩溃处理本身不能再崩
            pass

    sys.excepthook = hook


def _run_version() -> int:
    """打印版本号。

    打包成 windowed exe 后 sys.stdout 可能为 None，直接 print 会抛
    AttributeError（表现为窗口一闪而过），所以先判空再兜异常，
    同时把版本写一份文件，保证在任何启动方式下都能查到。
    """
    text = f"Buddy-atlas {__version__}"
    path = _write_log("wbsync-version.txt", text + "\n")
    out = sys.stdout
    if out is not None:
        try:
            print(text)
            # 这行刻意用 ASCII：windowed exe 的 stdout 按 UTF-8 写出，
            # 而 Windows 控制台按 GBK 解码，中文提示在此处必然乱码。
            print(f"written: {path}")
        except (OSError, ValueError, AttributeError):
            pass
    return 0


def _run_selftest() -> int:
    """验证打包后关键依赖是否齐全。结果写文件（exe 无控制台）。"""
    lines: list[str] = []
    ok = True

    try:
        import sqlite3
        import zipfile  # noqa: F401

        lines.append(f"sqlite3: {sqlite3.sqlite_version}")
    except Exception:
        ok = False
        lines.append("sqlite3 FAILED:\n" + traceback.format_exc())

    # 线程池：会话复制靠它并行搬正文。wbsync.spec 的 excludes 里一旦把
    # concurrent 排掉，这里会立刻 FAILED —— 而不是等到用户点「复制会话」才炸。
    try:
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=2) as _pool:
            _total = sum(_pool.map(len, ["ab", "cde"]))
        if _total != 5:
            raise AssertionError(f"线程池结果异常：{_total}")
        lines.append("threads: 线程池可用（会话复制依赖）")
    except Exception:
        ok = False
        lines.append("threads FAILED:\n" + traceback.format_exc())

    try:
        from wbsync import config_items, importlog, inventory, sidebar

        inv = inventory.build(with_fingerprint=False)
        lines.append(f"inventory: {inv.total} 条会话, 数据库 {inv.db_path}")
        lines.append(f"config: {len(config_items.discover())} 项配置")
        lines.append(f"sidebar: {len(inv.sidebar_info.snapshots)} 份快照, 可见 {len(inv.visible)} 条")
        # 单独验一次导入记录：它是「导入后能否立刻看到」的关键，缺了会表现成导入失败
        lines.append(f"importlog: {len(importlog.pending_cids())} 条待确认")

        # 进程控制走 ctypes，打包环境最容易在这里出岔子（漏 DLL / 结构体对齐）
        from wbsync import winproc

        procs = winproc.find_by_stem()
        exe = winproc.primary_exe()
        lines.append(f"winproc: 枚举正常, 客户端进程 {len(procs)} 个")
        lines.append(f"winproc: exe={'（未运行）' if not exe else exe}")

        # 备份扫描：清理入口依赖它，目录遍历在打包环境里必须能跑
        from wbsync import guard as _guard

        backups = _guard.scan_backups()
        lines.append(
            f"backup: {len(backups)} 份, "
            f"{_guard.backup_total_bytes(backups) / 1048576:.1f} MB"
        )

        # 指纹缓存：命中判据靠 st_mtime_ns，打包环境里若 stat 不可用会静默退化
        from wbsync import fpcache as _fpcache

        cache = _fpcache.open_cache()
        lines.append(
            f"fpcache: {cache.total} 条, 文件 {cache.path.name}"
            + ("（可写）" if cache.path.parent.parent.is_dir() else "（目录缺失）")
        )

        # 物理删除：只读探测库与关联表，确认接口在打包环境里能跑
        from wbsync import purge as _purge

        lines.append(_purge.selftest_line())

        # 本地恢复：只读探测 sessions.deleted_at，确认「可恢复 N 条」算得出来
        from wbsync import restore as _restore

        lines.append(_restore.selftest_line())

        # 折叠偏好：只读不写 —— 自检不应该改用户的界面状态
        from wbsync import uistate as _uistate

        _collapsed = _uistate.load_collapsed()
        lines.append(f"uistate: 折叠偏好可读（当前收起 {len(_collapsed)} 组）")

        # 工作空间重映射：只读扫描，不碰任何数据
        from wbsync import rehome as _rehome

        lines.append(_rehome.selftest_line())

        # 映射记忆：只读探测文件是否存在 / 能否解析，不写记忆
        from wbsync import cwd_map as _cwd_map

        m = _cwd_map.load_map()
        lines.append(f"cwd_map: 记忆文件 {_cwd_map._map_path().name}, 已存 {len(m)} 条")

        # 账号切换链路：认证文件 / 凭据库 / 会话复制 / 记忆合并
        # 全部**只读探测** —— 自检绝不能改登录态，那是最不能碰的东西
        from wbsync import authfile as _authfile
        from wbsync import copysession as _copysession
        from wbsync import deletionsync as _deletionsync
        from wbsync import memorymerge as _memorymerge
        from wbsync import switch as _switch
        from wbsync import vault as _vault

        lines.append(_authfile.selftest_line())
        # 认证文档组装探针：单账号快照 + 默认字段补齐 + 过期时间重算。
        # 纯内存，不碰真实认证文件（切号写文件的形态正确性是硬要求）。
        _doc_probe = _authfile.build_document(
            {
                "uid": "probe-uid",
                "nickname": "探针",
                "domain": "www.workbuddy.cn",
                "account": {"uid": "probe-uid", "nickname": "探针"},
                "auth": {"accessToken": "at", "refreshToken": "rt", "expiresAt": 4102444800000},
            }
        )
        if (
            _doc_probe["account"].get("lastLogin") is not True
            or _doc_probe["account"].get("type") != "personal"
            or len(_doc_probe.get("accounts") or []) != 1
            or _doc_probe["accounts"][0].get("uid") != "probe-uid"
            or _doc_probe.get("allAccounts") != _doc_probe.get("accounts")
            or _doc_probe["auth"].get("accessToken") != "at"
            or _doc_probe["auth"].get("refreshToken") != "rt"
            or "scope" not in _doc_probe["auth"]
            or "sessionState" not in _doc_probe["auth"]
            or _doc_probe["auth"].get("lastRefreshTime", 0) <= 0
        ):
            raise RuntimeError(f"认证文档组装探针异常：{_doc_probe}")
        # AES-256-GCM 信封解密自检（NIST 向量，不启动客户端）
        from wbsync import atreast as _atreast

        lines.append(_atreast.selftest_line())
        lines.append(_vault.selftest_line())
        lines.append(_copysession.selftest_line())
        # 云端映射库修复：只读自检，报出旧版并发写库留下的损坏并在界面给出入口
        from wbsync import edgerepair as _edgerepair

        lines.append(_edgerepair.selftest_line())
        lines.append(_deletionsync.selftest_line())
        lines.append(_memorymerge.selftest_line())
        lines.append(_switch.selftest_line())

        # 原生扫码登录与本地采集：产物的后台模块清单
        from wbsync import native_login as _native_login

        lines.append(_native_login.selftest_line())

        # 原生登录的离线探针：只碰临时目录，不读真实认证文件、不启动客户端。
        # 守两条底线 —— ①明文凭据不会被当成可采集的信封快照；
        # ②取消引导时登录态能恢复到「触发前那个路径」（认证文件清走后
        #   auth_path 会回退到 CodeBuddy 旧目录，恢复写错地方等于没恢复）。
        import json as _json_nl
        import tempfile as _tempfile_nl

        _env_nl = {"$wbEncrypted": 1, "envelope": "QUJD"}
        with _tempfile_nl.TemporaryDirectory() as _tmp_nl:
            _home_nl = Path(_tmp_nl)
            _ap_nl = _home_nl / ".workbuddy" / "auth" / "workbuddy-desktop.info"
            _ap_nl.parent.mkdir(parents=True, exist_ok=True)
            _ap_nl.write_text(
                _json_nl.dumps({"account": {"uid": "selftest-uid"},
                                "auth": {"accessToken": _env_nl}}),
                encoding="utf-8",
            )
            _st_ok, _cred_nl = _native_login.capture_ready(_home_nl)
            if _st_ok != "ok" or _cred_nl is None or not _cred_nl.is_native_session:
                raise RuntimeError(f"原生登录采集探针异常：status={_st_ok}")
            _before_nl = _ap_nl.read_bytes()
            _out_nl = _native_login.trigger_native_login(
                _home_nl,
                close_client=lambda: type(
                    "O", (), {"ok": True, "exe_path": "", "message": ""}
                )(),
                launch_client=lambda _e: True,
            )
            if not _out_nl.ok or not _out_nl.cleared_auth or _out_nl.auth_path is None:
                raise RuntimeError(f"原生登录触发探针异常：{_out_nl.message}")
            _restored_nl, _why_nl = _native_login.restore_auth_after_cancel(
                _out_nl, _home_nl
            )
            if not _restored_nl or not _ap_nl.is_file() or _ap_nl.read_bytes() != _before_nl:
                raise RuntimeError(f"取消后恢复登录态失败：{_why_nl or '内容不一致'}")
            _ap_nl.write_text(
                _json_nl.dumps({"account": {"uid": "selftest-uid"},
                                "auth": {"accessToken": "plain-rt"}}),
                encoding="utf-8",
            )
            _st_plain, _ = _native_login.capture_ready(_home_nl)
            if _st_plain != "plaintext":
                raise RuntimeError(f"明文凭据被误判为信封快照：status={_st_plain}")
        lines.append("native_login: 信封采集 / 取消后恢复原路径 就绪（临时目录探针）")

        # 官方登录与一键签到：产物级自检要能证明这两个后台模块被打进 exe
        from wbsync import checkin as _checkin
        from wbsync import credits_refresh as _credits_refresh
        from wbsync import official_login as _official_login
        from wbsync import tokenrefresh as _tokenrefresh

        lines.append(_official_login.selftest_line())
        lines.append(_checkin.selftest_line())
        lines.append(_credits_refresh.selftest_line())
        lines.append(_tokenrefresh.selftest_line())

        # 新「添加账号」交互守卫：必须有官方 OAuth 登录（主路径）、从客户端导入、
        # 导入备份文件三种方式；OAuth 不再是实验性入口。打包后源码不在磁盘上，
        # 只能检查类上的方法与方式常量，并配离线临时目录探针验证凭据入库逻辑。
        if getattr(_official_login, "EXPERIMENTAL", False):
            raise RuntimeError(
                "official_login 仍标记为实验性链路：主路径定位要求移除实验性标记"
            )
        from wbsync.ui import add_account_dialog as _aa_probe
        from wbsync.ui import import_accounts_dialog as _ia_probe
        from wbsync.ui import main_window as _mw_probe
        from wbsync.ui import switch_dialog as _sd_probe

        _aa_cls = getattr(_aa_probe, "AddAccountDialog", None)
        _ways = (
            getattr(_aa_cls, "oauth", None),
            getattr(_aa_cls, "client", None),
            getattr(_aa_cls, "backup", None),
        )
        if _ways != ("oauth", "client", "backup"):
            raise RuntimeError(f"添加账号三种方式未就绪：{_ways}")
        _mw_cls = getattr(_mw_probe, "MainWindow", object())
        _missing_mw = [
            name
            for name in (
                "_add_account",
                "_official_login",
                "_import_from_client",
                "_import_account_backup",
            )
            if not hasattr(_mw_cls, name)
        ]
        if _missing_mw:
            raise RuntimeError(f"主窗口添加账号入口不完整：{_missing_mw}")
        _sd_cls = getattr(_sd_probe, "SwitchAccountDialog", object())
        if not hasattr(_sd_cls, "_on_official_login"):
            raise RuntimeError("切换向导缺少官方 OAuth 登录入口")
        if not hasattr(getattr(_ia_probe, "ImportAccountsDialog", object()), "load_text"):
            raise RuntimeError("导入账号备份对话框未就绪")

        # 离线探针：备份解析 / 导入（参考项目数组、vault 字典格式）与从客户端导入。
        # 仅使用临时目录，不触碰真实凭据库。
        import json as _json_aa
        import tempfile as _tempfile_aa
        import time as _time_aa

        _now_aa = int(_time_aa.time() * 1000)
        with _tempfile_aa.TemporaryDirectory() as _tmp_aa:
            _home_aa = Path(_tmp_aa)
            from wbsync import vault as _vault_probe

            _backup_arr = _json_aa.dumps(
                [
                    {
                        "id": "b1",
                        "uid": "bak-uid-1",
                        "nickname": "备份号",
                        "access_token": "AT-BAK",
                        "refresh_token": "RT-BAK",
                        "expiresAt": _now_aa + 86400000,
                        "refreshExpiresAt": _now_aa + 864000000,
                        "profile_raw": {"uid": "bak-uid-1", "nickname": "备份号"},
                    },
                    {"id": "b2", "uid": "bak-uid-2", "nickname": "无令牌"},
                ]
            )
            _previews = _vault_probe.preview_account_backup(_backup_arr)
            if (
                len(_previews) != 2
                or not _previews[0].importable
                or _previews[1].importable
            ):
                raise RuntimeError(f"备份预览探针异常：{_previews}")
            _store_aa = _vault_probe.Vault(path=_home_aa / "v1.json", entries={})
            _res_aa = _store_aa.import_account_backup(_backup_arr)
            if (
                _res_aa.imported != 1
                or _res_aa.skipped != 1
                or _store_aa.get("bak-uid-1") is None
            ):
                raise RuntimeError(f"参考项目备份导入探针异常：{_res_aa}")
            # 同 uid 覆盖并清除 needs_relogin
            _old_aa = _store_aa.get("bak-uid-1")
            _old_aa.needs_relogin = True
            _old_aa.needs_relogin_reason = "code=12153"
            _vault_bak = _json_aa.dumps(
                {
                    "version": 1,
                    "accounts": {
                        "bak-uid-1": {
                            "uid": "bak-uid-1",
                            "nickname": "新备份",
                            "account": {"uid": "bak-uid-1"},
                            "auth": {
                                "accessToken": "AT-NEW",
                                "refreshToken": "RT-NEW",
                                "expiresAt": _now_aa + 172800000,
                            },
                            "source": "oauth",
                        }
                    },
                }
            )
            _res2_aa = _store_aa.import_account_backup(_vault_bak, indexes=[0])
            _got_aa = _store_aa.get("bak-uid-1")
            if (
                _res2_aa.overwritten != 1
                or _got_aa is None
                or _got_aa.auth.get("accessToken") != "AT-NEW"
                or _got_aa.needs_relogin
            ):
                raise RuntimeError(f"vault 备份覆盖探针异常：{_res2_aa} / {_got_aa}")

            # 从客户端导入：临时认证文件可入库；已过期且无 refresh 的拒收
            _cfg_aa = _home_aa / ".workbuddy"
            _cfg_aa.mkdir(parents=True, exist_ok=True)
            (_cfg_aa / "last-launch.json").write_text(
                _json_aa.dumps({"version": "5.13.2"}), encoding="utf-8"
            )
            _ap_aa = _cfg_aa / "auth" / "workbuddy-desktop.info"
            _ap_aa.parent.mkdir(parents=True, exist_ok=True)
            _ap_aa.write_text(
                _json_aa.dumps(
                    {
                        "account": {"uid": "cli-uid-1", "nickname": "客户端号"},
                        "auth": {
                            "accessToken": "AT-CLI",
                            "refreshToken": "RT-CLI",
                            "expiresAt": _now_aa + 3600000,
                        },
                    }
                ),
                encoding="utf-8",
            )
            _store2_aa = _vault_probe.Vault(path=_home_aa / "v2.json", entries={})
            _cres_aa = _store2_aa.import_from_client(base=_home_aa)
            if _cres_aa.status != "added" or _store2_aa.get("cli-uid-1") is None:
                raise RuntimeError(f"从客户端导入探针异常：{_cres_aa}")
            _ap_aa.write_text(
                _json_aa.dumps(
                    {
                        "account": {"uid": "cli-uid-2", "nickname": "过期号"},
                        "auth": {
                            "accessToken": "AT-OLD",
                            "expiresAt": _now_aa - 1000,
                        },
                    }
                ),
                encoding="utf-8",
            )
            _cres2_aa = _store2_aa.import_from_client(base=_home_aa)
            if _cres2_aa.status != "rejected" or _store2_aa.get("cli-uid-2") is not None:
                raise RuntimeError(f"过期凭据未被拒收：{_cres2_aa}")
        lines.append(
            "add_account: 三种方式就绪（官方 OAuth 登录 / 从客户端导入 / 导入备份文件）"
        )

        # 失败提示的重登判定：必须「该重登的认出、不该重登的放过」。
        # 认漏了 → 用户拿着已失效的凭据反复刷新；认多了 → 网络抖动也让人白扫一次码。
        _must_relogin = (
            _tokenrefresh.AUTH_REJECTED_HINT,
            _tokenrefresh.STALE_HINT,
            _tokenrefresh.NO_RT_HINT,
            "凭据不完整（缺少 access token），需在 WorkBuddy 客户端内重新登录",
            "登录已过期，重启后需重新登录",
        )
        for _text_nl in _must_relogin:
            if not _native_login.needs_relogin(_text_nl):
                raise RuntimeError(f"需重登的文案没被识别：{_text_nl[:24]}")
        _never_relogin = (
            _checkin.ENVELOPE_HINT,
            _tokenrefresh.ENVELOPE_HINT,
            "读取超时：The read operation timed out",
            "请求处理中，请勿重复操作",
            "",
        )
        for _text_nl in _never_relogin:
            if _native_login.needs_relogin(_text_nl):
                raise RuntimeError(f"非凭据失效被误判成需重登：{_text_nl[:24]}")
        lines.append("native_login: 重登判定就绪（凭据失效识别 / 网络失败不误判）")

        # 客户端日志探针（吊销 / 刷新被拒）：用临时目录造假日志验证判定，
        # 不读真实客户端日志、不回传任何日志原文。三条底线 ——
        # ①窗口内的吊销查得到；②窗口外（历史）的吊销不许算到这一次；
        # ③没有日志目录时一律「未发现」，绝不凭空断言被吊销。
        from wbsync import logwatch as _logwatch

        _now_lw = datetime.now(timezone.utc)
        with _tempfile_nl.TemporaryDirectory() as _tmp_lw:
            _lw_root = Path(_tmp_lw) / ".workbuddy" / "logs"
            _lw_day = _lw_root / _now_lw.astimezone().date().isoformat()
            _lw_day.mkdir(parents=True, exist_ok=True)
            _inner_lw = (_now_lw - timedelta(seconds=3)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
            _old_lw = (_now_lw - timedelta(days=3)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
            (_lw_day / "edge-sync.log").write_text(
                f"[{_old_lw}] [pid=1] [BACKEND_EVENT_IGNORED] type=auth.session.revoked\n"
                f"[{_inner_lw}] [pid=2] [BACKEND_EVENT_IGNORED] type=auth.session.revoked\n",
                encoding="utf-8",
            )
            _hit_lw = _logwatch.find_revocation(
                _now_lw - timedelta(seconds=10), Path(_tmp_lw)
            )
            _miss_lw = _logwatch.find_revocation(
                _now_lw - timedelta(seconds=1), Path(_tmp_lw)
            )
            if _hit_lw is None or _miss_lw is not None:
                raise RuntimeError(
                    f"吊销探针时间窗口判定异常：hit={_hit_lw} miss={_miss_lw}"
                )
            if not _logwatch.revocation_note(
                _now_lw - timedelta(seconds=10), Path(_tmp_lw)
            ):
                raise RuntimeError("吊销探针没产出说明文案")
            (_lw_root / "network-failover.jsonl").write_text(
                '{"ts":"%s","operation":"login.session.refresh","httpStatus":401}\n'
                % (_now_lw - timedelta(seconds=2)).strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                encoding="utf-8",
            )
            if not _logwatch.refresh_rejected(
                _now_lw - timedelta(seconds=10), Path(_tmp_lw)
            ):
                raise RuntimeError("刷新被拒（401）没被识别")
        if _logwatch.revocation_note(_now_lw, Path(_tmp_lw)):
            raise RuntimeError("日志目录已删却仍报出吊销证据")
        lines.append("logwatch: 吊销/刷新被拒判定就绪（窗口内命中、历史不误报）")

        # 单实例陈旧判定：产物级要证明版本比较与旧实例识别被打进 exe。
        # 用注入的假标记/假进程，只读判定、不真终止任何进程。
        from wbsync import single_instance as _single

        _fake_rows = [type("P", (), {"pid": 4242, "stem": "buddy-atlas"})()]
        _old = _single.stale_pids(
            "1.22.0", marker={"pid": 4242, "version": "1.21.1", "exe": ""},
            processes=_fake_rows,
        )
        _same = _single.stale_pids(
            "1.22.0", marker={"pid": 4242, "version": "1.22.0", "exe": ""},
            processes=_fake_rows,
        )
        if not (_old and not _same):
            raise AssertionError("单实例陈旧判定异常")
        lines.append("single_instance: 版本比较 + 旧实例识别就绪（旧版清退/同版本放过）")
        from wbsync import memory_pack as _memory_pack

        lines.append(_memory_pack.selftest_line())

        from wbsync import spacelink as _spacelink

        lines.append(_spacelink.selftest_line())

        # 检查更新链路：只验模块和 TLS 上下文能不能建起来，不发请求。
        # 打包时漏掉 libssl / libcrypto，这里会直接 FAILED，而不是等用户
        # 点开「检查更新」那一刻才发现 exe 里根本没有 https 能力。
        import http.client  # noqa: F401
        import ssl as _ssl
        import urllib.request as _urlreq

        from wbsync import updater as _updater

        _ssl.create_default_context()
        _urlreq.Request(_updater.LATEST_API)
        lines.append("updater: 检查更新链路就绪（未发起请求）")

        # Atom 降级链路：API 撞 403 时改读 releases.atom。用一段最小 XML
        # 离线验证 xml.etree + 解析逻辑在打包产物里可用 —— 不联网，只解析。
        _atom_xml = (
            '<feed xmlns="http://www.w3.org/2005/Atom"><entry>'
            '<id>tag:github.com,2008:Repository/1/v1.2.3</id>'
            '<title>v1.2.3</title>'
            '<link rel="alternate" type="text/html" '
            'href="https://github.com/x/y/releases/tag/v1.2.3"/>'
            '<content type="html">&lt;p&gt;发布说明&lt;/p&gt;</content>'
            '<updated>2026-01-01T00:00:00Z</updated>'
            '</entry></feed>'
        ).encode()
        _atom_info = _updater._parse_atom(_atom_xml)
        if (_atom_info.tag != "v1.2.3" or _atom_info.version != (1, 2, 3)
                or _atom_info.source != "atom"
                or _atom_info.portable_url != _updater.fixed_asset_url(
                    _updater.PORTABLE_ASSET
                )
                or _atom_info.installer_url != _updater.fixed_asset_url(
                    _updater.INSTALLER_ASSET
                )
                or "发布说明" not in _atom_info.notes):
            raise AssertionError(f"Atom 降级解析异常：{_atom_info}")
        lines.append("updater: Atom 降级解析就绪（离线探针，未发起请求）")

        # 下载直链：API 有附件就取 browser_download_url，缺哪个就用固定地址
        # 兜底。离线验证，确保界面给出的两个 GitHub 入口始终可用。
        _assets = [
            {"name": "Buddy-atlas-Setup.exe", "browser_download_url": "https://x/s"},
            {"name": "Buddy-atlas.exe", "browser_download_url": "https://x/e"},
        ]
        _portable_url, _installer_url = _updater._links_from_assets(_assets)
        if (_portable_url, _installer_url) != ("https://x/e", "https://x/s"):
            raise AssertionError(f"附件直链取错：{_portable_url} / {_installer_url}")
        _only_portable, _missing_setup = _updater._links_from_assets(_assets[1:])
        if (_only_portable != "https://x/e"
                or _missing_setup != _updater.fixed_asset_url(
                    _updater.INSTALLER_ASSET
                )):
            raise AssertionError("缺安装包时没有回退到固定下载地址")
        if _updater.fixed_asset_url(_updater.PORTABLE_ASSET) != (
            "https://github.com/kelisidina725/Buddy-atlas/releases/latest/download/"
            "Buddy-atlas.exe"
        ):
            raise AssertionError("固定下载地址格式不对")
        if (_updater.parse_version("v1.2.3") != (1, 2, 3)
                or _updater.parse_version("1.2") != (1, 2, 0)
                or _updater.is_newer((1, 2, 3), (1, 2, 2)) is not True
                or _updater.is_newer((1, 2, 2), (1, 2, 3)) is not False
                or _updater.is_newer(None, (1, 2, 3)) is not False):
            raise AssertionError("版本比较逻辑异常")
        lines.append("updater: 版本比较与下载直链就绪（离线探针，未发起请求）")

        # 本机账号对齐（并集）与 settings.json 行为开关
        from wbsync import align as _align
        from wbsync import config_items as _ci

        lines.append(_align.selftest_line())
        _items = _ci.discover()
        _settings = [i for i in _items if i.container == _ci.CONTAINER_SETTINGS]
        lines.append(
            f"config_items: 共 {len(_items)} 项，其中 settings.json 行为开关 {len(_settings)} 项"
        )

        # 账号页与对齐页的构造能力：打包漏掉 ui 模块时，
        # 只有用户点到那一刻才会 ImportError —— 这里先建一次
        from wbsync.ui import accounts_page as _accounts
        from wbsync.ui import align_dialog as _align_dialog

        lines.append(
            f"ui: 账号页 列表+详情 / 对齐页 "
            f"{'样式就绪' if not _align_dialog.align_qss() else '样式缺失'}"
        )

        # 后台线程类曾在整个发布版里漏掉：模块能导入、主窗口能起来、盘点也正常，
        # 只有点下「导入同步包」那一刻才 NameError。按名字逐个验一次，
        # 让这类漏发布在打包产物里就能被自检抓住。
        from wbsync.ui import main_window as _mw

        _need_workers = (
            "PlanWorker", "ImportWorker", "CloseClientWorker", "_StartupUpdateWorker"
        )
        _missing_workers = [n for n in _need_workers if not hasattr(_mw, n)]
        if _missing_workers:
            raise RuntimeError(
                f"main_window 缺少后台线程类：{', '.join(_missing_workers)}"
            )
        lines.append(f"ui workers: {len(_need_workers)} 个后台线程类齐全")

        # 同步包 v2 的解析链路（zipfile 双前缀 + 版式校验），
        # 用内存里造的最小包验证，不碰用户数据
        import json as _json
        import tempfile as _tempfile
        import zipfile as _zipfile

        from wbsync import pack as _pack

        probe_dir = Path(_tempfile.mkdtemp(prefix="wbsync-probe-"))
        probe_zip = probe_dir / "probe.wbsync.zip"
        with _zipfile.ZipFile(probe_zip, "w") as _z:
            _z.writestr(
                "manifest.json",
                _json.dumps(
                    {
                        "format": _pack.FORMAT_NAME,
                        "version": _pack.FORMAT_VERSION,
                        "sections": {},
                    }
                ),
            )
        try:
            _pack.read_package(probe_zip)
            lines.append("pack: FAILED —— 空包未被拒绝")
            ok = False
        except ValueError:
            lines.append(f"pack: v{_pack.FORMAT_VERSION} 解析链路正常（空包被拒）")
        finally:
            import shutil as _shutil

            _shutil.rmtree(probe_dir, ignore_errors=True)

        # 日志导出：窗口版 exe 里没有控制台，这条链路断了用户就交不出任何线索。
        # 用临时 base 起一份日志再打包，不往用户真实日志里塞探针。
        from wbsync import applog as _applog

        log_probe = Path(_tempfile.mkdtemp(prefix="wbsync-log-probe-"))
        try:
            _applog.write("INFO", "selftest 探针", log_probe)
            _res = _applog.export(log_probe / "probe.zip", base=log_probe)
            with _zipfile.ZipFile(_res.path) as _z:
                _names = _z.namelist()
            if not any(n.startswith("logs/") for n in _names) or "系统信息.txt" not in _names:
                raise RuntimeError(f"日志包内容不完整：{_names}")
            lines.append(f"log: 导出链路正常（{len(_names)} 个文件，{_res.lines} 行）")
        finally:
            import shutil as _shutil

            _shutil.rmtree(log_probe, ignore_errors=True)
    except Exception:
        ok = False
        lines.append("wbsync 核心 FAILED:\n" + traceback.format_exc())

    # 只建一个空 QWidget 证明不了什么 —— 真正要验的是两个界面能不能搭起来、
    # 表格和后台线程在裁剪过的 Qt 里是否仍然可用。
    try:
        import time as _time

        from PySide6.QtWidgets import QApplication, QWidget

        app = QApplication.instance() or QApplication([])
        probe = QWidget()
        probe.resize(20, 20)
        probe.show()
        app.processEvents()
        probe.close()
        lines.append("qt: 平台插件加载正常")

        # tooltip 延迟只在 install 之后才改，源码级自检要真验一次返回值：
        # 代理样式没装上时界面一切正常，只有「hover 半天不出来」这一个症状。
        from PySide6.QtWidgets import QStyle as _QStyle

        from wbsync.ui.theme import install_fast_tooltips as _fast_tips

        _fast_tips()
        _wake = app.style().styleHint(_QStyle.StyleHint.SH_ToolTip_WakeUpDelay)
        if _wake > 400:
            raise RuntimeError(f"tooltip 唤醒延迟没生效：{_wake} ms")
        lines.append(f"ui: tooltip 唤醒延迟 {_wake} ms")

        from wbsync.ui.config_dialog import ConfigSyncDialog
        from wbsync.ui.main_window import MainWindow

        win = MainWindow()
        deadline = _time.time() + 25
        while win._inv is None and _time.time() < deadline:
            app.processEvents()
            _time.sleep(0.05)
        app.processEvents()
        lines.append(f"ui: 主界面 {win.table.rowCount()} 行，导航 {win.pages.count()} 页")

        # 启动检查的回调链：伪造一个更新结果，验证横幅与侧栏按钮都会响应。
        # 纯内存，不发请求；窗口没 show，所以用 isHidden 判显隐。
        if (not win.update_banner.isHidden()
                or not isinstance(win._update_checker, type(None))):
            raise RuntimeError("启动检查的初始状态不对")
        win._on_startup_update(_updater.ReleaseInfo(
            tag="v99.0.0", version=(99, 0, 0), title="测试", page_url="https://x/p",
            notes="", published_at="",
            portable_url="https://x/e", installer_url="https://x/s",
        ))
        if win.update_banner.isHidden() or "有新版本" not in win.btn_update.text():
            raise RuntimeError("启动检查发现新版本后没有提示")
        lines.append("ui: 启动检查提示链路就绪")

        # 更新页的发布说明是独立渲染（不用 QTextBrowser）。这条路径只在点开
        # 「检查更新」时才走到，静态导入分析看不出问题 —— 这里离线构造一次，
        # 同时验证两件事：标准库 `html` 在打包后可用（spec 曾把它排除，导致
        # 点开就 ModuleNotFoundError: No module named 'html'），以及按行解析
        # 出来的控件数与标题/条目一一对应。
        from wbsync.ui.update_dialog import _NotesView as _NotesProbe

        _notes_view = _NotesProbe()
        _notes_view.set_text("## 本次更新\n\n- 第一条\n- 第二条\n")
        _notes_n = sum(1 for i in range(_notes_view._box.count())
                       if _notes_view._box.itemAt(i).widget() is not None)
        if _notes_n != 3:
            raise AssertionError(f"发布说明渲染出的控件数不对：{_notes_n}")
        lines.append("ui: 发布说明独立渲染就绪（标题 1 + 条目 2）")

        # 签到汇总的口径要能被自检看见：「本次新签 4 / 此前已签 0」不能读成
        # 「今日总数为 0」，所以拿三种组合真跑一遍函数，而不是只看它存在。
        from wbsync.ui.main_window import checkin_headline as _ci_head

        if not _ci_head(4, 0, 4).startswith("本次新签 4 个"):
            raise RuntimeError(f"签到汇总文案异常：{_ci_head(4, 0, 4)}")
        if "今日签到 6 个" not in _ci_head(4, 2, 6):
            raise RuntimeError(f"签到汇总文案异常：{_ci_head(4, 2, 6)}")
        if "今日已签到" not in _ci_head(0, 3, 3):
            raise RuntimeError(f"签到汇总文案异常：{_ci_head(0, 3, 3)}")
        lines.append("ui: 签到汇总三种口径就绪")

        # 「移出账号页」只是偏好名单：必须能写、能读、能合并、能清空。
        # 用临时 base 跑，绝不能让自检动到用户真实的账号列表。
        import tempfile as _tempfile

        from wbsync import uistate as _uistate

        with _tempfile.TemporaryDirectory() as _tmp_dir:
            _uistate.save_hidden_accounts({"u-a", "u-b"}, base=_tmp_dir)
            if _uistate.load_hidden_accounts(base=_tmp_dir) != {"u-a", "u-b"}:
                raise RuntimeError("移出账号名单写读不一致")
            # 名单和别的偏好共用一份文件，按 key 合并写，不能互相抹掉
            _uistate.save_share_data(True, base=_tmp_dir)
            _uistate.save_hidden_accounts({"u-a"}, base=_tmp_dir)
            if not _uistate.load_share_data(base=_tmp_dir):
                raise RuntimeError("移出账号名单覆盖了其它偏好")
            _uistate.save_hidden_accounts(set(), base=_tmp_dir)
            if _uistate.load_hidden_accounts(base=_tmp_dir):
                raise RuntimeError("移出账号名单无法清空")

        from wbsync.ui.main_window import visible_account_uids as _vis_uids

        if _vis_uids(["a", "b"], {"b"}, "a") != ["a"]:
            raise RuntimeError("移出的账号没有被剔除")
        # v1.24.4 起当前登录账号也可移入回收站：名单是唯一判据，登录身份不再豁免。
        # 回收站可逆、不删数据，移出后详情区退到列表第一行（见账号页 _render_detail）。
        if _vis_uids(["a", "b"], {"b"}, "b") != ["a"]:
            raise RuntimeError("当前登录账号未能移出")
        lines.append("ui: 移出账号 名单往返 / 过滤 / 恢复 就绪（含当前登录账号）")

        # 页脚入口是「移出」唯一的回头路，必须随隐藏数出现/消失。
        # 用独立页面实例验，不动主窗口里正在显示的那一份。
        from wbsync.accounts import AccountInfo as _AcctInfo
        from wbsync.ui.accounts_page import AccountDetail as _AcctDetail
        from wbsync.ui.accounts_page import AccountsPage as _AcctPageProbe

        probe_page = _AcctPageProbe()
        probe_page.set_accounts([], hidden_count=2)
        if probe_page.btn_restore.isHidden() or "2 个" not in probe_page.btn_restore.text():
            raise RuntimeError("移出账号的恢复入口没显示")
        probe_page.set_accounts([], hidden_count=0)
        if not probe_page.btn_restore.isHidden():
            raise RuntimeError("没有移出账号时仍显示恢复入口")

        # 左列表 + 右详情是这一版的骨架：详情面板漏发布时，只有用户点开
        # 账号页那一刻才暴露，所以这里真建一行、真走一次空态
        if not isinstance(probe_page.detail, _AcctDetail):
            raise RuntimeError("账号页缺少详情面板")
        probe_page.detail.set_data(None, None)
        if probe_page.detail.lbl_empty.isHidden() or not probe_page.detail.body.isHidden():
            raise RuntimeError("详情面板的空态没生效")
        probe_page.set_accounts(
            [_AcctInfo("u-probe", "自检账号", "u-probe", False)], login_uid="u-probe"
        )
        if probe_page.count() != 1:
            raise RuntimeError(f"账号列表行数异常：{probe_page.count()}")
        # 设计稿的徽标带一个圆点前缀（● 当前账号），只断言语义，不锁死装饰字符
        if "当前账号" not in probe_page.card(0).badge.text():
            raise RuntimeError("登录账号的徽标没出现")
        lines.append("ui: 账号页 列表 + 详情 + 空态 就绪")

        # 今日签到三态：临时日志里造已签 / 未签 / 旧记录 / 无记录四种输入，
        # 既验读取口径，也验徽标真能落到行尾。绝不动用户真实的签到记录。
        import json as _json
        import time as _time

        from wbsync import checkin as _checkin_state

        with _tempfile.TemporaryDirectory() as _state_tmp:
            _log = Path(_state_tmp) / ".workbuddy" / _checkin_state.LOG_NAME
            _log.parent.mkdir(parents=True, exist_ok=True)
            _now_ms = int(_time.time() * 1000)
            _log.write_text(_json.dumps([
                {"ts": _now_ms, "uid": "u-signed", "result": "already"},
                {"ts": _now_ms, "uid": "u-unsigned", "result": "error",
                 "error": "状态查询失败"},
                {"ts": _now_ms - 2 * 86400 * 1000, "uid": "u-old", "result": "success"},
            ], ensure_ascii=False), encoding="utf-8")
            _states = _checkin_state.today_status(base=_state_tmp)
            if getattr(_states.get("u-signed"), "state", "") != "signed":
                raise RuntimeError("今日已签记录没读成 signed")
            if getattr(_states.get("u-unsigned"), "state", "") != "unsigned":
                raise RuntimeError("今日失败记录没读成 unsigned")
            if "u-old" in _states or "u-unknown" in _states:
                raise RuntimeError("跨日记录或无记录被误算成今日状态")
            probe_page.set_accounts(
                [
                    _AcctInfo("u-signed", "已签", "u-signed", False),
                    _AcctInfo("u-unsigned", "未签", "u-unsigned", False),
                    _AcctInfo("u-unknown", "未查", "u-unknown", False),
                ],
                login_uid="u-signed",
                checkin_states=_states,
            )
            if [probe_page.card(i).checkin.text() for i in range(3)] != [
                "已签到", "未签到", "未查询"
            ]:
                raise RuntimeError("账号行尾的签到三态徽标不对")
        lines.append("ui: 签到状态 三态读取 + 行尾徽标 就绪")
        probe_page.set_accounts([], hidden_count=0)

        # 节流与互斥：只验规则，不发请求。这三个按钮是「联网任务进行中
        # 一律置灰」的唯一入口，漏一个就会出现「这边灰了那边还能点」。
        from wbsync import checkin as _checkin
        from wbsync import credits_refresh as _credits_net

        if _checkin.PAUSE_BETWEEN < 0.2 or _credits_net.PAUSE_BETWEEN < 0.2:
            raise RuntimeError("账号间节流间隔被调得过小")
        if not _checkin.is_busy_reply({"message": "请求处理中，请勿重复操作"}):
            raise RuntimeError("「请勿重复操作」没被识别为忙时应答")
        if _checkin.is_busy_reply({"code": 0, "data": {}}):
            raise RuntimeError("正常应答被误判为忙时")
        net_buttons = (
            probe_page.btn_checkin,
            probe_page.btn_refresh_credits,
            probe_page.detail.btn_refresh_credits,
            probe_page.detail.btn_refresh_token,
        )
        probe_page.set_network_busy(True)
        if any(b.isEnabled() for b in net_buttons):
            raise RuntimeError("联网任务进行中仍有按钮可点")
        probe_page.set_network_busy(False)
        if not all(b.isEnabled() for b in net_buttons):
            raise RuntimeError("联网任务结束后按钮没恢复")
        lines.append("ui: 联网任务互斥 / 忙时识别 / 节流间隔 就绪")

        probe_page.deleteLater()
        lines.append("ui: 移出账号 页脚恢复入口 就绪")
        lines.append(
            f"ui: 会话列表 {win.card_view.group_count} 组 / {len(win.card_view._cards)} 行"
        )

        cfg = ConfigSyncDialog(win)
        lines.append(f"ui: 配置界面 {cfg.table.rowCount()} 行")

        # 逐条选择器：打包漏掉 copy_pick_dialog 时，只有用户点下「逐条选择…」
        # 那一刻才会 ImportError —— 这里真建一次，代价一个空对话框
        from wbsync import copysession as _cs
        from wbsync.ui.copy_pick_dialog import CopyPickDialog as _Pick

        sample = _cs.CopyItem(
            cid="00000000-0000-4000-8000-000000000000",
            title="自检会话", cwd="C:/selftest", body_bytes=1, updated_at=1,
        )
        pick = _Pick([sample], "自检账号")
        # 用公开方法而不是内部字段：这里只验「建得起来、默认勾得上」，
        # 内部结构改名不该把自检打断（v1.6.4 就因为 _rows 改名红过一次）。
        pick_rows = len(pick.picked_cids())
        pick.close()
        lines.append(
            f"ui: 会话选择器 默认勾选 {pick_rows} 条 / "
            f"{'就绪' if pick_rows == 1 else '异常'}"
        )

        # 切换向导的卡片入口回归探针（2026-11-09 实测缺陷）：
        # 预选目标必须生效且不被清空；目标凭据就绪时应直达第 2 步「迁移内容」，
        # 无凭据时停在第 1 步。只读 —— 对话框只收集意图，不执行任何写入。
        from wbsync.ui.switch_dialog import SwitchAccountDialog as _SwitchDlg

        _login = win._account_login_uid()
        _others = [a for a in win._accounts if a.uid and a.uid != _login]
        if _others:
            _pick_uid = _others[0].uid
            sw = _SwitchDlg(win._accounts, win._labels, _login,
                            parent=win, preselect_uid=_pick_uid)
            # 明文与加密信封都可切换（对齐参考项目）；只有失效 / 缺 token 停在第一步。
            _cred = sw._store.get(_pick_uid)
            _cred_ok = _cred is not None and _cred.can_switch
            _expect_step = 1 if _cred_ok else 0
            _direct_ok = sw.target_uid == _pick_uid and sw._step == _expect_step
            # 计划复用探针（2026-12-06 反馈）：只有凭据就绪才会进第 2 步、才有计划。
            # 「上一步 → 下一步」不改变目标 / 源 / 删除同步三项输入，不该重算；
            # 重算一次要重读整库并逐条读正文，实测最慢的组合 5 秒，表现为僵住。
            _plan_reused = None
            if _cred_ok and _expect_step == 1:
                _plan_before = sw._plan
                sw._goto(0)
                sw._goto(1)
                _plan_reused = sw._plan is _plan_before and _plan_before is not None
            sw.close()
            if not _direct_ok:
                raise RuntimeError(
                    f"切换向导卡片入口异常：target={sw.target_uid!r} "
                    f"step={sw._step}（期望 target={_pick_uid!r} step={_expect_step}）"
                )
            if _plan_reused is False:
                raise RuntimeError("切换向导「上一步 → 下一步」又重新算了复制计划")
            lines.append(
                f"ui: 切换向导卡片入口直达第 {sw._step + 1} 步，目标预选生效"
            )
            if _plan_reused:
                lines.append("ui: 切换向导来回翻步骤复用计划（不重读会话库）")
        else:
            lines.append("ui: 切换向导探针跳过（本机只有一个账号）")

        # 关闭行为探针（2026-12-06 反馈：关窗口应先问「退出 / 最小化到托盘」）。
        # 不弹真对话框，只验三条底线 —— 任一条破了，用户都会「关掉就找不回来」：
        #   1) 托盘可用性与实际操作一致（不可用时必须原地不动，不许藏窗口）；
        #   2) 收进托盘后能从托盘还原；
        #   3) 确认退出后 closeEvent 放行（否则自检自己都会卡在询问框上）。
        from PySide6.QtGui import QCloseEvent as _CloseEv
        from PySide6.QtWidgets import QSystemTrayIcon as _TrayIcon

        win._tray_hinted = True  # 自检别弹系统气泡
        _tray_ok = _TrayIcon.isSystemTrayAvailable()
        _took = win._minimize_to_tray()
        if _took != _tray_ok:
            raise RuntimeError(
                f"托盘链路异常：isSystemTrayAvailable={_tray_ok}，_minimize_to_tray={_took}"
            )
        if not _tray_ok:
            if not win.isHidden():
                raise RuntimeError("没有托盘区却把主窗口藏起来了（将无法找回）")
            lines.append("ui: 无托盘区时不藏窗口 / 就绪")
        else:
            if not win.isHidden() or win._tray is None or not win._tray.isVisible():
                raise RuntimeError("最小化到托盘没有生效")
            win._restore_from_tray()
            if win.isHidden():
                raise RuntimeError("从托盘还原没有生效")
            # 托盘图标是常驻入口（启动就挂、还原后仍在），不再「还原即收图标」：
            # 收掉等于用户刚点完它，图标就消失了。
            if win._tray is None or not win._tray.isVisible():
                raise RuntimeError("托盘图标没有保持常驻")
            lines.append("ui: 最小化到托盘 / 托盘还原 / 图标常驻 就绪")
        # 上面真 show 过一次：把「已见过几何」复位，免得自检把算出来的尺寸
        # 当成用户偏好写进 winsize（showEvent 里就是靠这个标志决定存不存的）
        win._geometry_seen = False

        # 「不再询问」探针（2026-12-06 反馈：勾过「不再提示」应记住这次选择）。
        # 验三件事，缺一条这个勾选就等于没做：
        #   1) 偏好能落盘往返，未知值必须退回「每次询问」；
        #   2) 记住「最小化到托盘」后关窗口不再弹框，直接收进托盘；
        #   3) 「恢复询问」能把记忆清掉，且「⋯」里的入口跟着消失。
        # 全部用临时目录与内存字段，不碰用户真实偏好。
        import tempfile as _tmpfile

        from wbsync import uistate as _closepref

        with _tmpfile.TemporaryDirectory() as _tmp_dir:
            _closepref.save_close_action(_closepref.CLOSE_QUIT, base=_tmp_dir)
            if _closepref.load_close_action(base=_tmp_dir) != _closepref.CLOSE_QUIT:
                raise RuntimeError("关闭动作偏好写读不一致")
            _closepref.save_close_action(_closepref.CLOSE_TRAY, base=_tmp_dir)
            if _closepref.load_close_action(base=_tmp_dir) != _closepref.CLOSE_TRAY:
                raise RuntimeError("关闭动作偏好覆写失败")
            _closepref.save_close_action("bogus", base=_tmp_dir)
            if _closepref.load_close_action(base=_tmp_dir) != _closepref.CLOSE_ASK:
                raise RuntimeError("未知的关闭动作没有被当成「每次询问」")
        lines.append("ui: 关闭动作偏好 往返 / 未知值兜底 就绪")

        if _tray_ok:
            _saved_action = win._close_action
            win._remember_close_action(_closepref.CLOSE_TRAY, save=False)
            if not win.act_close_ask.isVisible():
                raise RuntimeError("记住关闭动作后，「恢复询问」入口没有出现")
            win._tray_hinted = True
            _ev_pref = _CloseEv()
            win.closeEvent(_ev_pref)
            if _ev_pref.isAccepted() or not win.isHidden():
                raise RuntimeError("记住「最小化到托盘」后，关闭没有按记忆直接执行")
            win._restore_from_tray()
            win._geometry_seen = False
            win._remember_close_action(_closepref.CLOSE_ASK, save=False)
            if win._close_action or win.act_close_ask.isVisible():
                raise RuntimeError("「恢复询问」没有清掉关闭动作，「⋯」入口仍在")
            win._close_action = _saved_action
            win.act_close_ask.setVisible(bool(_saved_action))
            lines.append("ui: 关闭动作记忆 / 记忆后直接执行 / 恢复询问 就绪")
        else:
            lines.append("ui: 关闭动作记忆探针跳过（无托盘区，快捷路径无法验证）")

        win._quit_allowed = True
        _ev = _CloseEv()
        win.closeEvent(_ev)
        if not _ev.isAccepted():
            raise RuntimeError("确认退出后 closeEvent 未放行")
        lines.append("ui: 关闭确认后放行退出 / 就绪")

        win.close()
        cfg.close()
    except Exception:
        ok = False
        lines.append("Qt/UI FAILED:\n" + traceback.format_exc())

    lines.insert(0, f"version: {__version__}")
    lines.insert(0, "RESULT: " + ("OK" if ok else "FAILED"))
    path = _write_log("wbsync-selftest.log", "\n".join(lines))
    if not ok:
        _write_log("wbsync-crash.log", "\n".join(lines))
    # windowed exe 的 stdout 可能不存在，或按 GBK 解码中文；此时 print 会抛
    # UnicodeEncodeError（实测省略号 '…' 触发）。结果已落盘，回显只是便利，
    # 不能因回显失败让自检以非 0 退出、更不能误写 crash 日志。
    out = sys.stdout
    if out is not None:
        try:
            print("\n".join(lines))
            print(f"\n已写入 {path}")
        except (OSError, ValueError, UnicodeError, AttributeError):
            pass
    return 0 if ok else 1


def _set_taskbar_identity() -> None:
    """给进程一个独立的任务栏身份。

    不设 AppUserModelID 时，任务栏按 exe 路径分组：源码运行时全都归到
    python.exe 名下，图标也是 Python 的，看起来像「一个脚本」而不是程序。
    设了之后任务栏、跳转列表、固定到开始菜单都用应用自己的图标和名字。
    失败静默 —— 这只是观感，不该拦住启动。
    """
    if sys.platform != "win32":
        return
    try:
        import ctypes

        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("Buddy-atlas")
    except Exception:  # noqa: BLE001 - 拿不到身份只影响观感
        pass


def main() -> int:
    # 日志最先就位：启动阶段就失败的情况（缺 DLL、Qt 起不来）恰恰最需要留证据
    applog.setup(__version__)
    _install_crash_log()
    # 放在最前：查询版本的场景不该去加载 Qt
    if "--version" in sys.argv or "-V" in sys.argv:
        return _run_version()
    if "--selftest" in sys.argv:
        return _run_selftest()

    from PySide6.QtWidgets import QApplication

    from wbsync.ui import icons
    from wbsync.ui.main_window import APP_NAME, MainWindow
    from wbsync.ui.theme import app_qss, install_fast_tooltips

    _set_taskbar_identity()

    # 单实例：重复点图标只放一个进程进来。后来的实例只把已有窗口叫到前台就退出，
    # 连盘点都不跑 —— 多开的那一个只会白扫一遍库、再叠一枚托盘图标。
    # 放在 QApplication 之前：失败分支能更快退出，不建 Qt 应用。
    from wbsync.single_instance import SingleInstance

    guard = SingleInstance(APP_NAME)
    if not guard.acquire():
        # 已被占用：先判断占用者是不是陈旧实例（旧版本 / exe 被覆盖后的僵尸）。
        # 这类进程持有互斥量却跑着旧字节，贸然放行会导致 zlib 解压错误；
        # 能证明陈旧就终止它再抢一次锁，同版本实例则照旧只唤醒窗口。
        retired = guard.retire_stale(__version__)
        if retired and guard.acquire():
            pass  # 旧实例已清退，本进程接管成为唯一实例
        else:
            guard.notify_existing()
            return 0
    # 写实例标记：后来者据此判断"占用者是新版本还是旧版本"
    guard.write_marker(__version__)

    app = QApplication(sys.argv)
    # 应用级图标：QMessageBox、文件对话框等自建窗口都从这里继承。
    # 只给主窗口 setWindowIcon 的话，那些对话框的标题栏会是空白的。
    app.setWindowIcon(icons.app_icon())
    app.setApplicationName(APP_NAME)
    app.setApplicationVersion(__version__)
    app.setStyleSheet(app_qss())  # 全局样式，对话框一并生效
    install_fast_tooltips()  # Qt 默认 700ms 才弹 tooltip，账号卡上的积分明细等不起
    win = MainWindow()
    win.show()
    try:
        return app.exec()
    finally:
        # 进程退出时内核也会放掉互斥量，这里显式收一次，不依赖退出路径
        guard.release()
        # 只清自己写的标记；强杀/崩溃留下的陈旧标记由后来者的版本判定绕过
        from wbsync.single_instance import clear_marker

        clear_marker()


if __name__ == "__main__":
    sys.exit(main())
