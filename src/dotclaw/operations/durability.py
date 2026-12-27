"""每个逻辑根在自己的卷内发布。跨卷完成性由安装级切换日志复核。"""

from __future__ import annotations

import os
from pathlib import Path


def sync_directory(folder: Path) -> None:
    """POSIX 单独持久化目录项。Windows 在重命名时使用写穿标记。"""
    if os.name != "nt":
        descriptor = os.open(folder, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


def ensure_directory(folder: Path) -> None:
    """新建的父目录也必须先于其下的记录发布。"""
    if folder.is_dir():
        return
    if folder.parent == folder:
        raise FileNotFoundError(folder)
    ensure_directory(folder.parent)
    folder.mkdir(mode=0o700, exist_ok=True)
    sync_directory(folder.parent)


def sync_copy(path: Path) -> None:
    """只刷写本次复制的私有文件。Windows 的文件刷新需要写权限。"""
    if path.is_file():
        with path.open("r+b" if os.name == "nt" else "rb") as stream:
            os.fsync(stream.fileno())
    else:
        for child in path.iterdir():
            sync_copy(child)
        sync_directory(path)


def publish(source: Path, target: Path, *, replace: bool = False) -> None:
    """同卷改名。禁止退化为跨卷复制后删除，任一持久化失败都交给上层阻断。"""
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        move = ctypes.WinDLL("kernel32", use_last_error=True).MoveFileExW
        move.argtypes = (wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD)
        move.restype = wintypes.BOOL
        # MOVEFILE_WRITE_THROUGH，只有受管可变记录允许 MOVEFILE_REPLACE_EXISTING。
        if not move(str(source), str(target), 0x8 | int(replace)):
            raise ctypes.WinError(ctypes.get_last_error())
    else:
        if not replace and target.exists():
            raise FileExistsError(target)
        source.replace(target)
        sync_directory(target.parent)
        if target.parent != source.parent:
            sync_directory(source.parent)
