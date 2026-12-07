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
import sys
from pathlib import Path

ERROR_ALREADY_EXISTS = 183
HWND_BROADCAST = 0xFFFF
SHOW_MESSAGE = "Buddy-atlas-show"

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

    def notify_existing(self) -> bool:
        """让已有实例把窗口抬到前台；它收在托盘里也接得住。"""
        if sys.platform != "win32":
            return False
        msg = show_message_id()
        if not msg:
            return False
        return bool(ctypes.windll.user32.PostMessageW(HWND_BROADCAST, msg, 0, 0))

    def release(self) -> None:
        """显式放掉互斥量（进程退出时内核也会放，这里只是不依赖那一步）。"""
        if self._mutex:
            ctypes.windll.kernel32.CloseHandle(self._mutex)
            self._mutex = 0
