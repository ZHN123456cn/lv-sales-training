"""Milvus 分区 / partition key / 标量过滤的语义验证。

约束（必须先读）：本机 milvus-lite 3.x 的 flush 路径段错误（详见 README），
因此本脚本：
  1. 打 _milvus_win_compat 的两个补丁（rename 语义 + 抬高 flush 阈值）
  2. 每个用例独立 DB 文件，绝不 drop_collection（drop 会强制 flush → 崩）
  3. 数据只在内存态，进程退出即丢

产出是**语义正确性证据**，不是持久化验证。
"""

from __future__ import annotations

import os
import shutil
import statistics
import time

import numpy as np

import _milvus_win_compat as compat

compat.apply()

from pymilvus import DataType, MilvusClient  # noqa: E402

ROOT = "C:/Users/Administrator/AppData/Local/Temp/mv_ascii"
DIM = 512  # 与 bge-small-zh-v1.5 一致
SEED = 20261207


def hr(title: str) -> None:
    print(f"\n{'='*68}\n{title}\n{'='*68}", flush=True)


def new_db(tag: str) -> MilvusClient:
    p = f"{ROOT}/sem_{tag}.db"
    if os.path.exists(p):
        shutil.rmtree(p)
    return MilvusClient(p)


def unit(n: int, gen: np.random.Generator) -> list[list[float]]:
    v = gen.standard_normal((n, DIM)).astype(np.float32)
    v /= np.linalg.norm(v, axis=1, keepdims=True)
    return v.tolist()


# ── A. 手动分区 ────────────────────────────────────────────────
def test_manual_partition() -> dict:
    hr("A. 手动分区：partition_names 是否真的裁剪搜索范围")
    c = new_db("part")
    name = "lv_manual"
    c.create_collection(name, dimension=DIM)
    for p in ("p_luxury", "p_entry"):
        c.create_partition(name, p)

    g = np.random.default_rng(1)
    rows_lux = [{"id": i, "vector": unit(1, g)[0], "band": "luxury"} for i in range(300)]
    rows_ent = [{"id": 10000 + i, "vector": unit(1, g)[0], "band": "entry"} for i in range(300)]
    c.insert(name, rows_lux, partition_name="p_luxury")
    c.insert(name, rows_ent, partition_name="p_entry")
    print(f"  写入 p_luxury=300  p_entry=300（共 600）", flush=True)

    q = unit(1, np.random.default_rng(99))
    r_all = c.search(name, data=q, limit=10, output_fields=["band"])
    r_lux = c.search(name, data=q, limit=10, partition_names=["p_luxury"], output_fields=["band"])
    bands_all = [h["entity"]["band"] for h in r_all[0]]
    bands_lux = [h["entity"]["band"] for h in r_lux[0]]
    print(f"  全库搜索 band: {dict((b, bands_all.count(b)) for b in set(bands_all))}", flush=True)
    print(f"  仅 p_luxury:  {dict((b, bands_lux.count(b)) for b in set(bands_lux))}", flush=True)
    ok = set(bands_lux) == {"luxury"}
    print(f"  -> 分区裁剪: {'生效' if ok else '失效（越界）'}", flush=True)

    def med(**kw) -> float:
        ts = []
        for _ in range(40):
            t = time.perf_counter()
            c.search(name, data=q, limit=10, **kw)
            ts.append((time.perf_counter() - t) * 1000)
        return statistics.median(ts)

    t_all, t_part = med(), med(partition_names=["p_luxury"])
    print(f"  中位延迟: 全库 {t_all:.2f}ms | 单分区 {t_part:.2f}ms | 差 {t_all-t_part:+.2f}ms", flush=True)
    c.close()
    return {"crop_ok": ok, "lat_all_ms": round(t_all, 2), "lat_part_ms": round(t_part, 2)}


