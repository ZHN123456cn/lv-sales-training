"""真 Milvus（standalone）的分片 / 分区 / 过滤 / 并发读写实验。

前置：`docker compose -f docker-compose.milvus.yml up -d`，等 standalone healthy。

这个脚本与 05/06 的区别：
  - 连的是真 C++ 内核（19530），不是 milvus-lite 的进程内实现
  - num_shards 真的生效，可用 get_shards 读到
  - 支持标量索引（INVERTED / STL_SORT），可做"有/无索引"的过滤代价对比
  - flush 不会崩，数据持久化，可重启复验
  - 因此它产出的数字才可用于性能结论

用法:
  python 07_milvus_docker.py --n 100000 --dim 768
  python 07_milvus_docker.py --n 10000 --dim 512 --host localhost
"""

from __future__ import annotations

import argparse
import statistics
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import numpy as np
from pymilvus import DataType, MilvusClient, connections

DEFAULT_HOST = "localhost"
DEFAULT_PORT = 19530


def hr(t: str) -> None:
    print(f"\n{'='*70}\n{t}\n{'='*70}", flush=True)


def unit(n: int, dim: int, gen: np.random.Generator) -> np.ndarray:
    v = gen.standard_normal((n, dim)).astype(np.float32)
    v /= np.linalg.norm(v, axis=1, keepdims=True)
    return v


def pct(a: list[float], p: float) -> float:
    return float(np.percentile(np.array(a), p))


def connect(host: str, port: int) -> MilvusClient:
    uri = f"http://{host}:{port}"
    c = MilvusClient(uri=uri)
    ver = c.get_server_version()
    print(f"已连接 {uri} | server {ver}", flush=True)
    return c


# ── 1. 分片是否真的生效 ───────────────────────────────────────
def check_shards(host: str, port: int) -> dict:
    hr("1. 物理分片（num_shards）")
    connections.connect(alias="lab", host=host, port=str(port))
    from pymilvus import Collection, utility

    name = "lv_shard_check"
    if utility.has_collection(name, using="lab"):
        utility.drop_collection(name, using="lab")

    c = MilvusClient(uri=f"http://{host}:{port}")
    c.create_collection(name, dimension=8, num_shards=4, metric_type="COSINE")
    desc = c.describe_collection(name)
    col = Collection(name, using="lab")
    try:
        shards = col.get_shards()
        ids = [s.id for s in shards]
        chans = [s.channel_name for s in shards]
    except Exception as e:  # noqa: BLE001
        ids, chans = [], [f"读取失败: {type(e).__name__}"]
    print(f"  describe.num_shards = {desc.get('num_shards')}", flush=True)
    print(f"  get_shards() = {len(ids)} 个, channel = {chans[:5]}", flush=True)
    ok = len(ids) == 4
    print(f"  -> 分片: {'真实生效（4 个 shard channel）' if ok else '未生效或读取受限'}", flush=True)
    c.drop_collection(name)
    c.close()
    return {"num_shards": desc.get("num_shards"), "shard_count": len(ids), "ok": ok}


# ── 2. 手动分区裁剪 ──────────────────────────────────────────
def check_partition(host: str, port: int, dim: int) -> dict:
    hr("2. 手动分区：搜索是否真的只扫指定分区")
    c = MilvusClient(uri=f"http://{host}:{port}")
    name = "lv_partition"
    if c.has_collection(name):
        c.drop_collection(name)
    c.create_collection(name, dimension=dim, metric_type="COSINE")
    for p in ("p_luxury", "p_entry"):
        c.create_partition(name, p)

    g = np.random.default_rng(1)
    c.insert(name, [{"id": i, "vector": unit(1, dim, g)[0].tolist(), "band": "luxury"} for i in range(2000)],
             partition_name="p_luxury")
    c.insert(name, [{"id": 100000 + i, "vector": unit(1, dim, g)[0].tolist(), "band": "entry"} for i in range(2000)],
             partition_name="p_entry")
    c.flush(name)
    c.load_collection(name)

    q = unit(1, dim, np.random.default_rng(9)).tolist()
    r_all = c.search(name, data=q, limit=10, output_fields=["band"])
    r_lux = c.search(name, data=q, limit=10, partition_names=["p_luxury"], output_fields=["band"])
    b_all = [h["entity"]["band"] for h in r_all[0]]
    b_lux = [h["entity"]["band"] for h in r_lux[0]]
    print(f"  全库 band: {dict((b, b_all.count(b)) for b in set(b_all))}", flush=True)
    print(f"  仅 p_luxury: {dict((b, b_lux.count(b)) for b in set(b_lux))}", flush=True)
    ok = set(b_lux) == {"luxury"}

    def med(**kw) -> float:
        ts = []
        for _ in range(50):
            t = time.perf_counter()
            c.search(name, data=q, limit=10, **kw)
            ts.append((time.perf_counter() - t) * 1000)
        return statistics.median(ts)

    t_all, t_p = med(), med(partition_names=["p_luxury"])
    print(f"  延迟: 全库 {t_all:.2f}ms | 单分区 {t_p:.2f}ms | 差 {t_all-t_p:+.2f}ms", flush=True)
    c.drop_collection(name)
    c.close()
    return {"crop_ok": ok, "lat_all_ms": round(t_all, 2), "lat_part_ms": round(t_p, 2)}


