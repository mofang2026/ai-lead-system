"""跨进程写锁：同一份库的写动作串行执行。

为什么需要：面板的每个写动作都会 spawn 一个 Python 进程，调度 tick 在另一个进程，
两者可能同时「生成草稿 / 审核 / 授权 / 联络」。SQLite 只保证单语句原子，不保证
「先读状态、再写」这段业务逻辑的互斥；并发下会出现同一草稿被审两次、同一请求被
授权两次这类问题。

实现：文件锁（Windows `msvcrt.locking` / POSIX `fcntl.flock`），非阻塞重试；
同进程可重入（嵌套调用不自锁）；超时抛 `LockTimeout`，由调用方转成 `LOCKED`。
锁文件只用于互斥，内容仅写 pid 与时间，便于排障。
"""

from __future__ import annotations

import json
import os
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

DEFAULT_TIMEOUT = 5.0
POLL_INTERVAL = 0.1

_held: dict[str, int] = {}


class LockTimeout(RuntimeError):
    """等待写锁超时；调用方应转成 errors.LOCKED，而不是阻塞或重试业务。"""


def lock_path(root: str | Path, name: str = "write") -> Path:
    return Path(root) / "locks" / f"{name}.lock"


def _try_acquire(handle) -> bool:
    try:
        if os.name == "nt":
            import msvcrt
            handle.seek(0)
            # mypy 按运行平台裁剪 os.name 分支：Windows 只查 fcntl 分支、Linux 只查
            # msvcrt 分支，故两边平台专有属性都要豁免，否则 CI 的 Linux 硬门禁会挂。
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)  # type: ignore[attr-defined]
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)  # type: ignore[attr-defined]
        return True
    except OSError:
        return False


def _release(handle) -> None:
    try:
        if os.name == "nt":
            import msvcrt
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)  # type: ignore[attr-defined]
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)  # type: ignore[attr-defined]
    except OSError:
        pass


@contextmanager
def write_lock(root: str | Path, *, name: str = "write",
               timeout: float = DEFAULT_TIMEOUT) -> Iterator[Path]:
    """持有写锁；超时抛 LockTimeout。同进程同路径可重入。"""
    path = lock_path(root, name)
    key = str(path.resolve()) if path.parent.exists() else str(path)
    if _held.get(key):
        _held[key] += 1
        try:
            yield path
        finally:
            _held[key] -= 1
        return

    path.parent.mkdir(parents=True, exist_ok=True)
    handle = path.open("a+", encoding="utf-8")
    deadline = time.monotonic() + max(0.0, timeout)
    try:
        while True:
            if _try_acquire(handle):
                break
            if time.monotonic() >= deadline:
                raise LockTimeout(f"另一个写操作正在进行（{path.name}），请稍后重试")
            time.sleep(POLL_INTERVAL)
        _held[key] = 1
        try:
            handle.seek(0)
            handle.truncate()
            handle.write(json.dumps({"pid": os.getpid(),
                                     "at": time.strftime("%Y-%m-%d %H:%M:%S")},
                                    ensure_ascii=False))
            handle.flush()
        except OSError:
            pass
        try:
            yield path
        finally:
            _held.pop(key, None)
            _release(handle)
    finally:
        handle.close()
