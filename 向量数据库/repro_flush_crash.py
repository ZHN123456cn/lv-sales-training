"""最小复现：定位 milvus-lite 在 Windows 上的崩溃边界。

用法: python _probe_min.py <mode>
mode: search_noflush | flush_only | flush_search | reopen_search
"""

from __future__ import annotations

import sys

import numpy as np
from pymilvus import MilvusClient

DIM = 32
DB = "./data/_min.db"
COLL = "m1"


def vec(n: int) -> list[list[float]]:
    v = np.random.randn(n, DIM).astype(np.float32)
    v /= np.linalg.norm(v, axis=1, keepdims=True)
    return v.tolist()


def main() -> None:
    mode = sys.argv[1]
    print(f"MODE {mode}", flush=True)
    c = MilvusClient(DB)
    if c.has_collection(COLL):
        c.drop_collection(COLL)
    c.create_collection(COLL, dimension=DIM)
    print("created", flush=True)

    c.insert(COLL, [{"id": i, "vector": vec(1)[0]} for i in range(100)])
    print("inserted", flush=True)

    if mode in ("flush_only", "flush_search"):
        c.flush(COLL)
        print("flushed", flush=True)

    if mode in ("search_noflush", "flush_search"):
        r = c.search(COLL, data=vec(1), limit=5)
        print("searched hits", len(r[0]), flush=True)

    if mode == "reopen_search":
        c.close()
        print("closed, reopen", flush=True)
        c2 = MilvusClient(DB)
        r = c2.search(COLL, data=vec(1), limit=5)
        print("reopen searched hits", len(r[0]), flush=True)

    print("DONE", flush=True)


if __name__ == "__main__":
    main()
