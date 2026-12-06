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
from typing import Any, Sequence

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

# ---------------------------------------------------------------------------
# 分类白名单
# ---------------------------------------------------------------------------
# rag_chunks 里除了 53 条品牌知识（category=luxury_sales），还有 3 条
# category=general 的**教练方法论**文档：
#     sales_rubric.md                 六个评分维度（与本项目的五维契约不一致）
#     evidence_based_feedback.md      证据引用要求（已写进 COACH_OUTPUT_CONTRACT）
#     rewrite_suggestion_examples.md  话术改写范例
#
# 这三条被检索进 prompt 会出两个问题：
#   1. 教练把它们当"品牌知识库资料"引用成（资料[N]）——学员看到报告引用了
#      一份话术范例当事实依据，可信度直接塌。
#   2. sales_rubric.md 写的是**六个**维度（需求挖掘/客户共情/推荐匹配/
#      异议处理/成交推进/专业表达），和契约要求的五维（接待礼仪/需求挖掘/
#      产品知识/销售技巧/沟通表达）不是同一套。检索到它，教练就可能按六维
#      打分，解析器取不到五维，total_score 只能走 derived 兜底。
#
# 而这三条的内容**已经全部在提示词里**（COACH_EVALUATION_DIMENSIONS +
# COACH_OUTPUT_CONTRACT 第 4 条硬性要求），白名单掉它们不损失任何信息，
# 只去掉干扰。评测集 20 道可答题的期望出处全部在 luxury_sales 下，
# 白名单不会误伤召回。
BRAND_CATEGORIES: tuple[str, ...] = ("luxury_sales",)

# ---------------------------------------------------------------------------
# 混合召回：三条通道，职责严格分开
# ---------------------------------------------------------------------------
#   向量通道 (db.vector_search)  —— 负责「准入」：余弦 >= 阈值才进池。
#   专名通道 (db.strong_search)  —— 负责「准入」：查询点名了某个专名，
#                                   且该专名出现在切片标题里 -> 放行，
#                                   即使余弦很低（实测 0.03-0.08）。
#   词法通道 (db.lexical_search) —— 只负责「排序」：BM25 只能给已在池中的
#                                   切片改名次，不能把池外的切片带进池。
#
# 为什么词法通道不能承担准入（实测数据）：
#     中文 bigram 切分让「钱」「店里」「营」这类碎片 df=1、IDF 虚高，
#     词法 top1 分：覆盖外问题 7.3-13.1，可答题问题 7.7-38.8，
#     **两个集合完全重叠**——区分不出「该答」和「不该答」。
#     早期版本让 BM25 通道无阈值进池，评测里覆盖外漏放从 0/4 变成 4/4，
#     等于把向量通道守住的防线拆了。
#
# 为什么专名通道可以承担准入（实测数据）：
#     专名有三条硬约束：纯拉丁字母数字、df <= 15、必须出现在切片标题里。
#     评测集 20 条可答题里，正确切片余弦低于 0.20 阈值的有 5 条：
#       #11 Capucines 0.030 / #12 Neverfull 0.082 / #13 Speedy 0.040
#       #16 0.132 / #19 0.164 —— 前 3 条是「专名 + 属性」问法，专名通道能救回。
#     而 4 条覆盖外题（明星同款 / 数字人民币 / 集团营收…）没有任何 df<=15 的
#     拉丁 token（唯一疑似 'lv' 的 df=26 被排除），所以专名通道对它们完全不触发。
#
# RRF（Reciprocal Rank Fusion）融合参数。
#
# 为什么用 RRF 而不是分数加权：
#     三条通道的分数量纲完全不同——余弦相似度在 0-1，BM25 无上界（实测 10+），
#     专名强度又是 IDF 量级。直接加权必须先归一化，而归一化的尺度依赖当前查询
#     的分数分布，同一个权重对不同 query 含义不同。
#     RRF 只看**排名**：score = Σ w_i/(k + rank_i)，天然免疫量纲差异。
#     k=60 是原论文的经验值。
RRF_K = 60

# 各通道在 RRF 里的权重。专名权重最高：它是「用户明确点名」的信号，
# 比「字面像」和「词多」都强。
RRF_W_VECTOR = 1.0
RRF_W_STRONG = 1.5
RRF_W_LEXICAL = 1.0

# 向量通道取多少条候选。取 56 是为了拿到完整排名：正确切片的向量名次
# 最差到第 47，而准入判断要基于「全量排名里的真实名次」。
VECTOR_CANDIDATES = 56

# 专名通道取多少条候选（专名命中本身很精确，取 8 足够）。
STRONG_CANDIDATES = 8

