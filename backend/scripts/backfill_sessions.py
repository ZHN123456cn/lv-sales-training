"""把磁盘上遗留的 .sessions/*.json 对话回填进 MySQL。

背景：MySQL 改造前（以及改造窗口期），后端只把对话写进 .sessions/*.json，
turns 表里没有记录。这些对话后续在界面上"找不到"。

本脚本扫描 .sessions，挑出**有真实对话但数据库里没有**的顾客会话，还原成
sessions + turns 两表记录。可重复执行（以 agent_session_id 判重）。

用法：
    python backend/scripts/backfill_sessions.py          # 只预览，不写入
    python backend/scripts/backfill_sessions.py --apply  # 真正写入
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime, timedelta
from difflib import SequenceMatcher
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT_ROOT))

from backend import database as db
from backend.routers.chat import parse_customer_tags, strip_customer_tags

SESSION_DIR = PROJECT_ROOT / ".sessions"
# 历史数据统一挂在这个学员名下（当时没有记录学员身份）
HISTORICAL_TRAINEE = "历史导入"

# 早期版本的客户 Agent 会把思考过程写进正文（有的带闭合、有的被截断）
_THINK_BLOCK_RE = re.compile(r"[\s\S]*?</think>", re.I)
_THINK_OPEN_RE = re.compile(r"</?think>", re.I)


def clean_history_text(text: str) -> str:
    """剥掉历史消息里的 think 块，只留真实台词。"""
    if not text:
        return ""
    out = _THINK_BLOCK_RE.sub("", text)
    # 只剩未闭合的 think 标签 → 整段都是没写完的思考，丢弃
    if _THINK_OPEN_RE.search(out):
        return ""
    return out.strip()


def parse_started_at(session_id: str, created_at: str) -> datetime:
    """优先用 session id 里的本地时间（YYYYMMDD-HHMMSS），退而用 created_at。"""
    try:
        stamp = session_id.split("-")[0] + session_id.split("-")[1]
        return datetime.strptime(stamp, "%Y%m%d%H%M%S")
    except Exception:
        pass
    try:
        dt = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
        return dt.astimezone().replace(tzinfo=None)
    except Exception:
        return datetime.now()


def _norm(text: str) -> str:
    """去掉所有空白后比较，避免历史数据里空白差异导致去重失效。"""
    return re.sub(r"\s+", "", text or "")


def _similar(a: str, b: str, threshold: float = 0.90) -> bool:
    """判断两段文本是否实质重复。

    历史数据里存在「同一段客户台词先写进 assistant、又被截断写进 user」的脏数据，
    长度差异导致精确比较失效，只能用相似度。阈值只用于去重，不影响正常短句。
    """
    na, nb = _norm(a), _norm(b)
    if not na or not nb:
        return False
    if na == nb:
        return True
    short, long = (na, nb) if len(na) < len(nb) else (nb, na)
    if len(short) / len(long) < 0.7:
        return False
    return SequenceMatcher(None, short, long).ratio() >= threshold


def pair_turns(messages: list[dict]) -> list[tuple[str, str]]:
    """把消息序列配对成 (销售话术, 客户回复) 轮次。

    序列形态：assistant(客户开场) -> user(销售) -> assistant(客户) -> ...

    历史数据里有两个坑，在这里一并处理：
    1. 有些 assistant 消息只有  thinking 思考、没有台词（早期未剥离），
       这种不结束当前轮，继续等下一句真实回复。
    2. 有 tool 角色消息，以及个别轮次被重复写了两遍，直接跳过。
    """
    turns: list[tuple[str, str]] = []
    pending_sales: str | None = None
    last_pair: tuple[str, str] | None = None

    for m in messages:
        role = m.get("role")
        if role not in ("user", "assistant"):
            continue  # tool / system 消息不参与配对
        content = clean_history_text(m.get("content") or "")
        if not content:
            continue
        if role == "user":
            # 上一轮客户回复被重复写成了销售发言 → 这是脏数据，跳过
            if last_pair and _similar(content, last_pair[1]):
                pending_sales = None
                continue
            pending_sales = content
            continue
        if pending_sales is None:
            continue  # 客户开场白，没有对应的销售发言
        if _similar(content, pending_sales):
            continue  # 角色写串了（客户内容被贴到销售位），跳过这一条
        if last_pair and _similar(pending_sales, last_pair[0]) and _similar(content, last_pair[1]):
            pending_sales = None
            continue  # 整轮重复
        turns.append((pending_sales, content))
        last_pair = (pending_sales, content)
        pending_sales = None
    return turns


def collect_candidates() -> tuple[list[dict], dict[str, int]]:
    """扫描磁盘，返回需要回填的会话列表与统计。"""
    stats = {"total": 0, "customer": 0, "no_dialog": 0, "already": 0, "candidate": 0}
    with db.get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT agent_session_id FROM sessions WHERE agent_session_id IS NOT NULL")
            known = {str(r[0]) for r in cur.fetchall()}

    candidates: list[dict] = []
    for path in sorted(SESSION_DIR.glob("*.json")):
        stats["total"] += 1
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if data.get("work_dir") != "agent:customer":
            continue
        stats["customer"] += 1
        sid = str(data.get("id") or path.stem)
        turns = pair_turns(data.get("messages") or [])
        if not turns:
            stats["no_dialog"] += 1
            continue
        if sid in known:
            stats["already"] += 1
            continue
        stats["candidate"] += 1
        candidates.append({
            "id": sid,
            "scenario_id": data.get("scenario_id") or "unknown",
            "started_at": parse_started_at(sid, data.get("created_at", "")),
            "updated_at": data.get("updated_at", ""),
            "turns": turns,
            "path": path.name,
        })
    return candidates, stats


def backfill(candidates: list[dict], apply: bool) -> None:
    if not candidates:
        print("没有需要回填的会话")
        return

    trainee_id = None
    if apply:
        trainee = db.upsert_trainee(HISTORICAL_TRAINEE, class_name="迁移数据")
        trainee_id = trainee["trainee_id"]
        print(f"历史导入学员: trainee_id={trainee_id}")

    for item in candidates:
        turns = item["turns"]
        sid = item["id"]
        print(f"\n--- {sid} | 场景 {item['scenario_id']} | {len(turns)} 轮 | "
              f"{item['started_at']:%Y-%m-%d %H:%M} ---")
        for i, (sales, cust) in enumerate(turns, 1):
            tags = parse_customer_tags(cust)
            visible = strip_customer_tags(cust)
            mark = f"[{tags.get('state', '')}]" if tags.get("state") else ""
            print(f"  轮{i}: 销售 {sales[:30]}... | 客户 {visible[:30]}... {mark}")

        if not apply:
            continue

        ended_at = item["started_at"] + timedelta(minutes=10)
        with db.get_conn() as conn:
            with conn.cursor() as cur:
                # 同一场景的第几次尝试
                cur.execute(
                    "SELECT COUNT(*) FROM sessions WHERE trainee_id=%s AND scenario_id=%s",
                    (trainee_id, item["scenario_id"]),
                )
                attempt_no = int(cur.fetchone()[0]) + 1
                cur.execute(
                    """INSERT INTO sessions
                       (trainee_id, scenario_id, customer_profile_id, attempt_no,
                        started_at, ended_at, status, agent_session_id)
                       VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
                    (trainee_id, item["scenario_id"], item["scenario_id"], attempt_no,
                     item["started_at"], ended_at, "completed", sid),
                )
                db_sid = int(cur.lastrowid)

        prev_state = ""
        for i, (sales, cust) in enumerate(turns, 1):
            tags = parse_customer_tags(cust)
            # 与线上一致：没标签就留空，不用 'observing' 冒充判断结果
            state_after = tags.get("state", "") or None
            db.save_turn(
                db_sid, i, sales, strip_customer_tags(cust),
                state_before=prev_state or None,
                state_after=state_after,
                emotion=tags.get("emotion", ""),
                revealed_info=tags.get("info", ""),
                objection=tags.get("objection", ""),
                sales_signal=tags.get("signal", ""),
            )
            prev_state = state_after
        print(f"  -> 已写入 session_id={db_sid}，{len(turns)} 轮对话")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true", help="真正写入数据库")
    args = parser.parse_args()

    candidates, stats = collect_candidates()
    print("=== 扫描结果 ===")
    print(f"  session 文件总数 : {stats['total']}")
    print(f"  顾客会话         : {stats['customer']}")
    print(f"  无实际对话       : {stats['no_dialog']}（只发了开场白就退出）")
    print(f"  已在数据库中     : {stats['already']}")
    print(f"  待回填           : {stats['candidate']}")
    print()

    backfill(candidates, apply=args.apply)

    if not args.apply:
        print("\n[预览模式] 未写入任何数据。确认无误后加 --apply 执行。")


if __name__ == "__main__":
    main()
