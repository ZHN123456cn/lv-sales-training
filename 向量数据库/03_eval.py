"""跑同一套 24 题，对比哈希向量与 bge 向量。

判定口径与 backend/scripts/eval_retrieval.py 完全一致：
    expect_file 出现在 source 里 且 expect_heading 出现在 heading 里 才算命中。
不一致的话，两边数字没法放在一张表里比。

同时记录覆盖外题目的 top1 分数——它决定"拒答阈值"能不能立得住：
可答与不可答的分数如果完全重叠，阈值就是摆设。
"""
from __future__ import annotations

import json
import statistics
import sys
from pathlib import Path

from qdrant_client import QdrantClient

from embed import BgeEncoder, HashEncoder

HERE = Path(__file__).parent
ROOT = HERE.parent
DATA = HERE / "data"
QUESTIONS = ROOT / "backend" / "data" / "eval_questions.json"
TOP_K = 5


def match(hit_payload: dict, item: dict) -> bool:
    if not item.get("expect_heading"):
        return False
    return (
        item["expect_file"] in (hit_payload.get("source") or "")
        and item["expect_heading"] in (hit_payload.get("heading") or "")
    )


def evaluate(name: str, encoder, client: QdrantClient, items: list[dict]) -> dict:
    rows = []
    for item in items:
        qv = encoder.encode_query(item["query"])
        hits = client.query_points(
            collection_name=name, query=qv.tolist(), limit=TOP_K, with_payload=True
        ).points
        rank = 0
        for i, h in enumerate(hits, 1):
            if match(h.payload, item):
                rank = i
                break
        rows.append({
            "id": item["id"],
            "type": item["type"],
            "query": item["query"],
            "rank": rank,
            "top1_score": round(float(hits[0].score), 4) if hits else 0.0,
            "top1_heading": hits[0].payload.get("heading", "") if hits else "",
            "expected": f"{item.get('expect_file') or '-'} {item.get('expect_heading') or ''}".strip(),
        })

    ans = [r for r in rows if r["type"] == "answerable"]
    oos = [r for r in rows if r["type"] == "out_of_scope"]

    def rate(k: int) -> float:
        return sum(1 for r in ans if 0 < r["rank"] <= k) / len(ans)

    mrr = sum(1 / r["rank"] for r in ans if r["rank"]) / len(ans)
    return {
        "collection": name,
        "dim": encoder.dim,
        "hit@1": round(rate(1), 4),
        "hit@3": round(rate(3), 4),
        "hit@5": round(rate(5), 4),
        "mrr": round(mrr, 4),
        "ans_top1": sorted(r["top1_score"] for r in ans),
        "oos_top1": sorted(r["top1_score"] for r in oos),
        "rows": rows,
    }


def threshold_table(ans: list[float], oos: list[float]) -> list[dict]:
    """阈值扫描：只看向量分数，这一层与 Qdrant 无关，是纯排序能力。"""
    out = []
    for t in (0.2, 0.3, 0.4, 0.5, 0.6, 0.7):
        out.append({
            "threshold": t,
            "answerable_kept": sum(1 for s in ans if s >= t),
            "answerable_total": len(ans),
            "oos_leaked": sum(1 for s in oos if s >= t),
            "oos_total": len(oos),
        })
    return out


def main() -> None:
    items = json.loads(QUESTIONS.read_text(encoding="utf-8"))["items"]
    client = QdrantClient(path=str(DATA / "qdrant"))

    results = []
    for name, enc in (
        ("hash_content", HashEncoder()),
        ("hash_head", HashEncoder()),
        ("bge_content", BgeEncoder()),
        ("bge_head", BgeEncoder()),
    ):
        r = evaluate(name, enc, client, items)
        r["sweep"] = threshold_table(r["ans_top1"], r["oos_top1"])
        results.append(r)

    print(f"\n{'collection':<14}{'dim':>5}{'hit@1':>8}{'hit@3':>8}{'hit@5':>8}{'MRR':>8}")
    for r in results:
        print(f"{r['collection']:<14}{r['dim']:>5}{r['hit@1']:>8.2f}{r['hit@3']:>8.2f}{r['hit@5']:>8.2f}{r['mrr']:>8.3f}")

    print("\n覆盖外问题的 top1 分数（越低越好，且不能与可答题重叠）:")
    for r in results:
        print(f"  {r['collection']:<14} ans={[round(x,3) for x in r['ans_top1'][:4]]}...  oos={[round(x,3) for x in r['oos_top1']]}")

    print("\n阈值扫描（向量通道）:")
    for r in results:
        print(f"  [{r['collection']}]")
        for s in r["sweep"]:
            print(f"    t={s['threshold']:.1f}  可答保留 {s['answerable_kept']}/{s['answerable_total']}  覆盖外漏放 {s['oos_leaked']}/{s['oos_total']}")

    out = DATA / "result_compare.json"
    out.write_text(json.dumps({"top_k": TOP_K, "results": results}, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n明细 -> {out}")


if __name__ == "__main__":
    main()
