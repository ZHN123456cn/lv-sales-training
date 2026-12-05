"""混合召回（向量 + 专名 + BM25 + RRF）的行为契约测试。

为什么这些必须锁死：
    1. **准入规则**是这套检索唯一的安全边界。词法通道一旦获得准入权，
       覆盖外问题（明星同款、数字人民币、集团营收）的资料就会被塞进
       prompt，教练拿着无关资料点评，报告里的"示范话术"就全是编的。
       历史 bug 正是这么来的（实测漏放从 0/4 涨到 4/4）。
    2. **score 的量纲**必须跨通道可比。BM25 绝对分最高 38.81、余弦最高 0.40，
       混用会让教练看到"相关度 38.81"这种没法解读的数字。
    3. **专名通道**是救回"产品名+属性"问法的关键：这类查询的余弦只有
       0.03-0.08，永远过不了 0.20 阈值。

这些测试不依赖外部 LLM，也不需要网络：检索层是纯内存 + MySQL 读。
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
    """把内存检索索引灌上（rag_chunks 已在 MySQL 里）。"""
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


class TestScoreScale:
    """score 必须始终是余弦相似度，不能混进 BM25 分。"""

    def test_score_is_cosine_across_all_channels(self):
        for item in _items():
            for hit in retrieval.search(item["query"], top_k=5):
                assert 0.0 <= hit["score"] <= 1.0, (
                    f"{item['id']} 的 score={hit['score']} 不是余弦口径；"
                    f"BM25 分混进来了（BM25 实测可达 38+）"
                )

    def test_bm25_strength_kept_in_separate_field(self):
        hits = retrieval.search("客户说这个包太贵了，能不能便宜点", top_k=5)
        assert hits
        # 词法通道命中时，强度放在 lexical_score，不污染 score
        for hit in hits:
            if hit.get("lexical_score") is not None:
                assert hit["lexical_score"] > 0


class TestAdmission:
    """准入规则：向量看余弦阈值，专名看标题命中，词法没有准入权。"""

    def test_out_of_scope_questions_leak_nothing_at_production_threshold(self):
        """覆盖外问题在生产阈值下必须检索不到任何资料。"""
        oos = [it for it in _items() if it["type"] == "out_of_scope"]
        assert oos, "评测集里应当有覆盖外题目"
        leaked = []
        for item in oos:
            hits = retrieval.search(item["query"], top_k=5, min_score=retrieval.MIN_SCORE)
            if hits:
                leaked.append((item["id"], item["query"], [h["heading"] for h in hits]))
        assert not leaked, f"覆盖外问题漏放了资料：{leaked}"

    def test_lexical_channel_cannot_admit_by_itself(self):
        """只靠 BM25 命中、余弦不达标的切片，不该被单独放进来。"""
        # "张艺兴同款是哪一款，多少钱" 在词法通道有命中（BM25 10.96），
        # 但向量通道余弦最高只有 0.153 < 0.20，也没有专名命中 -> 必须空。
        hits = retrieval.search("张艺兴同款是哪一款，多少钱", top_k=5)
        assert hits == []

    def test_strong_channel_admits_named_product_chapters(self):
        """点名专名时，标题含该专名的章节必须被放进来（哪怕余弦极低）。"""
        cases = [
            ("Capucines 这款包有什么特别之处", "2.7"),
            ("Neverfull 能不能装下笔记本电脑", "2.5"),
            ("Speedy 都有哪些尺寸可以选", "2.1"),
        ]
        for query, expect_heading in cases:
            hits = retrieval.search(query, top_k=5)
            assert hits, f"{query} 应该命中资料"
            assert any(expect_heading in (h["heading"] or "") for h in hits), (
                f"{query} 应命中 {expect_heading}，实际 {[h['heading'] for h in hits]}"
            )

    def test_strong_channel_requires_heading_hit_not_body_mention(self):
        """正文里顺带提一句不算专名命中，只有标题命中才算。"""
        # "4.7 老客户升级" 正文里提到过 Monogram，但它不是 Monogram 章节。
        hits = retrieval.search("Monogram 老花是什么来历，为什么这么经典", top_k=5)
        for hit in hits:
            heading = hit.get("heading") or ""
            assert "Monogram" in heading or hit.get("strong_rank"), (
                f"标题不含专名的切片不该被专名通道单独放行：{heading}"
            )


class TestRankingQuality:
    """排序质量：混合召回必须明显好于纯向量基线。"""

    def test_hit_at_1_meets_target(self):
        """专名通道上线后 hit@1 从 65% 提到 85%，防止回退。"""
        ans = [it for it in _items() if it["type"] == "answerable"]
        hit1 = 0
        for item in ans:
            hits = retrieval.search(item["query"], top_k=5, min_score=-1.0)
            if hits and _match(hits[0], item):
                hit1 += 1
        rate = hit1 / len(ans)
        assert rate >= 0.80, f"hit@1={rate:.1%}，低于 80% 目标"

    def test_every_answerable_question_has_some_material(self):
        ans = [it for it in _items() if it["type"] == "answerable"]
        empty = [
            it["id"] for it in ans
            if not retrieval.search(it["query"], top_k=5, min_score=retrieval.MIN_SCORE)
        ]
        assert not empty, f"这些可答题在生产阈值下检索不到资料：{empty}"


class TestSearchMulti:
    """多 query 合并：排名键必须存在且能比较。"""

    def test_rrf_score_present_and_sortable(self):
        hits = retrieval.search_multi(
            ["客户说太贵了", "客户担心不实用"], top_k=4, min_score=retrieval.EVAL_MIN_SCORE
        )
        for hit in hits:
            assert "rrf_score" in hit
            assert hit["rrf_score"] > 0

    def test_matched_query_recorded(self):
        hits = retrieval.search_multi(
            ["客户说太贵了", "客户担心不实用"], top_k=4, min_score=retrieval.EVAL_MIN_SCORE
        )
        assert all(h.get("matched_query") for h in hits)
