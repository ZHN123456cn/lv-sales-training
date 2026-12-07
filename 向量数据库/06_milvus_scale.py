"""Milvus 规模实验：写入吞吐 / 内存 / 过滤代价 / 并发读写。

必须先读 README 的"能力边界"一节。关键前提：
  - milvus-lite 是**纯 Python + faiss** 实现，不是真 Milvus 的 C++ 内核
  - 本机 flush 段错误，已用补丁把 flush 阈值抬到 1e9，数据只存在内存
  - 因此：内存与"相对比较"可信，**绝对延迟不可外推到真 Milvus**

用法: python 06_milvus_scale.py [n]
"""

from __future__ import annotations

import os
import shutil
import statistics
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import psutil

import _milvus_win_compat as compat

compat.apply()

from pymilvus import DataType, MilvusClient  # noqa: E402

ROOT = "C:/Users/Administrator/AppData/Local/Temp/mv_ascii"
DIM = 512
BATCH = 2000


def hr(t: str) -> None:
    print(f"\n{'='*68}\n{t}\n{'='*68}", flush=True)


def rss_mb() -> float:
    return psutil.Process().memory_info().rss / 1024 / 1024


def unit(n: int, gen: np.random.Generator) -> np.ndarray:
    v = gen.standard_normal((n, DIM)).astype(np.float32)
    v /= np.linalg.norm(v, axis=1, keepdims=True)
    return v


