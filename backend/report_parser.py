"""从教练报告的 markdown 里解析结构化字段。

为什么需要这层：coach_reports 有 dimension_scores / strengths / weaknesses /
evidence_quotes / rewrite_suggestions / growth_summary 六列，但写入端长期只填
markdown_report + total_score。结果是「同一学员跨场次的维度变化」只能靠解析
markdown 文本——而报告的措辞每次都可能不一样，等于把统计的稳定性押在模型的
语气上。存成结构化字段后，成长曲线才是一条 SQL 的事。

实测库里存在三代写法，都要兼容：
  一：1. **需求挖掘启动太晚**：正文            （旧，行内冒号式）
  二：**1. 【严重】标题** + - **问题**：…      （子项标签式）
  三：| 接待礼仪 | 2/10 | 简评 |                （新，表格评分）

解析失败不抛异常：报告本身比结构化字段重要。解析不到就留 NULL，
由 backfill_report_structured.py 统计缺失，而不是让评估请求 500。
"""
from __future__ import annotations

import re
from typing import Any

# 表格行：| 接待礼仪 | 2/10 | 简评 |
_DIM_ROW = re.compile(
    r"^\|\s*([^|\n]{2,20}?)\s*\|\s*(\d+(?:\.\d+)?)\s*(?:/\s*(\d+(?:\.\d+)?))?\s*\|",
    re.M,
)
# 标题行：### 1. 需求挖掘 — 6.0/10 🏆
_DIM_HEAD = re.compile(
    r"^#{2,4}\s*(?:\d+[.、]\s*)?([^|\n—–\-]{2,20}?)\s*[—–\-]\s*(\d+(?:\.\d+)?)\s*(?:/\s*(\d+))?",
    re.M,
)
_BOLD = re.compile(r"\*\*(.+?)\*\*")
# 引用原句：支持中文引号、ASCII 双引号、直角引号
_QUOTE = re.compile(r"[“\"「]([^”\"」]{6,120})[”\"」]")
# 条目起点：1. / **1. / - **1.
_ITEM_START = re.compile(r"\n(?=\s*(?:[-*]\s*)?(?:\*\*)?\d+[.、])")
# 关键：编号后面那个 `**` 必须原样保留，否则 `1. **标题**：正文` 会被吃成
# `标题**：正文`，后续加粗匹配就取不到标题了。
_NUMBERING = re.compile(r"^\s*(?:[-*]\s*)?(\*\*)?\d+[.、]\s*")
_SEVERITY = re.compile(r"^【([^】]{1,8})】\s*")
# `1. **问题**：xxx` 这种条目的加粗部分只是字段名，不是标题
_BARE_LABELS = {"问题", "建议", "亮点", "现象", "原因", "表现", "分析", "不足"}

# 表格里这些不是维度，是表头或汇总行
_NOT_DIM = ("评价维度", "维度", "得分", "简评", "评分", "合计", "总分", "综合", "平均")


def _clean(text: str) -> str:
    """去 markdown 强调符与多余空白，保留可读整句。"""
    text = _BOLD.sub(r"\1", text or "")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{2,}", "\n", text)
    return text.strip(" \n>·-*")


def split_sections(md: str) -> dict[str, str]:
    """按 markdown 二~四级标题切段，返回 {标题: 正文}。"""
    sections: dict[str, str] = {}
    current: str | None = None
    buf: list[str] = []
    for line in (md or "").splitlines():
        m = re.match(r"^#{2,4}\s+(.+?)\s*$", line)
        if m:
            if current is not None:
                sections[current] = "\n".join(buf).strip()
            current = m.group(1).strip()
            buf = []
        elif current is not None:
            buf.append(line)
    if current is not None:
        sections[current] = "\n".join(buf).strip()
    return sections


def _find_section(sections: dict[str, str], *keywords: str) -> str:
    for heading, body in sections.items():
        if any(k in heading for k in keywords):
            return body
    return ""


def _find_summary(sections: dict[str, str]) -> str:
    """总结段。必须排除「亮点总结」——它先出现，会让总结错拿成亮点内容。"""
    for heading, body in sections.items():
        if "总结" in heading and "亮点" not in heading:
            return body
    for heading, body in sections.items():
        if "成长轨迹" in heading:
            return body
    return ""


def parse_dimension_scores(md: str) -> dict[str, float]:
    """解析各维度得分。表格优先，标题式兜底，同名取先出现的。"""
    scores: dict[str, float] = {}
    for name, score, _full in _DIM_ROW.findall(md or ""):
        name = _clean(name)
        if not name or any(k in name for k in _NOT_DIM):
            continue
        scores.setdefault(name, float(score))
    for name, score, _full in _DIM_HEAD.findall(md or ""):
        name = _clean(name)
        if not name or any(k in name for k in _NOT_DIM):
            continue
        scores.setdefault(name, float(score))
    return scores


