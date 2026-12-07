"""milvus-lite 在 Windows 上的两处兼容性补丁。

必须最先 import，且在 import pymilvus 之前调用 apply()。

补丁 1：os.rename → os.replace
    milvus-lite 用 os.rename(tmp, target) 原子提交 manifest。POSIX 的 rename
    允许目标已存在，Windows 的 rename 抛 FileExistsError(WinError 183)。
    这不是用法问题，是跨平台语义差异。drop_collection / create_partition
    都会踩到。

补丁 2：MEMTABLE_SIZE_LIMIT → 极大值
    milvus-lite 在 MemTable 满 10000 行时同步 flush，而它的 flush 在本机
    Windows 上必段错误（3.0 与 3.2.2 都复现，ASCII 路径也复现，而 faiss
    写索引、pyarrow 写 parquet 单独测试均正常）。把阈值抬高可让实验在
    内存态跑完，代价是数据不落盘 —— 因此本目录的规模实验只用于测
    吞吐/延迟/内存，不用于验证持久化。

**生产不可用**：这两个补丁只服务本机实验。真 Milvus 应跑在 Linux/Docker，
不需要它们。用它们得到的数据必须标注"内存态"。
"""

from __future__ import annotations

import os

_APPLIED = False


def apply(memtable_limit: int = 10**9) -> None:
    global _APPLIED
    if _APPLIED:
        return

    # 补丁 1：Windows rename 语义
    if os.name == "nt":
        os.rename = os.replace  # type: ignore[assignment]

    # 补丁 2：抬高自动 flush 阈值（必须在 import pymilvus 之后、建集合之前）
    import milvus_lite.engine.collection as _coll

    _coll.MEMTABLE_SIZE_LIMIT = memtable_limit

    # 有些路径会从 constants 直接读，一并改，避免两处阈值不一致
    import milvus_lite.constants as _const

    _const.MEMTABLE_SIZE_LIMIT = memtable_limit

    _APPLIED = True


def info() -> str:
    import milvus_lite.engine.collection as _coll

    return f"rename=os.replace flush_limit={_coll.MEMTABLE_SIZE_LIMIT}"
