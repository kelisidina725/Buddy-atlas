"""运行日志 —— 每天一个文件，只留 7 天，可一键打包导出。

## 为什么自己拼文件名，不用 TimedRotatingFileHandler

`TimedRotatingFileHandler` 只在**进程活着**时跨午夜才切换文件，而且产物是
`wbsync.log.2026-11-28` 这种后缀。本工具是「打开—用完—关掉」的桌面程序，
一天里可能被打开十次：按当天日期拼文件名最直接，跨天自然落到新文件，
不依赖进程存活；导出的文件名也自带日期，用户一眼能看出是哪天。

## 为什么只留 7 天

导出固定近 7 天，落盘也就留 7 天：日志是给排查用的，攒几十天既没人看又占空间。
清理按**文件名里的日期**而不是 mtime —— 文件被复制、被网盘同步过都会改 mtime，
写入当天才是它属于哪一天的依据。

## 绝不写凭据

日志会离开这台机器（用户导出后发给别人排查），所以只记「发生了什么」：
备份建了哪一份、导入了几个会话、哪一步失败。授权文件内容、代理口令、
cookie、账号令牌一律不进日志；路径可能带用户名，这个可接受。
调用方传什么写什么，敏感位置由调用方自己脱敏。

## 写不进去也不能崩

日志是附属品。磁盘满、目录只读、被安全软件锁住 —— 一律静默放弃，
下次再试。**任何日志调用都不该让主流程多一个异常分支**。
"""
from __future__ import annotations

import os
import sys
import threading
import time
import zipfile
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path

from . import paths

LOG_DIR_NAME = "wbsync-logs"
KEEP_DAYS = 7
# 单日上限：打包后的日志要能直接发微信/邮件，一天几十 MB 没人愿意传。
# 到了上限只写一行「今日不再记录」，之后静默跳过 —— 反复刷屏比截断更糟。
MAX_DAY_BYTES = 4 * 1024 * 1024
_NAME_PREFIX = "wbsync-"
_NAME_SUFFIX = ".log"

_lock = threading.Lock()
# 本进程是否已写过启动头：setup() 可能被 main() 和自检各调一次，只记一行
_started = False
# 本进程已写行数，用来决定何时 check 体积（每行 stat 一次文件太浪费）
_written = 0
# 已判定「今天写满了」的日期：到上限后每条都去 stat 一次毫无意义
_capped_day: date | None = None


@dataclass
class ExportResult:
    path: Path
    days: int
    lines: int = 0
    bytes: int = 0
    files: list[Path] = field(default_factory=list)


# ---------------------------------------------------------------- 路径
def log_dir(base: str | os.PathLike[str] | None = None) -> Path:
    """日志目录：`~/.workbuddy/wbsync-logs`。

    和 `wbsync-backup`、`wbsync-imported.json` 同级 —— 都在客户端数据目录下，
    卸载工具时用户只需要清这一个目录里的 wbsync-* 前缀。
    """
    return paths.session_data_dir(base) / LOG_DIR_NAME


def _day_path(day: date, base: str | os.PathLike[str] | None = None) -> Path:
    return log_dir(base) / f"{_NAME_PREFIX}{day:%Y-%m-%d}{_NAME_SUFFIX}"


def _parse_day(p: Path) -> date | None:
    name = p.name
    if not (name.startswith(_NAME_PREFIX) and name.endswith(_NAME_SUFFIX)):
        return None
    try:
        return datetime.strptime(
            name[len(_NAME_PREFIX) : -len(_NAME_SUFFIX)], "%Y-%m-%d"
        ).date()
    except ValueError:
        return None


def recent_files(
    days: int = KEEP_DAYS, base: str | os.PathLike[str] | None = None
) -> list[Path]:
    """近 `days` 天的日志文件（含今天），按日期升序。

    只认能解析出日期的文件：目录里被用户手动放进去的 `备注.txt`、
    编辑器留下的 `.log.swp` 一概不带走，导出的包要干净。
    """
    d = log_dir(base)
    if not d.is_dir():
        return []
    oldest = date.today() - timedelta(days=max(days, 1) - 1)
    out: list[tuple[date, Path]] = []
    try:
        for entry in d.iterdir():
            if not entry.is_file():
                continue
            day = _parse_day(entry)
            if day is not None and day >= oldest:
                out.append((day, entry))
    except OSError:
        return []
    out.sort(key=lambda pair: pair[0])
    return [p for _day, p in out]


# ---------------------------------------------------------------- 清理
def prune(days: int = KEEP_DAYS, base: str | os.PathLike[str] | None = None) -> int:
    """删掉 `days` 天之前的日志文件，返回删除个数。"""
    d = log_dir(base)
    if not d.is_dir():
        return 0
    oldest = date.today() - timedelta(days=max(days, 1) - 1)
    removed = 0
    try:
        for entry in d.iterdir():
            if not entry.is_file():
                continue
            day = _parse_day(entry)
            if day is None or day >= oldest:
                continue
            try:
                entry.unlink()
                removed += 1
            except OSError:
                continue
    except OSError:
        pass
    return removed


# ---------------------------------------------------------------- 写入
def write(level: str, message: str, base: str | os.PathLike[str] | None = None) -> None:
    """追加一行日志。任何失败都静默 —— 见模块头「写不进去也不能崩」。"""
    global _written, _capped_day
    text = str(message).replace("\r", " ").replace("\n", " ⏎ ")
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {level:<5} {text}\n"
    today = date.today()
    path = _day_path(today, base)
    with _lock:
        if _capped_day == today:
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            _written += 1
            # 每 200 行看一眼体积，避免每行都 stat
            if _written % 200 == 0 and path.is_file():
                if path.stat().st_size > MAX_DAY_BYTES:
                    _capped_day = today
                    with path.open("a", encoding="utf-8", newline="\n") as fh:
                        fh.write(
                            f"{time.strftime('%Y-%m-%d %H:%M:%S')} WARN  "
                            "今日日志已达上限，后续内容不再记录\n"
                        )
                    return
            with path.open("a", encoding="utf-8", newline="\n") as fh:
                fh.write(line)
        except OSError:
            return


