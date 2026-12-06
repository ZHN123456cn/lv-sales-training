# -*- coding: utf-8 -*-
"""知识库从 markdown 重建：切片规则必须与历史 Chroma 切片逐字一致。

背景（2026-12-05 优化轮次）：
    rag_chunks 此前只能从 data/chroma_db/chroma.sqlite3 迁移，而那个库
    不在版本库里（chromadb 的 Rust 绑定在 Python 3.12 上打开即段错误）。
    于是 clone 下来的仓库知识库是空的，检索测试全部 skip，CI 无法验证
    检索链路。

    现在 backend/scripts/ingest_knowledge.py 直接读仓库里的
    luxury_sales/*.md 重建切片。实测与线上 53 条品牌切片逐字一致。

这里锁住切片规则本身（不依赖数据库）：
    1. 按 H2 切段，文件级引言不进切片；
    2. chunk_id / source_path 带段序号，document_id 是文件级路径；
    3. heading_path = "<H1> > <H2>"；
    4. content = "# H1\n## H2\n\n<正文>"；
    5. README 不入库。

教练方法论文档走**另一套**规则（整篇一条、chunk_id 就是文件名），
见 TestBuildGeneralChunks。
"""
from __future__ import annotations

from pathlib import Path

import pytest

from backend.scripts.ingest_knowledge import build_chunks, split_sections

PROJECT_ROOT = Path(__file__).resolve().parents[1]


class TestSplitSections:
    def test_splits_on_h2(self):
        h1, sections = split_sections(
            "# 标题\n\n> 引言\n\n## 1.1 第一段\n正文一\n\n---\n\n"
            "## 1.2 第二段\n正文二\n"
        )
        assert h1 == "标题"
        assert [s[0] for s in sections] == ["1.1 第一段", "1.2 第二段"]

    def test_intro_is_not_part_of_first_section(self):
        _h1, sections = split_sections("# T\n\n> 引言\n\n## 1.1 A\n正文\n")
        assert "引言" not in sections[0][1]

    def test_body_keeps_trailing_separator(self):
        _h1, sections = split_sections(
            "# T\n\n## 1.1 A\n正文\n\n---\n\n## 1.2 B\n正文\n"
        )
        assert sections[0][1].endswith("---")

    def test_no_h2_returns_no_sections(self):
        h1, sections = split_sections("# 只有标题\n\n正文\n")
        assert h1 == "只有标题"
        assert sections == []


@pytest.fixture(scope="module")
def chunks():
    return build_chunks(PROJECT_ROOT)


@pytest.fixture(scope="module")
def brand_chunks(chunks):
    return [c for c in chunks if c["category"] == "luxury_sales"]


@pytest.fixture(scope="module")
def general_chunks(chunks):
    return [c for c in chunks if c["category"] == "general"]


class TestBuildChunks:

    def test_produces_brand_chunks(self, brand_chunks):
        assert len(brand_chunks) == 53, (
            f"品牌切片应为 53 条，实际 {len(brand_chunks)}"
        )

    def test_total_is_56(self, chunks):
        """53 条品牌 + 3 条教练方法论 = 56，和线上库一致。"""
        assert len(chunks) == 56, f"总切片应为 56 条，实际 {len(chunks)}"

    def test_readme_is_excluded(self, brand_chunks):
        assert not [c for c in brand_chunks if "README" in c["chunk_id"]]

    def test_chunk_id_and_source_path(self, brand_chunks):
        for c in brand_chunks:
            assert "#" in c["chunk_id"]
            assert c["source_path"] == c["chunk_id"]
            assert c["document_id"] == c["chunk_id"].split("#")[0]

    def test_heading_path_shape(self, brand_chunks):
        for c in brand_chunks:
            assert " > " in c["heading_path"], c
            _head, title = c["heading_path"].split(" > ")
            assert title == c["title"]

    def test_content_shape(self, brand_chunks):
        for c in brand_chunks:
            lines = c["content"].split("\n")
            assert lines[0].startswith("# ")
            assert lines[1].startswith("## ")
            assert lines[2] == ""

    def test_known_heading_is_exact(self, brand_chunks):
        """锁一条具体切片：字段写错时这里会第一时间炸。"""
        target = next(
            c for c in brand_chunks
            if c["chunk_id"] == "luxury_sales/02_LV产品基础.md#0"
        )
        assert target["title"] == "2.1 Speedy"
        assert target["heading_path"] == "02 LV 产品基础 > 2.1 Speedy"
        assert target["content"].startswith("# 02 LV 产品基础\n## 2.1 Speedy\n\n")
        assert "Speedy 最初于 1930 年推出" in target["content"]


class TestBuildGeneralChunks:
    """教练方法论文档：整篇一条，chunk_id 就是文件名。

    这 3 篇的原始出处是 project_class_all_ragplus submodule 里的
    workspace_coach/skills/coach_evaluation_skill/references/，
    而该 submodule 不在 .gitmodules 里（只有一条 gitlink，没有映射），
    CI 拉不下来。vendored 进 backend/data/general/ 之后，
    任何机器上重建出来的都是同样的 56 条，
    分类白名单的"反证"用例在 CI 上也才真正有意义。
    """

    def test_three_general_docs(self, general_chunks):
        assert len(general_chunks) == 3, (
            f"教练方法论文档应为 3 条，实际 {len(general_chunks)}"
        )

    def test_chunk_id_has_no_directory_or_index(self, general_chunks):
        for c in general_chunks:
            assert "/" not in c["chunk_id"], c
            assert "#" not in c["chunk_id"], c
            assert c["source_path"] == c["chunk_id"]
            assert c["document_id"] == c["chunk_id"]

    def test_heading_path_is_empty(self, general_chunks):
        """这些文档没有章节层级，heading_path 必须为空。"""
        for c in general_chunks:
            assert c["heading_path"] == "", c

    def test_content_is_whole_file(self, general_chunks):
        for c in general_chunks:
            assert c["content"].startswith("# ")
            assert not any(
                line.startswith("## ") for line in c["content"].splitlines()
            ), c

    def test_sales_rubric_is_present_and_verbatim(self, general_chunks):
        """锁一条：sales_rubric 写的是六维评分体系，白名单要挡的就是它。"""
        target = next(
            c for c in general_chunks if c["chunk_id"] == "sales_rubric.md"
        )
        assert target["title"] == "Sales Rubric"
        assert "六个默认评分维度" in target["content"]