# 词法通道取多少条（只用于给池内切片改名次）。
LEXICAL_CANDIDATES = 32

# 融合后取多少条返回。
FUSE_CANDIDATES = 8


def _rrf_fuse(
    vector_hits: list[dict],
    strong_hits: list[dict],
    lexical_hits: list[dict],
    top_k: int,
) -> list[dict]:
    """把三路召回按 RRF 融合，返回带 "score" 的命中列表。

    排序用 RRF 分（rrf_score，只看排名，免疫量纲差异）；
    对外暴露的 score 仍是**相似度**口径（余弦），且**跨通道可比**，因为：
      - build_reference_block 会把它显示成"相关度 0.03"给教练看，
        RRF 分那个量级没法解读；
      - search_multi 用它比较同一 query 下不同切片的强弱。

    绝对不能用 BM25 分当 score：实测 BM25 最高 38.81、余弦最高 0.40，
    混在一起会让"相关度 38.81"这种没法解读的数字显示给教练。
    BM25 强度单独放在 lexical_score 里，只用于排序。

    注意专名通道放行的切片余弦可能只有 0.03，这个数字看起来"很低"，
    但它是**精确命中**（用户点名了 Capucines，系统找到了 Capucines 的
    正式章节），不是"勉强相关"。真正要表达强弱的是 rrf_score。
    """
    pool: dict[str, dict] = {}
    # 余弦映射：score 统一取余弦，与通道无关，因此跨切片可比。
    # 词法通道的命中已被限制在准入集合内，所以余弦一定查得到。
    cos_by_id: dict[str, float] = {}
    for h in list(vector_hits) + list(strong_hits):
        cos_by_id[h["id"]] = max(cos_by_id.get(h["id"], 0.0), h.get("score", 0.0))
    channels = (
        (vector_hits, RRF_W_VECTOR, "vector"),
        (strong_hits, RRF_W_STRONG, "strong"),
        (lexical_hits, RRF_W_LEXICAL, "lexical"),
    )
    for hits, weight, tag in channels:
        for rank, hit in enumerate(hits, start=1):
            key = hit["id"]
            cur = pool.get(key)
            if cur is None:
                cur = {
                    "id": key,
                    "heading": hit.get("heading") or "",
                    "source": hit.get("source") or "",
                    "category": hit.get("category") or "",
                    "content": hit.get("content") or "",
                    "score": 0.0,
                    "rrf_score": 0.0,
                    "vector_rank": 0,
                    "strong_rank": 0,
                    "lexical_rank": 0,
                    "strong_terms": [],
                }
                pool[key] = cur
            cur["rrf_score"] += weight / (RRF_K + rank)
            # score 统一为余弦（跨切片可比），BM25 强度不参与。
            cur["score"] = cos_by_id.get(key, cur["score"])
            if tag == "vector" and not cur["vector_rank"]:
                cur["vector_rank"] = rank
            elif tag == "strong" and not cur["strong_rank"]:
                cur["strong_rank"] = rank
                cur["strong_terms"] = hit.get("lexical_terms") or []
            elif tag == "lexical" and not cur["lexical_rank"]:
                cur["lexical_rank"] = rank
    fused = sorted(pool.values(), key=lambda x: -x["rrf_score"])
    return fused[:top_k]


def search(
    query: str,
    top_k: int = DEFAULT_TOP_K,
    min_score: float | None = None,
    categories: Sequence[str] | None = None,
) -> list[dict]:
    """检索并过滤，返回按相关度排序的命中列表。

    准入（哪些切片允许进 prompt）由**两条**通道把守：
      1. 向量通道：余弦 >= threshold
      2. 专名通道：查询点名的专名出现在切片标题里（详见文件头说明）

    词法通道（BM25）只负责给**已经在池里**的切片排名次，
    它没有准入权——否则覆盖外问题的漏放会从 0/4 涨到 4/4。

    categories：分类白名单。None = 不过滤（保持历史行为，离线评测仍能拿
    全量排名）；生产调用方一律传 BRAND_CATEGORIES。
    """
    if not query or not query.strip():
        return []
    threshold = MIN_SCORE if min_score is None else min_score
    q = query.strip()

    # 1) 向量通道：过阈值才准入
    vector_hits = _to_hits(
        db.vector_search(q, n_results=VECTOR_CANDIDATES), threshold
    )
    # 2) 专名通道：命中「标题含专名」的切片直接准入，绕过余弦阈值
    strong_hits = _to_hits(
        db.strong_search(q, n_results=STRONG_CANDIDATES), -1.0, channel="strong"
    )
    # 3) 词法通道：不过阈值，也不准入，只用于给池内切片改名次
    lexical_hits = _to_hits(
        db.lexical_search(q, n_results=LEXICAL_CANDIDATES), -1.0
    )

    # 分类白名单：三条通道一起过。只过向量通道等于白名单形同虚设——
    # 专名通道有独立准入权，它放行的切片照样能进 prompt。
    if categories:
        vector_hits = _filter_categories(vector_hits, categories)
        strong_hits = _filter_categories(strong_hits, categories)
        lexical_hits = _filter_categories(lexical_hits, categories)

    # 准入集合 = 向量过阈值的 ∪ 专名命中的
    admitted_ids = {h["id"] for h in vector_hits} | {h["id"] for h in strong_hits}
    if not admitted_ids:
        return []
    # 词法通道只保留池内切片（不给准入权）
    lexical_hits = [h for h in lexical_hits if h["id"] in admitted_ids]

    if not vector_hits and not strong_hits:
        return []

    return _rrf_fuse(vector_hits, strong_hits, lexical_hits, top_k)


