"""教练输出契约的"一份真源"守卫。

背景（实测缺陷 F-20261205）：
    system prompt 里放着**两份**报告格式模板——
      一、workspace_coach/IDENTITY.md 的「评价输出格式」段（在 <identity> 里）
      二、backend/training_scenarios.py 的 COACH_OUTPUT_CONTRACT（在 prompt 末尾）
    两份一开始不一样。模型跟的是**前者**（IDENTITY.md），产出
    「1. **问题**：xxx  **建议**：xxx」挤在一行、且没有「### 综合得分」行的
    报告（report_id=35）——结果 total_score 落库 NULL、evidence_quotes 为空。

    根因不是模型不听话，而是**两份模板冲突**。所以这里把"两份必须一致"
    变成一条断言：以后谁改了一份忘了另一份，CI 直接红。
"""

from __future__ import annotations

import re
from pathlib import Path

from backend.training_scenarios import COACH_OUTPUT_CONTRACT

PROJECT_ROOT = Path(__file__).resolve().parent.parent

# 报告结构里必须出现的骨架标记。少一个，解析器就少一列。
REQUIRED_MARKERS = (
    "### 综合得分",
    "| 评价维度 | 得分 | 简评 |",
    "### ✅ 亮点",
    "### 🔧 待改进",
    "### 📝 总结",
    "### 🎯 下一步练习建议",
    "**问题：",
    "**建议**：",
    "**示范话术**：",
)


def _identity_text() -> str:
    path = PROJECT_ROOT / "workspace_coach" / "IDENTITY.md"
    assert path.exists(), f"教练提示词不见了：{path}"
    return path.read_text(encoding="utf-8")


def test_identity_md_and_contract_agree():
    identity = _identity_text()
    missing_identity = [m for m in REQUIRED_MARKERS if m not in identity]
    missing_contract = [m for m in REQUIRED_MARKERS if m not in COACH_OUTPUT_CONTRACT]
    assert not missing_identity, f"IDENTITY.md 缺这些骨架标记：{missing_identity}"
    assert not missing_contract, f"COACH_OUTPUT_CONTRACT 缺这些骨架标记：{missing_contract}"


def test_identity_md_is_version_controlled():
    """提示词不进版本控制就会悄悄漂移——这份文件是报告格式的唯一真源之一。"""
    tracked = (PROJECT_ROOT / ".gitignore").read_text(encoding="utf-8")
    assert "!workspace_coach/IDENTITY.md" in tracked, (
        "workspace_coach/IDENTITY.md 必须纳入版本控制，"
        "否则它和 COACH_OUTPUT_CONTRACT 会各自漂移"
    )


def test_bare_problem_label_is_not_used_as_a_template():
    """模板里不能用「裸标签」写法 `**问题**：xxx`。

    `**问题**：xxx  **建议**：xxx` 挤在一行，是 report_id=35 的写法：
    解析器会把 `**建议**` 之后的内容一起吞进 suggestion，示范话术因此串味，
    而加粗部分被识别成字段名「问题」后又被清空，detail 跟着清空——
    evidence_quotes 就此恒为空。

    正确写法是「**问题：问题标题**」（冒号在加粗内部），描述另起一行。
    """
    # 只抓「挤在同一行」的形态：
    #   `**问题**：xxx  **建议**：xxx`   ← report_id=35 的写法
    #   `**建议**：xxx  **示范话术**：xxx`
    # 各自单独成行是允许的（那才是正确形态）。
    crammed = (
        re.compile(r"\*\*问题\*\*\s*[：:][^\n]*?\*\*建议\*\*"),
        re.compile(r"\*\*建议\*\*\s*[：:][^\n]*?\*\*示范话术\*\*"),
    )
    for name, text in (
        ("IDENTITY.md", _identity_text()),
        ("COACH_OUTPUT_CONTRACT", COACH_OUTPUT_CONTRACT),
    ):
        for line in text.splitlines():
            for pattern in crammed:
                if pattern.search(line):
                    raise AssertionError(
                        f"{name} 里字段标签挤在同一行：{line.strip()}"
                    )