def _split_items(body: str) -> list[str]:
    """把编号条目切开，兼容 `1.` 与 `**1.` 两种起手式。"""
    body = (body or "").strip()
    if not body:
        return []
    parts = _ITEM_START.split("\n" + body)
    return [p.strip() for p in parts if p.strip() and _NUMBERING.match(p.strip())]


def _strip_numbering(text: str) -> str:
    """去掉条目编号但保留加粗星号（`**1. 标题**` → `**标题**`）。"""
    m = _NUMBERING.match(text)
    if not m:
        return text
    return (m.group(1) or "") + text[m.end():]


def _field(text: str, label: str) -> str:
    """取字段值，兼容 `**问题**：值` 与 `**问题：值**` 两种写法。"""
    m = re.search(
        rf"\*\*{label}\*\*\s*[：:]\s*(.+?)(?=\s*[-*]?\s*\*\*(?:问题|建议|示范话术)\*\*|$)",
        text,
        re.S,
    )
    if m:
        return _clean(m.group(1))
    # 冒号写在加粗内部的写法：**问题：迎宾角色错位**
    m = re.search(rf"\*\*\s*{label}\s*[：:]\s*(.+?)\s*\*\*", text, re.S)
    return _clean(m.group(1)) if m else ""


def _demo_field(text: str) -> str:
    """示范话术：优先取引用块（多句示范合并成一段）。"""
    m = re.search(r"\*\*示范话术\*\*\s*[：:]?\s*(.+)$", text, re.S)
    if not m:
        return ""
    block = m.group(1)
    quoted = [ln.lstrip("> ").strip() for ln in block.splitlines() if ln.strip().startswith(">")]
    return _clean(" ".join(quoted)) if quoted else _clean(block)


def _body_text(text_after: str) -> str:
    """加粗标题之后、建议/示范话术之前的正文。

    还要切掉可能出现的第二个字段标签（`**问题**：`）：有些写法在加粗标题
    之后又写一遍字段名，不切掉的话「问题：」两个字会混进正文里。
    """
    tail = re.split(r"\*\*问题\*\*", text_after)[-1]
    tail = re.split(r"\*\*建议\*\*", tail)[0]
    tail = re.split(r"\*\*示范话术\*\*", tail)[0]
    return _clean(re.sub(r"^[\s：:*>-]+", "", tail))


def _parse_item(raw: str) -> dict[str, str]:
    """单个条目 → {problem, detail, suggestion, demo, severity}。

    实测同一条问题有两种写法，解析必须都认：
      一、`1. **问题**：现象描述`      裸标签，描述跟在冒号后面
      二、`1. **问题：问题标题**`      字段名写进加粗里，描述另起一行
    两者的正文来源不同：前者取 `**问题**` 标签后的值，后者取加粗标题之后
    建议/示范话术之前的正文行。取不到就把加粗标题本身留作正文——
    **宁可 problem 与 detail 重复，也不要丢内容**：内容丢了，
    引用原句（evidence_quotes）就取不到，报告只剩一个空壳。
    """
    text = _strip_numbering(raw.strip()).strip()

    sev = ""
    m = _SEVERITY.match(text)
    if m:
        sev = m.group(1)
        text = text[m.end():]

    title = ""
    text_after = text
    mb = _BOLD.search(text)
    if mb:
        title = _clean(mb.group(1))
        text_after = text[mb.end():]
    title = _strip_numbering(title).strip()
    mv = _SEVERITY.match(title)
    if mv:
        sev = sev or mv.group(1)
        title = title[mv.end():].strip()
    # `**问题：标题**` 这种把字段名写进标题的，标题就是字段值
    title = re.sub(r"^(?:问题|建议|亮点)\s*[：:]\s*", "", title).strip()
    if title in _BARE_LABELS:
        title = ""

    # 正文有两个来源：字段值（`**问题**：xxx` / `**问题：xxx**`）与加粗标题
    # 之后的正文行。两者不一致时取正文行（更完整）；正文行缺失时保留字段值，
    # 即便它等于标题也不丢——那样引用原句就抓不到了。
    field_detail = _field(raw, "问题")
    body = _body_text(text_after)
    if body and body != field_detail:
        detail = body
    else:
        detail = field_detail or body

    return {
        "problem": title,
        "detail": _clean(detail)[:800],
        "suggestion": _field(raw, "建议")[:600],
        "demo": _demo_field(raw),
        "severity": sev,
    }


