"""知识库检索评测：给"优化前/优化后"提供可比数字。

指标口径（写进简历前先看这里）：
  - hit@k   : 前 k 条里出现正确出处的题目占比
  - MRR     : 正确出处排名的倒数均值（第 1 名=1.0，第 3 名=0.33）
  - 可答题有资料: 阈值下仍然检索到**任意**资料的题目占比（越高越好）
  - 正确资料保留 : 阈值下仍然检索到**正确出处**的题目占比（越高越好）
  - 覆盖外漏放   : 覆盖外题目中，阈值下仍有资料被塞进 prompt 的占比（越低越好）

关于阈值扫描为什么必须真调 search()：
    检索的"准入"是**多通道规则**，不是"按某个分数过滤"——
    向量通道看余弦阈值，专名通道可以绕过阈值直接放行。
    所以不能拿一份"关掉阈值的全量结果"再按分数事后过滤来模拟，
    那样模拟出来的漏放率跟线上真实行为对不上（早期版本就是这么算错的：
    词法通道的 BM25 分被当成相似度，测出 4/4 漏放，线上却未必如此）。
    现在每一档阈值都**真的调用一次 retrieval.search()**，测的就是线上行为。

用法：
    python backend/scripts/eval_retrieval.py                 # 打印 + 阈值扫描
    python backend/scripts/eval_retrieval.py --save baseline  # 额外存基线 JSON
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT_ROOT))

from backend import retrieval  # noqa: E402

DATA_DIR = PROJECT_ROOT / "backend" / "data"
QUESTIONS = DATA_DIR / "eval_questions.json"


def _match(hit: dict, item: dict) -> bool:
    """命中判定：出处文件 + 章节号同时对上才算对。"""
    if not item.get("expect_heading"):
        return False
    return (
        item["expect_file"] in (hit.get("source") or "")
        and item["expect_heading"] in (hit.get("heading") or "")
    )


def run(top_k: int = 5, categories: list[str] | None = None) -> dict:
    items = json.loads(QUESTIONS.read_text(encoding="utf-8"))["items"]
    rows = []
    for item in items:
        # 关闭阈值，拿完整排名，用于算 hit@k 与 MRR（纯排序能力）
        hits = retrieval.search(
            item["query"], top_k=top_k, min_score=-1.0, categories=categories
        )
        rank = 0
        for i, h in enumerate(hits, 1):
            if _match(h, item):
                rank = i
                break
        top1 = hits[0]["score"] if hits else 0.0
        rows.append({
            "id": item["id"],
            "type": item["type"],
            "query": item["query"],
            "rank": rank,
            "top1_score": round(top1, 4),
            "top1_heading": hits[0]["heading"] if hits else "",
            # 保留全部命中分数：阈值是按条过滤的，用 top1 分数判断会低估
            "scores": [round(h["score"], 4) for h in hits],
            "correct_score": round(hits[rank - 1]["score"], 4) if rank else 0.0,
            "expected": f"{item.get('expect_file') or '-'} {item.get('expect_heading') or ''}".strip(),
        })

    ans = [r for r in rows if r["type"] == "answerable"]
    oos = [r for r in rows if r["type"] == "out_of_scope"]

    def rate(k: int) -> float:
        return sum(1 for r in ans if 0 < r["rank"] <= k) / len(ans) if ans else 0.0

    mrr = sum(1.0 / r["rank"] for r in ans if r["rank"] > 0) / len(ans) if ans else 0.0

    return {
        "top_k": top_k,
        "answerable": len(ans),
        "out_of_scope": len(oos),
        "hit@1": round(rate(1), 4),
        "hit@3": round(rate(3), 4),
        "hit@5": round(rate(5), 4),
        "mrr": round(mrr, 4),
        "rows": rows,
        "ans_scores": sorted(round(r["top1_score"], 3) for r in ans),
        "oos_scores": sorted(round(r["top1_score"], 3) for r in oos),
    }


def sweep(result: dict, categories: list[str] | None = None) -> list[dict]:
    """阈值扫描：找一个能同时保住可答题、卡住覆盖外题的门槛。

    每一档阈值都真调一次 retrieval.search()，所以测的是线上真实行为。
    """
    ans = [r for r in result["rows"] if r["type"] == "answerable"]
    oos = [r for r in result["rows"] if r["type"] == "out_of_scope"]
    items = {it["id"]: it for it in json.loads(QUESTIONS.read_text(encoding="utf-8"))["items"]}
    out = []
    for t in [x / 100 for x in range(10, 45, 5)]:
        kept = 0
        correct_kept = 0
        leaked = 0
        for r in ans:
            hits = retrieval.search(
                items[r["id"]]["query"], top_k=5, min_score=t, categories=categories
            )
            if hits:
                kept += 1
            if any(_match(h, items[r["id"]]) for h in hits):
                correct_kept += 1
        for r in oos:
            hits = retrieval.search(
                items[r["id"]]["query"], top_k=5, min_score=t, categories=categories
            )
            if hits:
                leaked += 1
        out.append({
            "threshold": t,
            "answerable_with_any_doc": kept,
            "answerable_total": len(ans),
            "correct_doc_kept": correct_kept,
            "oos_leaked": leaked,
            "oos_total": len(oos),
        })
    return out


def print_report(result: dict, table: list[dict], tag: str) -> None:
    print(f"\n=== 检索评测（embedding={tag}，top_k={result['top_k']}）===")
    print(f"可答题 {result['answerable']} 题 / 覆盖外 {result['out_of_scope']} 题")
    print(f"hit@1={result['hit@1']:.1%}  hit@3={result['hit@3']:.1%}  "
          f"hit@5={result['hit@5']:.1%}  MRR={result['mrr']:.3f}")

    print("\n-- 逐题 --")
    for r in result["rows"]:
        flag = "✓" if 0 < r["rank"] <= 3 else ("○" if r["rank"] else "✗")
        rank = f"@{r['rank']}" if r["rank"] else "-"
        print(f"{flag} #{r['id']:>2} {rank:>4} top1={r['top1_score']:.3f} | {r['query'][:26]:28s} "
              f"| 期望 {r['expected'][:30]:32s} | 实际 {r['top1_heading'][:34]}")

    print("\n-- 分数分布 --")
    print("可答题 top1 分数:", result["ans_scores"])
    print("覆盖外 top1 分数:", result["oos_scores"])

    print("\n-- 阈值扫描 --")
    print("阈值  有资料可答  正确资料保留  覆盖外漏放")
    for row in table:
        print(f"{row['threshold']:.2f}  {row['answerable_with_any_doc']:>2}/{row['answerable_total']:<9} "
              f"{row['correct_doc_kept']:>3}/{row['answerable_total']:<9} "
              f"{row['oos_leaked']}/{row['oos_total']}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--save", default="", help="保存基线名，如 baseline")
    ap.add_argument("--tag", default="hash-ngram-1024", help="embedding 方案标识")
    ap.add_argument(
        "--brand-only",
        action="store_true",
        help="只检索 category=luxury_sales（线上生产口径），用于验证分类白名单不掉点",
    )
    args = ap.parse_args()

    categories = list(retrieval.BRAND_CATEGORIES) if args.brand_only else None
    result = run(categories=categories)
    table = sweep(result, categories=categories)
    print_report(result, table, args.tag + (" + brand-only" if args.brand_only else ""))

    if args.save:
        path = DATA_DIR / f"eval_{args.save}.json"
        path.write_text(json.dumps({"tag": args.tag, **result, "sweep": table},
                                   ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n[OK] 基线已保存: {path.relative_to(PROJECT_ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