def build(n: int) -> tuple[MilvusClient, str, float, float]:
    """建库并分批写入 n 条，返回 (client, collection, 写入秒数, RSS增量)。"""
    db = f"{ROOT}/scale_{n}.db"
    if os.path.exists(db):
        shutil.rmtree(db)
    c = MilvusClient(db)
    name = "lv_scale"
    schema = c.create_schema(auto_id=False, enable_dynamic_field=False)
    schema.add_field("id", DataType.INT64, is_primary=True)
    schema.add_field("vector", DataType.FLOAT_VECTOR, dim=DIM)
    schema.add_field("tenant", DataType.VARCHAR, max_length=64)
    schema.add_field("category", DataType.VARCHAR, max_length=64)
    schema.add_field("price", DataType.INT64)
    idx = c.prepare_index_params()
    idx.add_index(field_name="vector", index_type="FLAT", metric_type="COSINE")
    c.create_collection(name, schema=schema, index_params=idx)

    g = np.random.default_rng(2026)
    tenants = [f"store_{i}" for i in range(10)]
    cats = ["bag", "wallet", "shoe", "accessory"]
    rss0 = rss_mb()
    t0 = time.perf_counter()
    for start in range(0, n, BATCH):
        m = min(BATCH, n - start)
        vecs = unit(m, g)
        rows = [
            {
                "id": start + i,
                "vector": vecs[i].tolist(),
                "tenant": tenants[(start + i) % 10],
                "category": cats[(start + i) % 4],
                "price": 1000 + ((start + i) % 200) * 50,
            }
            for i in range(m)
        ]
        c.insert(name, rows)
        del rows, vecs
        if (start // BATCH) % 10 == 0:
            print(f"    ...{start + m:>6} 条, RSS {rss_mb():.0f}MB", flush=True)
    dur = time.perf_counter() - t0
    return c, name, dur, rss_mb() - rss0


def timed_search(c: MilvusClient, name: str, q: list, rounds: int = 30, **kw) -> dict:
    for _ in range(3):  # 预热
        c.search(name, data=q, limit=10, **kw)
    ts = []
    for _ in range(rounds):
        t = time.perf_counter()
        c.search(name, data=q, limit=10, **kw)
        ts.append((time.perf_counter() - t) * 1000)
    a = np.array(ts)
    return {"p50": float(np.percentile(a, 50)), "p99": float(np.percentile(a, 99)), "n": len(ts)}


def main() -> None:
    n = int(sys.argv[1]) if len(sys.argv) > 1 else 50000
    hr(f"规模实验 n={n}, dim={DIM}")
    print(f"起始 RSS {rss_mb():.0f}MB | 可用内存 {psutil.virtual_memory().available/1024**3:.1f}GB", flush=True)

    c, name, dur, delta = build(n)
    print(f"\n写入 {n} 条: {dur:.1f}s ({n/dur:.0f} 条/s), RSS +{delta:.0f}MB", flush=True)
    print(f"纯向量理论 {n*DIM*4/1024**2:.0f}MB, 实测/理论 = {delta/(n*DIM*4/1024**2):.2f}x", flush=True)

    print(f"\ncount 校验: {c.query(name, filter='id >= 0', output_fields=['count(*)'])}", flush=True)

    q = unit(1, np.random.default_rng(7)).tolist()  # pymilvus 3.x 要求 2D
    hr("搜索延迟：过滤代价")
    r_none = timed_search(c, name, q)
    r_ten = timed_search(c, name, q, filter='tenant == "store_3"')
    r_cmp = timed_search(c, name, q, filter='tenant == "store_3" and category == "bag" and price > 5000')
    print(f"  无过滤        P50 {r_none['p50']:>7.1f}ms  P99 {r_none['p99']:>7.1f}ms", flush=True)
    print(f"  单字段过滤    P50 {r_ten['p50']:>7.1f}ms  P99 {r_ten['p99']:>7.1f}ms  ({r_ten['p50']-r_none['p50']:+.1f}ms)", flush=True)
    print(f"  三字段复合    P50 {r_cmp['p50']:>7.1f}ms  P99 {r_cmp['p99']:>7.1f}ms  ({r_cmp['p50']-r_none['p50']:+.1f}ms)", flush=True)

    hr("并发读（每线程独立 client）")
    print("  注意：Lite 的 search 是纯 Python 实现，单次 2-3s，并发只会更慢；", flush=True)
    print("  这里的数字用于证明'Lite 不可用于性能评估'，不代表真 Milvus。", flush=True)
    read_out = {}
    for threads in (1, 2, 4):
        lat: list[float] = []
        errs: list[str] = []
        lock = threading.Lock()
        per = max(2, 8 // threads)

        def worker(_tid: int) -> None:
            cli = MilvusClient(f"{ROOT}/scale_{n}.db")
            local = []
            try:
                for _ in range(per):
                    t = time.perf_counter()
                    cli.search(name, data=q, limit=10)
                    local.append((time.perf_counter() - t) * 1000)
            except Exception as e:  # noqa: BLE001
                with lock:
                    errs.append(f"{type(e).__name__}: {str(e)[:80]}")
            finally:
                cli.close()
            with lock:
                lat.extend(local)

        t0 = time.perf_counter()
        with ThreadPoolExecutor(max_workers=threads) as pool:
            list(pool.map(worker, range(threads)))
        wall = time.perf_counter() - t0
        total = per * threads
        a = np.array(lat)
        read_out[threads] = {
            "qps": total / wall,
            "p50": float(np.percentile(a, 50)),
            "p99": float(np.percentile(a, 99)),
        }
        print(
            f"  {threads:>2} 线程: {total/wall:>6.1f} QPS | P50 {np.percentile(a,50):>7.1f}ms "
            f"P99 {np.percentile(a,99):>7.1f}ms | 错误 {len(errs)}",
            flush=True,
        )

    hr("并发写（另一个 collection，避免污染读延迟）")
    wname = "lv_write"
    wdb = f"{ROOT}/scale_w.db"
    if os.path.exists(wdb):
        shutil.rmtree(wdb)
    cw = MilvusClient(wdb)
    cw.create_collection(wname, dimension=DIM)
    g = np.random.default_rng(11)
    pool_vecs = unit(4000, g)

    for threads in (1, 2, 4, 8):
        per = 200
        lat = []
        errs = []
        lock = threading.Lock()

        def wworker(tid: int) -> None:
            cli = MilvusClient(wdb)
            local = []
            try:
                for i in range(per):
                    rec = [{"id": tid * 100000 + i, "vector": pool_vecs[(tid * per + i) % 4000].tolist()}]
                    t = time.perf_counter()
                    cli.upsert(wname, rec)
                    local.append((time.perf_counter() - t) * 1000)
            except Exception as e:  # noqa: BLE001
                with lock:
                    errs.append(f"{type(e).__name__}: {str(e)[:80]}")
            finally:
                cli.close()
            with lock:
                lat.extend(local)

        t0 = time.perf_counter()
        with ThreadPoolExecutor(max_workers=threads) as pool:
            list(pool.map(wworker, range(threads)))
        wall = time.perf_counter() - t0
        a = np.array(lat)
        print(
            f"  {threads:>2} 线程 × {per}: {threads*per/wall:>6.0f} ops/s | "
            f"P50 {np.percentile(a,50):>5.2f}ms P99 {np.percentile(a,99):>6.2f}ms | 错误 {len(errs)}",
            flush=True,
        )
        if errs:
            print(f"     首个: {errs[0]}", flush=True)

    print(f"\n结束 RSS {rss_mb():.0f}MB", flush=True)
    cw.close()
    c.close()


if __name__ == "__main__":
    main()
