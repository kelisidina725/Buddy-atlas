"""单实例闸门 —— 重复启动只留一个进程，后来者把已有窗口叫到前台。

## 为什么是「命名互斥量 + 窗口广播」

- `CreateMutexW` 用 `Local\\` 命名空间：内核持有，进程崩溃立刻释放，不会像
  文件锁那样留下「永远占着」的假锁；也不占端口、不弹防火墙。
- 激活已有窗口只发一条 `RegisterWindowMessageW` 注册过的消息，主窗口在
  `nativeEvent` 里接住，走自己的托盘还原流程（托盘图标会一起收起）。
  枚举窗口 + `ShowWindow` 的做法拿不到 Qt 的托盘状态，会留下一枚多余的托盘图标。
- 不用 `QLocalServer`：`wbsync.spec` 把 `PySide6.QtNetwork` 与 `qt6network.dll`
  一起裁掉了（检查更新只走 Python 标准库），为单实例把这 1.7 MB 加回来不值。

## 只在 Windows 生效

本项目只发布 Windows exe；其它平台 `acquire()` 直接放行，不拦、也不假装支持。

## 出错时的取向

互斥量建不出来（权限、内存）时**放行**：宁可多开一个窗口，也不能因为一个
后台机制出错就让用户打不开软件。
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import hashlib
import json
import os
import sys
import time
from pathlib import Path

from . import paths, winproc

ERROR_ALREADY_EXISTS = 183
HWND_BROADCAST = 0xFFFF
SHOW_MESSAGE = "Buddy-atlas-show"

MARKER_NAME = "wbsync-instance.json"

# `MSG.message` 的字节偏移：x86/x64 都按这个字段自己算，不写死 8
_MSG_OFFSET = wt.MSG.message.offset

_message_id = 0


def show_message_id() -> int:
    """「请把窗口叫到前台」的消息号；全进程只注册一次。"""
    global _message_id
    if not _message_id and sys.platform == "win32":
        _message_id = int(ctypes.windll.user32.RegisterWindowMessageW(SHOW_MESSAGE))
    return _message_id


def message_matches(address: int) -> bool:
    """这条 Win32 消息是不是我们要的（只读 `message` 字段，逐消息调用也够快）。"""
    want = show_message_id()
    if not want or not address:
        return False
    try:
        return ctypes.c_uint.from_address(int(address) + _MSG_OFFSET).value == want
    except (TypeError, ValueError):
        return False


def _mutex_name(app_key: str) -> str:
    """`Local\\` 已按登录会话隔离，再带 home 指纹，防止同名不同用户撞车。"""
    seed = hashlib.sha1(str(Path.home()).encode("utf-8")).hexdigest()[:10]
    return f"Local\\{app_key}-{seed}"


def version_parts(text: str) -> tuple[int, ...]:
    """把 `1.22.0` 解析成可比较的整数元组；非数字段按 0，避免异常版本串。"""
    out: list[int] = []
    for part in str(text or "").strip().split("."):
        try:
            out.append(int(part))
        except ValueError:
            out.append(0)
    return tuple(out) or (0,)


def is_older(old: str, new: str) -> bool:
    """old 版本严格低于 new。版本号位数不等时按 0 补齐。"""
    a, b = version_parts(old), version_parts(new)
    width = max(len(a), len(b))
    a += (0,) * (width - len(a))
    b += (0,) * (width - len(b))
    return a < b


def marker_path(base: str | Path | None = None) -> Path:
    return paths.session_data_dir(base) / MARKER_NAME


def write_marker(version: str, base: str | Path | None = None) -> Path | None:
    """记录当前进程的 uid/pid/版本/exe/启动时刻，供后来者判断是否为旧实例。

    失败一律静默 —— 标记只是加速判定的缓存，拿不到就退回"无法证明陈旧则不杀"。
    """
    if sys.platform != "win32":
        return None
    path = marker_path(base)
    try:
        exe = sys.executable or ""
        data = {
            "pid": os.getpid(),
            "version": version,
            "exe": exe,
            "exe_mtime": Path(exe).stat().st_mtime if exe and Path(exe).exists() else 0,
            "started": time.time(),
        }
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        tmp.replace(path)
        return path
    except (OSError, ValueError, TypeError):
        return None


def read_marker(base: str | Path | None = None) -> dict:
    if sys.platform != "win32":
        return {}
    try:
        data = json.loads(marker_path(base).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, UnicodeDecodeError):
        return {}


def clear_marker(base: str | Path | None = None) -> None:
    """只清自己写的标记，避免误删后来者刚写入的新标记。"""
    marker = read_marker(base)
    if marker.get("pid") != os.getpid():
        return
    try:
        marker_path(base).unlink()
    except OSError:
        pass


def stale_pids(
    current_version: str,
    marker: dict | None = None,
    processes: list | None = None,
    base: str | Path | None = None,
) -> list[tuple[int, str]]:
    """判定哪些存活实例可以安全终止。返回 [(pid, 原因)]。

    判据（只终止能证明陈旧的，避免误杀同版本正常实例）：
      * 标记版本低于当前 -> 旧版本实例；
      * 标记记录的 exe 已被覆盖（mtime 变化）-> 运行旧字节的僵尸实例；
      * 无标记但进程存在 -> 无法证明，保守放过（由 `unknown_pids` 另行决定）。
    纯函数：进程列表与标记可注入，便于离线 mock 验证，不依赖 Win32。
    """
    marker = read_marker(base) if marker is None else marker
    rows = list(winproc.iter_processes()) if processes is None else processes
    mine = os.getpid()
    stale: list[tuple[int, str]] = []
    by_pid = {int(p.pid): p for p in rows if p.stem == "buddy-atlas"}

    pid = marker.get("pid")
    if isinstance(pid, int) and pid > 0 and pid != mine and pid in by_pid:
        old_version = str(marker.get("version") or "")
        if old_version and is_older(old_version, current_version):
            stale.append((pid, f"旧版本 {old_version}"))
        else:
            exe = str(marker.get("exe") or "")
            old_mtime = marker.get("exe_mtime")
            try:
                now_mtime = Path(exe).stat().st_mtime if exe and Path(exe).exists() else None
            except OSError:
                now_mtime = None
            if (
                exe and isinstance(old_mtime, (int, float))
                and now_mtime is not None and now_mtime != old_mtime
            ):
                stale.append((pid, "exe 已被覆盖"))
    return stale


class SingleInstance:
    """第一个实例拿到它即「唯一」；后来的实例只负责叫醒前者。"""

    def __init__(self, app_key: str) -> None:
        self._app_key = app_key
        self._mutex = 0

    def acquire(self) -> bool:
        """拿到唯一性返回 True；已有实例在跑返回 False。"""
        if sys.platform != "win32":
            return True
        k32 = ctypes.windll.kernel32
        k32.SetLastError(0)
        handle = k32.CreateMutexW(None, False, _mutex_name(self._app_key))
        if not handle:
            # 建不出来就放行，见模块说明「出错时的取向」
            return True
        if k32.GetLastError() == ERROR_ALREADY_EXISTS:
            k32.CloseHandle(handle)
            return False
        self._mutex = handle
        return True

    def write_marker(self, version: str, base: str | Path | None = None) -> Path | None:
        """本实例接管成功后登记身份（转发到模块级函数，便于统一调用点）。"""
        return write_marker(version, base)

    def notify_existing(self) -> bool:
        """让已有实例把窗口抬到前台；它收在托盘里也接得住。"""
        if sys.platform != "win32":
            return False
        msg = show_message_id()
        if not msg:
            return False
        return bool(ctypes.windll.user32.PostMessageW(HWND_BROADCAST, msg, 0, 0))

    def retire_stale(self, current_version: str, base: str | Path | None = None) -> list[str]:
        """终止陈旧的旧实例，成功后本进程即可重新 acquire。

        返回被终止实例的原因列表（空＝没动任何进程）。只对"能证明陈旧"的
        实例下手：标记版本更低、或 exe 在它启动后被覆盖。同版本实例一律不动，
        重复双击仍然只是把窗口叫到前台。
        """
        if sys.platform != "win32":
            return []
        reasons: list[str] = []
        for pid, why in stale_pids(current_version, marker=None, base=base):
            # 先尝试优雅关闭，顽固的再强杀；onefile 有父子两个进程，
            # 按镜像名找不到单pid，这里直接对目标 pid 操作即可。
            if winproc.terminate(pid):
                reasons.append(f"pid {pid}（{why}）")
        if reasons:
            # 等互斥量随旧进程退出而释放，再给内核一点时间
            time.sleep(0.6)
        return reasons

    def release(self) -> None:
        """显式放掉互斥量（进程退出时内核也会放，这里只是不依赖那一步）。"""
        if self._mutex:
            ctypes.windll.kernel32.CloseHandle(self._mutex)
            self._mutex = 0