# ── B. partition key ─────────────────────────────────────────
def test_partition_key() -> dict:
    hr("B. partition key：多租户哈希分桶 + 租户过滤")
    c = new_db("pkey")
    name = "lv_pkey"
    schema = c.create_schema(auto_id=False, enable_dynamic_field=False)
    schema.add_field("id", DataType.INT64, is_primary=True)
    schema.add_field("vector", DataType.FLOAT_VECTOR, dim=DIM)
    schema.add_field("tenant", DataType.VARCHAR, max_length=64, is_partition_key=True)
    schema.add_field("category", DataType.VARCHAR, max_length=64)
    schema.add_field("price", DataType.INT64)
    idx = c.prepare_index_params()
    idx.add_index(field_name="vector", index_type="FLAT", metric_type="COSINE")
    c.create_collection(name, schema=schema, index_params=idx)

    desc = c.describe_collection(name)
    pk_fields = [f["name"] for f in desc["fields"] if f.get("is_partition_key")]
    print(f"  is_partition_key 字段: {pk_fields}", flush=True)

    tenants = [f"store_{i}" for i in range(5)]
    g = np.random.default_rng(2)
    rows = [
        {
            "id": i,
            "vector": unit(1, g)[0],
            "tenant": tenants[i % len(tenants)],
            "category": ["bag", "wallet", "shoe"][i % 3],
            "price": 1000 + (i % 50) * 100,
        }
        for i in range(1000)
    ]
    c.insert(name, rows)
    print(f"  写入 1000 条 / 5 租户（哈希分桶）", flush=True)

    q = unit(1, np.random.default_rng(98))
    r1 = c.search(name, data=q, limit=50, filter='tenant == "store_2"', output_fields=["tenant"])
    s1 = set(h["entity"]["tenant"] for h in r1[0])
    print(f"  filter tenant=='store_2' → 租户集合 {s1}", flush=True)

    r2 = c.search(
        name, data=q, limit=50,
        filter='tenant == "store_2" and category == "bag" and price > 2000',
        output_fields=["tenant", "category", "price"],
    )
    rows2 = [(h["entity"]["tenant"], h["entity"]["category"], h["entity"]["price"]) for h in r2[0]]
    ok2 = all(t == "store_2" and cat == "bag" and p > 2000 for t, cat, p in rows2)
    print(f"  复合过滤 tenant+category+price → {len(rows2)} 条, 全部满足={ok2}", flush=True)

    r3 = c.search(name, data=q, limit=50, filter='tenant in ["store_0", "store_1"]', output_fields=["tenant"])
    s3 = set(h["entity"]["tenant"] for h in r3[0])
    print(f"  IN 过滤 → 租户集合 {s3}", flush=True)

    r4 = c.search(name, data=q, limit=50, filter='category like "ba%"', output_fields=["category"])
    s4 = set(h["entity"]["category"] for h in r4[0])
    print(f"  LIKE 'ba%' → 分类集合 {s4}", flush=True)

    c.close()
    return {
        "pk_field": pk_fields,
        "tenant_isolated": s1 == {"store_2"},
        "compound_ok": ok2,
        "in_ok": s3 <= {"store_0", "store_1"},
        "like_ok": s4 == {"bag"},
    }


# ── C. 标量索引代价 ──────────────────────────────────────────
def test_scalar_index() -> dict:
    hr("C. 标量索引（INVERTED / STL_SORT）对过滤延迟的影响")
    out = {}
    for tag, with_idx in (("noidx", False), ("idx", True)):
        c = new_db(f"idx_{tag}")
        name = "lv_scalar"
        schema = c.create_schema(auto_id=False, enable_dynamic_field=False)
        schema.add_field("id", DataType.INT64, is_primary=True)
        schema.add_field("vector", DataType.FLOAT_VECTOR, dim=DIM)
        schema.add_field("category", DataType.VARCHAR, max_length=32)
        schema.add_field("price", DataType.INT64)
        idx = c.prepare_index_params()
        idx.add_index(field_name="vector", index_type="FLAT", metric_type="COSINE")
        if with_idx:
            idx.add_index(field_name="category", index_type="INVERTED")
            idx.add_index(field_name="price", index_type="STL_SORT")
        c.create_collection(name, schema=schema, index_params=idx)

        g = np.random.default_rng(3)
        c.insert(name, [
            {"id": i, "vector": unit(1, g)[0], "category": f"c{i%20}", "price": i % 500}
            for i in range(4000)
        ])
        q = unit(1, np.random.default_rng(97))
        for _ in range(3):
            c.search(name, data=q, limit=10, filter='category == "c7"')
        ts = []
        for _ in range(50):
            t = time.perf_counter()
            c.search(name, data=q, limit=10, filter='category == "c7" and price > 250')
            ts.append((time.perf_counter() - t) * 1000)
        out[tag] = statistics.median(ts)
        c.close()
        print(f"  {'有' if with_idx else '无'}标量索引: {out[tag]:.2f}ms", flush=True)
    print(f"  变化 {out['idx'] - out['noidx']:+.2f}ms（4000 条基数低，收益/代价都小）", flush=True)
    return {k: round(v, 2) for k, v in out.items()}


def main() -> None:
    from importlib.metadata import version

    print(f"Milvus 语义验证 | pymilvus {version('pymilvus')} | milvus-lite {version('milvus-lite')}", flush=True)
    print(f"补丁状态: {compat.info()}", flush=True)
    out = {}
    for fn in (test_manual_partition, test_partition_key, test_scalar_index):
        try:
            out[fn.__name__] = fn()
        except Exception as e:  # noqa: BLE001
            print(f"  !! {fn.__name__}: {type(e).__name__}: {str(e)[:160]}", flush=True)
            out[fn.__name__] = {"error": str(e)[:160]}
    hr("汇总")
    for k, v in out.items():
        print(f"  {k}: {v}", flush=True)


if __name__ == "__main__":
    main()
