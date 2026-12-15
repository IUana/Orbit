"""复制到系统剪贴板（D64）：TUI 的 /copy 用。

为什么要自己写：全屏 TUI 开了鼠标捕获（滚轮翻对话区要用），终端自己的拖选被占用。按住 Shift 绕过捕获
在 Windows Terminal 里可以，但 12-11 用户实测在自己的终端里不行。所以提供两条路：F2 临时关掉鼠标捕获
（用终端自己的拖选），以及 /copy 直接把文字放进剪贴板，不依赖终端。

只用标准库：Windows 走 Win32 剪贴板 API（CF_UNICODETEXT，中文不乱码）；macOS 走 pbcopy；
Linux 依次试 wl-copy / xclip / xsel。都不行时抛 ClipboardError，TUI 提示用 F2 拖选。
"""
import shutil
import subprocess
import sys
import time


class ClipboardError(RuntimeError):
    pass


def _win_copy(text: str):
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    # 64 位下句柄是指针宽度：不声明 argtypes / restype 会被截成 int
    user32.OpenClipboard.argtypes = [wintypes.HWND]
    user32.OpenClipboard.restype = wintypes.BOOL
    user32.EmptyClipboard.restype = wintypes.BOOL
    user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
    user32.SetClipboardData.restype = wintypes.HANDLE
    user32.CloseClipboard.restype = wintypes.BOOL
    kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
    kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalLock.restype = wintypes.LPVOID
    kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalFree.argtypes = [wintypes.HGLOBAL]

    data = text.encode("utf-16-le") + b"\x00\x00"
    for _ in range(10):                      # 别的程序可能正占着剪贴板，稍等重试
        if user32.OpenClipboard(None):
            break
        time.sleep(0.05)
    else:
        raise ClipboardError("剪贴板被别的程序占用")
    try:
        user32.EmptyClipboard()
        handle = kernel32.GlobalAlloc(0x0002, len(data))      # GMEM_MOVEABLE
        if not handle:
            raise ClipboardError("分配剪贴板内存失败")
        ptr = kernel32.GlobalLock(handle)
        ctypes.memmove(ptr, data, len(data))
        kernel32.GlobalUnlock(handle)
        if not user32.SetClipboardData(13, handle):             # CF_UNICODETEXT；成功后内存归系统管
            kernel32.GlobalFree(handle)
            raise ClipboardError("写入剪贴板失败")
    finally:
        user32.CloseClipboard()


def _pipe_copy(cmd: list[str], text: str):
    try:
        subprocess.run(cmd, input=text.encode("utf-8"), check=True, timeout=5,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError) as e:
        raise ClipboardError(f"{cmd[0]} 失败：{e}") from e


def copy_text(text: str) -> None:
    if sys.platform == "win32":
        _win_copy(text)
        return
    if sys.platform == "darwin":
        _pipe_copy(["pbcopy"], text)
        return
    for cmd in (["wl-copy"], ["xclip", "-selection", "clipboard"], ["xsel", "--clipboard", "--input"]):
        if shutil.which(cmd[0]):
            _pipe_copy(cmd, text)
            return
    raise ClipboardError("没找到可用的剪贴板工具（wl-copy / xclip / xsel）")


__all__ = ["ClipboardError", "copy_text"]
