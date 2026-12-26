"""同一事务库只允许一个宿主执行启动恢复、迁移与后台扫描。"""

from __future__ import annotations

import errno
import sys
from pathlib import Path
from typing import BinaryIO

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl


class StorageInUseError(RuntimeError):
    """另一个宿主已经占用本库。"""


def acquire_storage(database: Path) -> BinaryIO:
    """锁定独立文件的首字节。保持文件名稳定，关闭句柄或进程退出即释放。"""
    database = database.resolve()
    database.parent.mkdir(parents=True, exist_ok=True)
    handle = database.with_name(database.name + ".host.lock").open("a+b")
    try:
        if sys.platform == "win32":
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as error:
        handle.close()
        if error.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
            raise StorageInUseError("另一个 dotClaw 正在使用此数据库，请连接已有服务或先退出它。") from error
        raise
    return handle