# ── 3. partition key ────────────────────────────────────────
def check_partition_key(host: str, port: int, dim: int) -> dict:
    hr("3. partition key：多租户哈希分桶")
    c = MilvusClient(uri=f"http://{host}:{port}")
    name = "lv_pkey"
    if c.has_collection(name):
        c.drop_collection(name)
    schema = c.create_schema(auto_id=False, enable_dynamic_field=False)
    schema.add_field("id", DataType.INT64, is_primary=True)
    schema.add_field("vector", DataType.FLOAT_VECTOR, dim=dim)
    schema.add_field("tenant", DataType.VARCHAR, max_length=64, is_partition_key=True)
    schema.add_field("category", DataType.VARCHAR, max_length=64)
    schema.add_field("price", DataType.INT64)
    idx = c.prepare_index_params()
    idx.add_index(field_name="vector", index_type="HNSW", metric_type="COSINE", params={"M": 16, "efConstruction": 200})
    c.create_collection(name, schema=schema, index_params=idx, num_partitions=16)
    c.load_collection(name)

    g = np.random.default_rng(2)
    tenants = [f"store_{i}" for i in range(10)]
    rows = [
        {
            "id": i,
            "vector": unit(1, dim, g)[0].tolist(),
            "tenant": tenants[i % 10],
            "category": ["bag", "wallet", "shoe"][i % 3],
            "price": 1000 + (i % 100) * 50,
        }
        for i in range(20000)
    ]
    c.insert(name, rows)
    c.flush(name)

    q = unit(1, dim, np.random.default_rng(8)).tolist()
    r = c.search(name, data=q, limit=50, filter='tenant == "store_3"', output_fields=["tenant"])
    got = set(h["entity"]["tenant"] for h in r[0])
    print(f"  filter tenant=='store_3' → 租户集合 {got}", flush=True)

    r2 = c.search(name, data=q, limit=50, filter='tenant == "store_3" and category == "bag" and price > 3000',
                  output_fields=["tenant", "category", "price"])
    ok2 = all(h["entity"]["tenant"] == "store_3" and h["entity"]["category"] == "bag" and h["entity"]["price"] > 3000
              for h in r2[0])
    print(f"  复合过滤 → {len(r2[0])} 条, 全部满足={ok2}", flush=True)
    c.drop_collection(name)
    c.close()
    return {"tenant_isolated": got == {"store_3"}, "compound_ok": ok2}