def debug(message: str) -> None:
    write("DEBUG", message)


def info(message: str) -> None:
    write("INFO", message)


def warn(message: str) -> None:
    write("WARN", message)


def error(message: str) -> None:
    write("ERROR", message)


def record_exception(exc_type, exc, tb=None) -> None:
    """把一次未捕获异常连同堆栈写进当天日志。"""
    import traceback

    detail = "".join(traceback.format_exception(exc_type, exc, tb))
    write("ERROR", f"未捕获异常 {exc_type.__name__}: {exc}")
    for raw in detail.rstrip().splitlines()[1:]:
        write("ERROR", "  " + raw)


# ---------------------------------------------------------------- 启动
def setup(
    version: str = "",
    base: str | os.PathLike[str] | None = None,
    note: str = "",
) -> None:
    """进程启动时调一次：清旧文件 + 写一行环境头。

    环境头只记「换台机器就变」的东西（版本、Python、系统、pid），
    用来把用户发来的日志对到具体构建，不需要用户再另外说明。
    """
    global _started, _written
    with _lock:
        if _started:
            return
        _started = True
        _written = 0
    prune(KEEP_DAYS, base)
    bits = [
        f"Buddy-atlas {version or '?'}",
        f"Python {sys.version.split()[0]}",
        f"{sys.platform} {_os_release()}",
        f"pid {os.getpid()}",
        "打包 exe" if getattr(sys, "frozen", False) else "源码运行",
    ]
    if note:
        bits.append(note)
    write("INFO", "==== 启动 " + " · ".join(bits) + " ====", base)


def _os_release() -> str:
    if sys.platform != "win32":
        return ""
    try:
        return f"{sys.getwindowsversion().major}.{sys.getwindowsversion().build}"
    except Exception:  # noqa: BLE001 - 只用于说明文字
        return ""


def section(note: str = "") -> None:
    """在日志里画一条分隔线，标出一次操作的开头/结尾。"""
    write("INFO", f"---- {note} ----" if note else "----")


# ---------------------------------------------------------------- 导出
def export(
    dest: str | os.PathLike[str],
    days: int = KEEP_DAYS,
    base: str | os.PathLike[str] | None = None,
    extra: dict[str, str] | None = None,
) -> ExportResult:
    """把近 `days` 天日志 + 一份环境说明打包成 zip。

    环境说明单独成文，是因为用户描述问题时经常只说「打不开」，而排查第一步
    就是确认版本与系统。让它跟着日志一起走，比在聊天里来回问三轮快得多。
    """
    out = Path(dest)
    if out.suffix.lower() != ".zip":
        out = out.with_suffix(".zip")
    out.parent.mkdir(parents=True, exist_ok=True)

    files = recent_files(days, base)
    result = ExportResult(path=out, days=days, files=files)
    counts: list[tuple[Path, int]] = []
    for p in files:
        try:
            with p.open("r", encoding="utf-8", errors="replace") as fh:
                n = sum(1 for _ in fh)
        except OSError:
            n = 0
        counts.append((p, n))
        result.lines += n

    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
        for p, _n in counts:
            zf.write(p, arcname=f"logs/{p.name}")
        zf.writestr("系统信息.txt", _system_note(counts, days, extra))
        if not files:
            zf.writestr(
                "logs/README.txt",
                "最近 7 天没有日志记录。\n"
                "日志从这次启动开始写，重启一次工具再导出就能看到内容。\n",
            )
    try:
        result.bytes = out.stat().st_size
    except OSError:
        result.bytes = 0
    return result


def _system_note(
    counts: list[tuple[Path, int]], days: int, extra: dict[str, str] | None
) -> str:
    now = datetime.now()
    span = (
        f"{counts[0][0].stem[len(_NAME_PREFIX):]} ~ {counts[-1][0].stem[len(_NAME_PREFIX):]}"
        if counts
        else "（无）"
    )
    lines = [
        "Buddy-atlas 日志包",
        f"导出时间：{now:%Y-%m-%d %H:%M:%S}",
        f"日志范围：近 {days} 天（{span}）",
        f"记录条数：{sum(n for _p, n in counts)} 行 / {len(counts)} 个文件",
        "",
        "运行环境",
        f"  版本：{_version_text()}",
        f"  Python：{sys.version.split()[0]}",
        f"  系统：{sys.platform} {_os_release()}".rstrip(),
        f"  运行方式：{'打包 exe' if getattr(sys, 'frozen', False) else '源码运行'}",
        f"  会话数据目录：{paths.session_data_dir()}",
    ]
    for key, value in (extra or {}).items():
        lines.append(f"  {key}：{value}")
    lines += ["", "包含文件"]
    for p, n in counts:
        lines.append(f"  logs/{p.name}    {n} 行")
    if not counts:
        lines.append("  （最近 7 天没有日志）")
    lines += [
        "",
        "说明：日志只记录操作与错误，不含授权凭据、代理口令等敏感内容。",
    ]
    return "\n".join(lines) + "\n"


def _version_text() -> str:
    try:
        from . import __version__

        return __version__
    except Exception:  # noqa: BLE001 - 版本取不到不该让导出失败
        return "未知"
