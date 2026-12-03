"""知识检索统一入口：检索 → 阈值过滤 → 组织成可注入 prompt 的参考资料 → 留痕。

为什么单独一层：
    检索质量（embedding 选型 / 混合召回 / 重排）会反复迭代，但
    「检索→过滤→组织→留痕」这条契约不该跟着变。上层（教练评估）只依赖
    本模块的 search() / build_reference_block()，换召回方案时不用改路由。

设计约束（踩过的坑）：
    1. 教练 Agent 的工具白名单是空的——挂工具会让模型陷入工具调用循环
       （实测 20 轮 × 阻塞 LLM = 报告卡几分钟）。所以知识**不用工具取**，
       在评估前由后端取好、直接写进 prompt。
    2. 相似度低于阈值宁可不注入，也不能把弱相关资料塞进去当事实依据：
       教练一旦拿着不相关的资料点评，报告的"示范话术"就会编。
"""
from __future__ import annotations

import json
import re
from typing import Any

from . import database as db

# 相似度阈值（cosine similarity，1 - distance）。
# 标定依据 backend/data/eval_baseline.json 的阈值扫描（hash-ngram-1024 基线）：
#   0.15 → 可答 17/20 有资料、正确资料 15/20、覆盖外漏放 2/4
#   0.20 → 可答 17/20 有资料、正确资料 15/20、覆盖外漏放 0/4   ← 问句式取它
#   0.30 → 可答只剩 7/20（正确资料仍 15，说明分数尺度整体偏低，不是相关性问题）
# 换 embedding（语义模型）后分数尺度完全不同，必须重跑 eval 重新标定，不要沿用此值。
MIN_SCORE = 0.20

# 评估注入用的阈值比 MIN_SCORE 更松：评估的 query 是对话原句（口语、短、信息散），
# 实测同一条正确切片在问句下 0.25、在对话句下只有 0.17。用 0.20 会把大部分场次的
# 资料全砍光，反而让教练回到"凭先验编造"的状态。
# 放行的代价由 prompt 里的【资料使用要求】兜住（必须标来源编号、未覆盖标「需核实」）。
EVAL_MIN_SCORE = 0.15

DEFAULT_TOP_K = 4

# 参考资料在 prompt 里的最大长度，防止把对话挤出上下文
MAX_REFERENCE_CHARS = 1800


def search(query: str, top_k: int = DEFAULT_TOP_K, min_score: float | None = None) -> list[dict]:
    """检索并过滤，返回按相似度降序的命中列表。"""
    if not query or not query.strip():
        return []
    threshold = MIN_SCORE if min_score is None else min_score
    hits = db.vector_search(query.strip(), n_results=max(top_k, 1))

    filtered: list[dict] = []
    for h in hits:
        md = h.get("metadata") or {}
        # Chroma cosine space: distance = 1 - cos_sim
        score = 1.0 - float(h.get("distance") or 0.0)
        if score < threshold:
            continue
        filtered.append({
            "id": h.get("id", ""),
            "heading": md.get("heading_path") or md.get("title") or "",
            "source": md.get("source_path") or "",
            "category": md.get("category") or "",
            "content": h.get("document") or "",
            "score": round(score, 4),
        })
    filtered.sort(key=lambda x: x["score"], reverse=True)
    return filtered[:top_k]


def _truncate(text: str, limit: int) -> str:
    text = re.sub(r"\s+", " ", (text or "").strip())
    return text if len(text) <= limit else text[:limit] + "…"


# 对话式 query 的分数尺度比问句低：整段拼接会把相似度稀释到阈值以下
# （实测拼 5 句后最高分 0.09，拆成单句最高分 0.22）。所以按句检索、再合并。
_SENT_SPLIT = re.compile(r"[。！？!?；;\n]+")


def split_queries(
    sales_lines: list[str],
    customer_lines: list[str],
    max_queries: int = 12,
    min_len: int = 6,
) -> list[str]:
    """把对话拆成检索单元。学员发言优先（评估对象是学员），顾客取最近几句补异议。"""
    def _collect(lines: list[str]) -> list[str]:
        out: list[str] = []
        for line in lines:
            for s in _SENT_SPLIT.split(line or ""):
                s = s.strip()
                if len(s) >= min_len:
                    out.append(s)
        return out

    sales_q = _collect(sales_lines)
    cust_q = _collect(customer_lines)
    # 学员：从头取（开场到成交是一条完整链路）；顾客：取末尾（最后的异议最决定评价）
    picked = sales_q[: max_queries - 4] + cust_q[-4:]
    seen, uniq = set(), []
    for q in picked:
        if q not in seen:
            seen.add(q)
            uniq.append(q)
    return uniq[:max_queries]