# ── 4. 标量索引对过滤的影响（真 Milvus 才支持）────────────────
def check_scalar_index(host: str, port: int, dim: int, n: int) -> dict:
    hr("4. 标量索引对过滤延迟的影响（真 Milvus 支持 INVERTED）")
    out = {}
    for tag, with_idx in (("no_index", False), ("with_index", True)):
        c = MilvusClient(uri=f"http://{host}:{port}")
        name = f"lv_scalar_{tag}"
        if c.has_collection(name):
            c.drop_collection(name)
        schema = c.create_schema(auto_id=False, enable_dynamic_field=False)
        schema.add_field("id", DataType.INT64, is_primary=True)
        schema.add_field("vector", DataType.FLOAT_VECTOR, dim=dim)
        schema.add_field("category", DataType.VARCHAR, max_length=32)
        schema.add_field("price", DataType.INT64)
        idx = c.prepare_index_params()
        idx.add_index(field_name="vector", index_type="HNSW", metric_type="COSINE", params={"M": 16, "efConstruction": 200})
        if with_idx:
            idx.add_index(field_name="category", index_type="INVERTED")
            idx.add_index(field_name="price", index_type="STL_SORT")
        c.create_collection(name, schema=schema, index_params=idx)
        c.load_collection(name)

        g = np.random.default_rng(3)
        batch = 5000
        for s in range(0, n, batch):
            m = min(batch, n - s)
            v = unit(m, dim, g)
            c.insert(name, [
                {"id": s + i, "vector": v[i].tolist(), "category": f"c{(s+i)%20}", "price": (s + i) % 500}
                for i in range(m)
            ])
        c.flush(name)

        q = unit(1, dim, np.random.default_rng(7)).tolist()
        for _ in range(5):
            c.search(name, data=q, limit=10, filter='category == "c7"')
        ts = []
        for _ in range(50):
            t = time.perf_counter()
            c.search(name, data=q, limit=10, filter='category == "c7" and price > 250')
            ts.append((time.perf_counter() - t) * 1000)
        out[tag] = statistics.median(ts)
        c.drop_collection(name)
        c.close()
        print(f"  {tag}: {out[tag]:.2f}ms", flush=True)
    print(f"  标量索引收益: {out['no_index'] - out['with_index']:+.2f}ms", flush=True)
    return {k: round(v, 2) for k, v in out.items()}


# ── 5. 并发写 ───────────────────────────────────────────────
def check_concurrent_write(host: str, port: int, dim: int, per_thread: int = 500) -> dict:
    hr("5. 并发写（每线程独立 client）")
    c = MilvusClient(uri=f"http://{host}:{port}")
    name = "lv_cwrite"
    if c.has_collection(name):
        c.drop_collection(name)
    c.create_collection(name, dimension=dim, metric_type="COSINE")
    c.load_collection(name)
    c.close()

    g = np.random.default_rng(4)
    pool = unit(per_thread * 8, dim, g)
    out = {}
    for threads in (1, 2, 4, 8):
        lat, errs = [], []
        lock = threading.Lock()

        def worker(tid: int) -> None:
            cli = MilvusClient(uri=f"http://{host}:{port}")
            local = []
            try:
                for i in range(per_thread):
                    rec = [{"id": tid * 1000000 + i, "vector": pool[(tid * per_thread + i) % len(pool)].tolist()}]
                    t = time.perf_counter()
                    cli.insert(name, rec)
                    local.append((time.perf_counter() - t) * 1000)
            except Exception as e:  # noqa: BLE001
                with lock:
                    errs.append(f"{type(e).__name__}: {str(e)[:100]}")
            finally:
                cli.close()
            with lock:
                lat.extend(local)

        t0 = time.perf_counter()
        with ThreadPoolExecutor(max_workers=threads) as pool_exec:
            list(pool_exec.map(worker, range(threads)))
        wall = time.perf_counter() - t0
        total = per_thread * threads
        out[threads] = {"qps": round(total / wall, 1), "p50": round(pct(lat, 50), 2), "p99": round(pct(lat, 99), 2),
                        "err": len(errs)}
        print(f"  {threads:>2} 线程 × {per_thread}: {total/wall:>7.1f} ops/s | "
              f"P50 {pct(lat,50):>6.2f}ms P99 {pct(lat,99):>7.2f}ms | 错误 {len(errs)}", flush=True)
        if errs:
            print(f"     首个: {errs[0]}", flush=True)

    c2 = MilvusClient(uri=f"http://{host}:{port}")
    c2.flush(name)
    print(f"  落库校验: {c2.query(name, filter='id >= 0', output_fields=['count(*)'])}", flush=True)
    c2.drop_collection(name)
    c2.close()
    return out


