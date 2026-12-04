"""Chroma 持久化目录的单实例锁。

为什么需要：
    Chroma 的 PersistentClient 不支持多进程共享同一目录。两个进程各持一份
    HNSW 索引并写 link_lists.bin，会把索引写坏；严重时在原生层直接崩
    （Windows 0xC0000005），Python 的 try/except 拦不住，进程无声消失，
    前端只看到请求失败。

策略：
    后端启动时必须独占 data/chroma_db。拿不到锁就明确失败退出，
    而不是"能起来但检索偶发崩"——崩溃无法定位，启动失败可以立刻修。
    OS 级文件锁在进程退出（含崩溃）时自动释放，不会残留死锁。
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import IO

_handle: IO | None = None
_LOCK_OFFSET = 1024


def acquire(lock_path: Path) -> bool:
    """尝试获取独占锁。成功返回 True，已被其他进程占用返回 False。"""
    global _handle
    if _handle is not None:
        return True

    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(lock_path, "a+b")  # 必须可读可写：Windows 的锁定要求文件句柄可写
    try:
        if os.name == "nt":
            import msvcrt

            # 锁第 1024 字节而不是第 0 字节：第 0 字节放的是 pid 文本，
            # 一旦被锁住，另一个进程连"谁占着锁"都读不出来（读会抛
            # OSError，提示里只能显示 unknown）。锁区放在数据之后即可。
            fh.seek(_LOCK_OFFSET)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        return False

    fh.seek(0)
    fh.truncate()
    fh.write(f"pid={os.getpid()}\n".encode())
    fh.flush()
    _handle = fh
    return True


def release() -> None:
    """释放锁（进程退出时 OS 也会自动释放，这里是显式收尾）。"""
    global _handle
    if _handle is None:
        return
    try:
        if os.name == "nt":
            import msvcrt

            _handle.seek(0)
            msvcrt.locking(_handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(_handle.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass
    finally:
        try:
            _handle.close()
        finally:
            _handle = None


def holder_pid(lock_path: Path) -> str:
    """读取锁文件里记录的 PID，仅用于报错提示。

    只返回数字部分：锁文件里存的是 "pid=1234"，而调用方拼的提示语里
    已经带了 "pid=" 前缀，直接返回整行会显示成 "pid=pid=1234"。
    """
    try:
        text = lock_path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return "unknown"
    # 只取文件头那一行 pid=xxx，后面是留给锁区的填充数据
    first = text.splitlines()[0].strip() if text.strip() else ""
    if not first:
        return "unknown"
    _, _, value = first.partition("=")
    return value.strip() or "unknown"