def search_multi(queries: list[str], top_k: int = DEFAULT_TOP_K,
                 min_score: float | None = None) -> list[dict]:
    """多 query 召唤并合并：同一 chunk 取最高分，记录是哪个句子召回的。"""
    threshold = MIN_SCORE if min_score is None else min_score
    merged: dict[str, dict] = {}
    for q in queries:
        for hit in search(q, top_k=top_k, min_score=threshold):
            old = merged.get(hit["id"])
            if old is None or hit["score"] > old["score"]:
                merged[hit["id"]] = {**hit, "matched_query": q}
    hits = sorted(merged.values(), key=lambda x: x["score"], reverse=True)
    return hits[:top_k]


def build_reference_block(hits: list[dict]) -> str:
    """把命中切片拼成 prompt 里的【参考资料】段。无命中返回空串。"""
    if not hits:
        return ""
    lines = ["【参考资料】（品牌知识库检索结果，按相关度排序）"]
    used = 0
    for i, h in enumerate(hits, 1):
        heading = h.get("heading") or h.get("source") or "未命名条目"
        body = h["content"].strip()
        remain = MAX_REFERENCE_CHARS - used
        if remain <= 120:
            break
        body = _truncate(body, remain)
        used += len(body) + len(heading)
        lines.append(f"\n[{i}] {heading}（相关度 {h['score']:.2f}）\n{body}")
    return "\n".join(lines)


def build_grounding_note(has_references: bool) -> str:
    """资料使用约束。有资料→要求可溯源；无资料→明令禁止补全品牌事实。"""
    if has_references:
        return (
            "\n【资料使用要求】\n"
            "1. 引用品牌事实（产品参数、历史、服务政策）时，必须以【参考资料】为准，"
            "并在句中标注来源编号，如（资料[1]）。\n"
            "2. 【参考资料】未覆盖的内容，不要补全具体参数、价格、政策，"
            "改为指出学员「此处需核实官方信息」。\n"
            "3. 参考资料只用于判断事实与给出示范话术，不要直接大段抄进报告。\n"
        )
    return (
        "\n【资料使用要求】\n"
        "本次未检索到相关品牌资料。评价只能基于通用销售原理与对话本身，"
        "不要编造任何具体产品参数、价格、系列名称或服务政策；"
        "涉及品牌事实的部分，标注为「需核实」。\n"
    )


def build_reference_section(hits: list[dict]) -> str:
    """拼成可直接插进 prompt 的完整段落：参考资料 + 使用要求（带尾部空行）。

    即使没有命中也会返回「使用要求」——无资料时更要明确禁止编造，
    否则教练会用自己的先验知识补全 LV 的产品参数，而这恰恰是最容易错的地方。
    """
    block = build_reference_block(hits)
    note = build_grounding_note(bool(hits))
    return f"{block}{note}\n"


def citations_payload(hits: list[dict]) -> str:
    """落库用的引用清单（JSON 字符串，仅保留可溯源字段）。"""
    payload = [
        {
            "id": h["id"],
            "heading": h["heading"],
            "source": h["source"],
            "score": h["score"],
        }
        for h in hits
    ]
    return json.dumps(payload, ensure_ascii=False)


def retrieval_for_evaluation(
    sales_lines: list[str],
    customer_lines: list[str],
    top_k: int = DEFAULT_TOP_K,
) -> dict[str, Any]:
    """教练评估前的一次检索：返回 queries / hits / prompt 片段 / 落库字段。

    检索失败不阻断评估——报告比引用重要，但要留下 warning 说明降级了。
    """
    queries = split_queries(sales_lines, customer_lines)
    query = " / ".join(queries)
    try:
        hits = search_multi(queries, top_k=top_k, min_score=EVAL_MIN_SCORE)
        error = None
    except Exception as exc:  # noqa: BLE001 - 检索失败降级为无资料
        hits, error = [], f"知识检索失败，已降级为无资料评估：{exc}"
    return {
        "query": query,
        "queries": queries,
        "hits": hits,
        "reference_section": build_reference_section(hits),
        "citations_json": citations_payload(hits),
        "warning": error,
    }