# ── 6. 并发读 ───────────────────────────────────────────────
def check_concurrent_read(host: str, port: int, dim: int, n: int) -> dict:
    hr("6. 并发读（已建 HNSW 索引）")
    c = MilvusClient(uri=f"http://{host}:{port}")
    name = "lv_cread"
    if c.has_collection(name):
        c.drop_collection(name)
    schema = c.create_schema(auto_id=False, enable_dynamic_field=False)
    schema.add_field("id", DataType.INT64, is_primary=True)
    schema.add_field("vector", DataType.FLOAT_VECTOR, dim=dim)
    idx = c.prepare_index_params()
    idx.add_index(field_name="vector", index_type="HNSW", metric_type="COSINE", params={"M": 16, "efConstruction": 200})
    c.create_collection(name, schema=schema, index_params=idx)
    c.load_collection(name)

    g = np.random.default_rng(5)
    batch = 5000
    t0 = time.perf_counter()
    for s in range(0, n, batch):
        m = min(batch, n - s)
        v = unit(m, dim, g)
        c.insert(name, [{"id": s + i, "vector": v[i].tolist()} for i in range(m)])
    c.flush(name)
    build = time.perf_counter() - t0
    print(f"  写入 {n} 条 {build:.1f}s ({n/build:.0f} 条/s)", flush=True)
    c.close()

    q = unit(1, dim, np.random.default_rng(6)).tolist()
    out = {}
    for threads in (1, 2, 4, 8):
        lat, errs = [], []
        lock = threading.Lock()
        per = max(10, 200 // threads)

        def worker(_tid: int) -> None:
            cli = MilvusClient(uri=f"http://{host}:{port}")
            local = []
            try:
                for _ in range(per):
                    t = time.perf_counter()
                    cli.search(name, data=q, limit=10, search_params={"ef": 64})
                    local.append((time.perf_counter() - t) * 1000)
            except Exception as e:  # noqa: BLE001
                with lock:
                    errs.append(f"{type(e).__name__}: {str(e)[:100]}")
            finally:
                cli.close()
            with lock:
                lat.extend(local)

        t0 = time.perf_counter()
        with ThreadPoolExecutor(max_workers=threads) as ex:
            list(ex.map(worker, range(threads)))
        wall = time.perf_counter() - t0
        total = per * threads
        out[threads] = {"qps": round(total / wall, 1), "p50": round(pct(lat, 50), 2), "p99": round(pct(lat, 99), 2),
                        "err": len(errs)}
        print(f"  {threads:>2} 线程: {total/wall:>7.1f} QPS | P50 {pct(lat,50):>6.2f}ms "
              f"P99 {pct(lat,99):>6.2f}ms | 错误 {len(errs)}", flush=True)

    c3 = MilvusClient(uri=f"http://{host}:{port}")
    c3.drop_collection(name)
    c3.close()
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default=DEFAULT_HOST)
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    ap.add_argument("--n", type=int, default=100000, help="并发读实验的数据量")
    ap.add_argument("--dim", type=int, default=768, help="向量维度（bge-base 是 768，bge-small 是 512）")
    args = ap.parse_args()

    hr(f"真 Milvus 实验 | n={args.n} dim={args.dim}")
    c = connect(args.host, args.port)
    c.close()

    results = {}
    for fn in (check_shards, check_partition, check_partition_key):
        try:
            results[fn.__name__] = fn(args.host, args.port) if fn is check_shards else fn(args.host, args.port, args.dim)
        except Exception as e:  # noqa: BLE001
            print(f"  !! {fn.__name__}: {type(e).__name__}: {str(e)[:200]}", flush=True)
            results[fn.__name__] = {"error": str(e)[:200]}

    for name, fn in (
        ("scalar_index", lambda: check_scalar_index(args.host, args.port, args.dim, min(args.n, 100000))),
        ("concurrent_write", lambda: check_concurrent_write(args.host, args.port, args.dim)),
        ("concurrent_read", lambda: check_concurrent_read(args.host, args.port, args.dim, args.n)),
    ):
        try:
            results[name] = fn()
        except Exception as e:  # noqa: BLE001
            print(f"  !! {name}: {type(e).__name__}: {str(e)[:200]}", flush=True)
            results[name] = {"error": str(e)[:200]}

    hr("汇总")
    for k, v in results.items():
        print(f"  {k}: {v}", flush=True)


if __name__ == "__main__":
    main()
