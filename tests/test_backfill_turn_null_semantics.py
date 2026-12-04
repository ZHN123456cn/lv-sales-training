"""空串 → NULL 回填脚本的回归测试。

缺陷背景（2026-12-04）：
    脚本最初写成
        UPDATE turns SET state_before=NULL, state_after=NULL, ... 
        WHERE state_before='' OR state_after='' OR ...
    WHERE 是"任一列为空串"，SET 却把命中行的**所有**列一起置 NULL。
    结果真实模型输出被整行抹掉：
        state_after='observing'、emotion='有点拘谨' → 两个标签全变 NULL。
    实测一次执行抹掉 110 行，最后靠 MySQL binlog 的 before-image 才捞回来。

    正确写法必须逐列 CASE：每列只在"自己是空串"时才被改写。
"""

from __future__ import annotations

import sqlite3

from backend.scripts.backfill_turn_null_semantics import (
    COLUMNS,
    build_update_sql,
)


def _make_table(conn: sqlite3.Connection) -> None:
    cols = ", ".join(f"{c} TEXT" for c in COLUMNS)
    conn.execute(f"CREATE TABLE turns ({cols})")


def test_update_sql_does_not_barely_null_columns():
    """语句里不能再出现 "col=NULL" 这种无条件置空。"""
    sql = build_update_sql()
    for c in COLUMNS:
        assert f"{c}=NULL" not in sql, f"{c} 被无条件置空"
        assert f"CASE WHEN {c}='' THEN NULL ELSE {c} END" in sql


def test_real_values_survive_the_backfill():
    """一行里只要有一列为空串，其余列的真实值必须原样保留。"""
    conn = sqlite3.connect(":memory:")
    try:
        _make_table(conn)
        conn.execute(
            "INSERT INTO turns (state_before, state_after, emotion, "
            "revealed_info, objection, sales_signal) "
            "VALUES ('observing','observing','有点拘谨','','','')"
        )
        conn.execute(build_update_sql())
        row = conn.execute(
            "SELECT state_before, state_after, emotion, revealed_info, "
            "objection, sales_signal FROM turns"
        ).fetchone()
    finally:
        conn.close()

    # 真实模型输出保住了
    assert row[0] == "observing"
    assert row[1] == "observing"
    assert row[2] == "有点拘谨"
    # 空串统一变 NULL
    assert row[3] is None
    assert row[4] is None
    assert row[5] is None


def test_untouched_rows_are_not_modified():
    """全部标签列都有值的行不该被 WHERE 命中。"""
    conn = sqlite3.connect(":memory:")
    try:
        _make_table(conn)
        conn.execute(
            "INSERT INTO turns (state_before, state_after, emotion, "
            "revealed_info, objection, sales_signal) "
            "VALUES ('interested','trust','轻松','有预算','','')"
        )
        conn.execute(build_update_sql())
        row = conn.execute(
            "SELECT state_before, state_after, emotion, revealed_info FROM turns"
        ).fetchone()
    finally:
        conn.close()

    assert row == ("interested", "trust", "轻松", "有预算")