def _filter_categories(hits: list[dict], categories: Sequence[str]) -> list[dict]:
    """按 category 字段过滤命中。命中里没有 category 的条目一律丢弃。"""
    allowed = {c.strip().lower() for c in categories if c and c.strip()}
    if not allowed:
        return hits
    return [h for h in hits if (h.get("category") or "").strip().lower() in allowed]


def _to_hits(raw: list[dict], threshold: float, channel: str = "vector") -> list[dict]:
    """把 db 层返回的原始命中转成带 score 的结构，并按阈值过滤。

    向量通道的 score 是余弦相似度（1 - distance）。
    专名通道同样带 distance，score 也是余弦（见 vector_index.search_strong）。

    词法通道没有 distance，它的 score 是**绝对 BM25 分**
    （vector_index 不再归一化）——它不是相似度，只是"词法命中强度"。
    融合时取最大值只用于**排序**，阈值只作用于向量通道。

    专名通道的余弦天然很低（用户点名一个专名，其余词会稀释向量），
    所以它按**专名命中强度**排序，不能按余弦排序——
    否则最强的那条专名命中会被自己的低余弦挤到后面。
    """
    filtered: list[dict] = []
    for h in raw:
        md = h.get("metadata") or {}
        if "lexical_score" in h:
            if "distance" in h:
                # 专名通道：既有余弦相似度，也有 BM25 强度。
                # 对外统一用余弦（score），BM25 强度留在 lexical_score 里。
                score = 1.0 - float(h.get("distance") or 0.0)
            else:
                score = float(h["lexical_score"])
        else:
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
            "lexical_score": h.get("lexical_score"),
            "lexical_terms": h.get("lexical_terms") or [],
        })
    if channel == "strong":
        filtered.sort(key=lambda x: (x.get("lexical_score") or 0.0), reverse=True)
    else:
        filtered.sort(key=lambda x: x["score"], reverse=True)
    return filtered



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
                 min_score: float | None = None,
                 categories: Sequence[str] | None = None) -> list[dict]:
    """多 query 召唤并合并：同一 chunk 取最高分，记录是哪个句子召回的。"""
    threshold = MIN_SCORE if min_score is None else min_score
    merged: dict[str, dict] = {}
    for q in queries:
        for hit in search(q, top_k=top_k, min_score=threshold, categories=categories):
            old = merged.get(hit["id"])
            # 比较用 RRF 分：score 是相似度，两条 query 的相似度尺度
            # 不同，直接比大小没有意义。
            if old is None or hit.get("rrf_score", 0.0) > old.get("rrf_score", 0.0):
                merged[hit["id"]] = {**hit, "matched_query": q}
    hits = sorted(
        merged.values(),
        key=lambda x: x.get("rrf_score", 0.0),
        reverse=True,
    )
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
    categories: Sequence[str] | None = BRAND_CATEGORIES,
) -> dict[str, Any]:
    """教练评估前的一次检索：返回 queries / hits / prompt 片段 / 落库字段。

    检索失败不阻断评估——报告比引用重要，但要留下 warning 说明降级了。

    默认只取品牌知识（BRAND_CATEGORIES）：教练方法论文档已经在提示词契约里，
    检索进来只会被当成品牌事实引用，并挤掉一个 top_k 名额。
    """
    queries = split_queries(sales_lines, customer_lines)
    query = " / ".join(queries)
    try:
        hits = search_multi(
            queries, top_k=top_k, min_score=EVAL_MIN_SCORE, categories=categories
        )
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
