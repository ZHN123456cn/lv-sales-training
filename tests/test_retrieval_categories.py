# -*- coding: utf-8 -*-
"""分类白名单：教练方法论文档不得作为"品牌知识"进入 prompt。

背景（2026-12-05 优化轮次）：
    rag_chunks 里有 3 条 category=general 的教练方法论文档
    （sales_rubric / evidence_based_feedback / rewrite_suggestion_examples）。
    实测「价格异议应该怎么改写话术」的 top-1 就是 Rewrite Suggestion Examples，
    「评分维度有哪些」的 top-1 是 Sales Rubric —— 后者写的是**六维**评分体系，
    和提示词契约要求的五维不是同一套，教练一旦照它打分，解析器就取不到五维。

这里锁三件事：
    1. 生产口径（BRAND_CATEGORIES）下，命中里不能出现 general 分类；
    2. 白名单不能只在向量通道生效——专名通道有独立准入权；
    3. 白名单不掉点：可答题的 hit@1 / hit@3 与不过滤时一致。
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from backend import retrieval
from backend import vector_index

DATA_DIR = Path(__file__).resolve().parents[1] / "backend" / "data"
QUESTIONS = DATA_DIR / "eval_questions.json"


@pytest.fixture(scope="module", autouse=True)
def _load_index():
    n = vector_index.refresh()
    if n == 0:
        pytest.skip("rag_chunks 表为空，跳过检索测试")
    return n


def _items():
    return json.loads(QUESTIONS.read_text(encoding="utf-8"))["items"]


def _match(hit: dict, item: dict) -> bool:
    return bool(item.get("expect_heading")) and (
        item["expect_file"] in (hit.get("source") or "")
        and item["expect_heading"] in (hit.get("heading") or "")
    )


class TestBrandAllowlist:
    def test_brand_only_never_returns_general(self):
        """生产口径下，任何 query 的命中都不能是 general 分类。"""
        for item in _items():
            hits = retrieval.search(
                item["query"], top_k=5, min_score=-1.0,
                categories=retrieval.BRAND_CATEGORIES,
            )
            for h in hits:
                assert (h.get("category") or "").lower() != "general", (
                    f"#{item['id']} 命中了方法论文档：{h.get('heading')}"
                )

    def test_methodology_docs_are_actually_reachable_without_filter(self):
        """反证：不过滤时这些文档确实会被检索到（否则白名单是空转）。"""
        hits = retrieval.search("评分维度有哪些", top_k=5, min_score=-1.0)
        assert any((h.get("category") or "") == "general" for h in hits), (
            "不过滤时也没检索到 general 文档，说明这条测试已经失去意义"
        )

    def test_allowlist_applies_to_strong_channel_too(self):
        """专名通道有独立准入权，白名单必须同样作用在它上面。

        用一个必然走专名通道的 query（点名 Capucines），确认结果里没有 general。
        """
        hits = retrieval.search(
            "Capucines 这款包有什么特别之处", top_k=8, min_score=-1.0,
            categories=retrieval.BRAND_CATEGORIES,
        )
        assert hits
        assert all((h.get("category") or "").lower() == "luxury_sales" for h in hits)

    def test_allowlist_does_not_cost_recall(self):
        """白名单不掉点：可答题 hit@1 / hit@3 必须与不过滤时完全一致。"""
        ans = [it for it in _items() if it["type"] == "answerable"]

        def rates(categories):
            hit1 = hit3 = 0
            for item in ans:
                hits = retrieval.search(
                    item["query"], top_k=5, min_score=-1.0, categories=categories
                )
                if hits and _match(hits[0], item):
                    hit1 += 1
                if any(_match(h, item) for h in hits[:3]):
                    hit3 += 1
            return hit1 / len(ans), hit3 / len(ans)

        base1, base3 = rates(None)
        brand1, brand3 = rates(retrieval.BRAND_CATEGORIES)
        assert (brand1, brand3) == (base1, base3), (
            f"白名单改变了召回：hit@1 {base1:.1%}->{brand1:.1%}，"
            f"hit@3 {base3:.1%}->{brand3:.1%}"
        )
        assert brand1 >= 0.80, f"hit@1={brand1:.1%} 低于 80% 目标"

    def test_evaluation_defaults_to_brand_only(self):
        """教练评估的检索默认就走白名单——这是线上真正会走的路径。"""
        result = retrieval.retrieval_for_evaluation(
            sales_lines=["这款两万是不是有点贵？"],
            customer_lines=["我主要担心太贵了"],
        )
        for h in result["hits"]:
            assert (h.get("category") or "").lower() == "luxury_sales", (
                f"评估检索命中了非品牌资料：{h.get('heading')}"
            )


class TestCategoryFilterUnit:
    """_filter_categories 的边界：大小写、空格、空名单。"""

    def test_case_and_space_insensitive(self):
        hits = [{"category": "Luxury_Sales "}, {"category": "general"}]
        out = retrieval._filter_categories(hits, ["luxury_sales"])
        assert [h["category"] for h in out] == ["Luxury_Sales "]

    def test_missing_category_is_dropped(self):
        hits = [{"category": ""}, {"category": None}, {"category": "luxury_sales"}]
        out = retrieval._filter_categories(hits, ["luxury_sales"])
        assert len(out) == 1

    def test_empty_allowlist_is_noop(self):
        hits = [{"category": "general"}]
        assert retrieval._filter_categories(hits, []) == hits