def parse_strengths(body: str) -> list[dict[str, str]]:
    out = []
    for item in _split_items(body):
        p = _parse_item(item)
        if p["problem"] or p["detail"]:
            out.append({
                "title": p["problem"] or p["detail"][:30],
                "detail": p["detail"][:600],
            })
    return out


def parse_weaknesses(body: str) -> list[dict]:
    items = []
    for raw in _split_items(body):
        p = _parse_item(raw)
        if not (p["problem"] or p["detail"]):
            continue
        items.append({
            "problem": p["problem"] or p["detail"][:40],
            "detail": p["detail"],
            "suggestion": p["suggestion"],
            **({"severity": p["severity"]} if p["severity"] else {}),
        })
    return items


def _quotes_from(texts: list[str]) -> list[str]:
    out: list[str] = []
    for t in texts:
        for q in _QUOTE.findall(t or ""):
            q = q.strip(" \n")
            if q and q not in out:
                out.append(q)
    return out


def _demos_from_items(body: str) -> list[str]:
    out = []
    for raw in _split_items(body):
        d = _demo_field(raw)
        if d and d not in out:
            out.append(d)
    return out


def _demos_from_tables(md: str) -> list[str]:
    """旧格式把改写放在 `| **改写** | 文本 |` 表格里，没有独立的示范话术段。"""
    out = []
    for row in re.findall(r"^\|\s*\*\*改写\*\*\s*\|(.+?)\|\s*$", md or "", re.M):
        text = _clean(row)
        if text and text not in out:
            out.append(text)
    return out


def parse_report(md: str) -> dict[str, Any]:
    """一次性解析出六个结构化字段。任何一段缺失都返回空值，不编造。"""
    md = md or ""
    sections = split_sections(md)
    strengths_body = _find_section(sections, "亮点")
    weakness_body = _find_section(sections, "待改进", "改进")

    strengths = parse_strengths(strengths_body)
    weaknesses = parse_weaknesses(weakness_body)

    demos = _demos_from_items(weakness_body)
    if not demos:
        # 旧格式：话术改写建议是独立段落 + 表格
        demos = _demos_from_tables(md)

    # 引用原句只从「问题描述」与「亮点」里取：这两处是引用学员真实发言的地方，
    # 示范话术里的引号是「教练给的正确说法」，混进来会让溯源失去意义。
    quotes = _quotes_from(
        [w["detail"] for w in weaknesses] + [s["detail"] for s in strengths]
    )

    summary = _clean(_find_summary(sections))

    return {
        "dimension_scores": parse_dimension_scores(md),
        "strengths": strengths,
        "weaknesses": weaknesses,
        "evidence_quotes": quotes,
        "rewrite_suggestions": demos,
        "growth_summary": summary,
    }


# 归一化：只用于比对，不改变展示内容。
_PUNCT = re.compile(
    r"[\s\u3002\uff0c\uff01\uff1f\u3001\uff1b\uff1a"
    r"\u201c\u201d\u2018\u2019\uff08\uff09"
    r"\u300a\u300b\u3010\u3011\[\]\.,!\;:\"'~\u2026\u2014-]+"
)


def _norm_for_match(text: str) -> str:
    return _PUNCT.sub("", text or "")


def filter_quotes_to_transcript(
    quotes: list[str], utterances: list[str]
) -> list[str]:
    """把引用原句收敛到"对话里真出现过的句子"。

    为什么需要这一层：
        引用原句是从报告正文的引号里抓的，而报告正文的引号不只装学员/
        顾客说过的话——教练在「问题描述」里也会**转述**顾客说过的话，
        比如「经典、耐看、装电脑、通勤背也舒服」是教练的概括，
        不是任何一方说过的原句。混进「教练引用的原话」会让学员
        以为自己说过这句话，溯源就失真了。

    判定口径（只有一条，但可验证）：
        去掉标点与空白后，这句话必须是某一轮对话原文的子串。
        教练的转述会引入新词（"经典""耐看"），必然对不上，原样剔除。

    全都过滤光时返回空列表而不是退回原列表：
        返回原列表等于把"可能是转述"的东西又标成"原话"，
        宁可这一块不显示，也不能给学员看错的证据。
    """
    transcript = _norm_for_match(" ".join(u for u in utterances if u))
    if not transcript:
        return []
    out: list[str] = []
    for q in quotes:
        nq = _norm_for_match(q)
        if nq and nq in transcript and q not in out:
            out.append(q)
    return out
