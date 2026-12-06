# -*- coding: utf-8 -*-
"""引用原句必须真的在对话里出现过。

实测 report_id=43 的 evidence_quotes 里有「经典、耐看、装电脑、通勤背也舒服」
——这是**教练在问题描述里的转述**，学员和顾客谁都没这么说过。
直接标成"教练引用的你的原话"展示，学员会以为自己说过这句话，溯源失真。
"""
from __future__ import annotations

from backend.report_parser import filter_quotes_to_transcript


def test_keeps_quotes_actually_spoken():
    quotes = ["那就定这只 Speedy 25 了，麻烦帮我包起来", "我平时要上班，背包通勤用"]
    utterances = [
        "好的，我明白了工艺确实不一样。那就定这只 Speedy 25 了，麻烦帮我包起来。",
        "我平时就是背去上班的",
    ]
    out = filter_quotes_to_transcript(quotes, utterances)
    assert "那就定这只 Speedy 25 了，麻烦帮我包起来" in out


def test_drops_coach_paraphrase():
    """教练的概括不是原话。"""
    quotes = ["经典、耐看、装电脑、通勤背也舒服"]
    utterances = ["我平时就是背去上班的", "那就定这只 Speedy 25 了"]
    assert filter_quotes_to_transcript(quotes, utterances) == []


def test_punctuation_differences_do_not_hide_a_real_quote():
    """引号里的省略号/标点差异不该把真实原话判成转述。"""
    quotes = ["我平时要上班，背包通勤用"]
    utterances = ["我平时要上班，背包通勤用……"]
    assert filter_quotes_to_transcript(quotes, utterances) == quotes


def test_empty_transcript_returns_empty():
    """没有原文可比对时，返回空而不是退回原列表（宁可不显示，不显示错的）。"""
    assert filter_quotes_to_transcript(["随便一句"], []) == []


def test_preserves_order_and_dedupes():
    quotes = ["甲乙丙", "甲乙丙", "丁戊己"]
    utterances = ["甲乙丙", "丁戊己"]
    assert filter_quotes_to_transcript(quotes, utterances) == ["甲乙丙", "丁戊己"]


def test_blank_entries_dropped():
    assert filter_quotes_to_transcript(["", "  "], ["有内容"]) == []
