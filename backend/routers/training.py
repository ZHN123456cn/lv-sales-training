"""
培训路由：模拟客户 + 教练评价。

GET  /api/training/scenarios           列出可用场景
POST /api/training/start               开始培训（学生信息 + 场景）
POST /api/training/evaluate            结束演练，教练评价
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from agent.loop import AgentLoop
from agent.reasoning import strip_reasoning
from agent.session import Session, SessionManager

from .. import database as db
from .. import eval_progress
from ..core.agent_manager import AgentManager
from ..dependencies import get_agent_manager, get_session_manager
from ..report_parser import filter_quotes_to_transcript, parse_report
from ..retrieval import retrieval_for_evaluation
from .chat import strip_customer_tags
from ..training_scenarios import (
    COACH_EVALUATION_DIMENSIONS,
    build_customer_system_prompt,
    build_evaluation_prompt,
    build_scenario_brief,
    get_scenario,
    list_scenarios,
    reconcile_report_total,
)

router = APIRouter(prefix="/api/training", tags=["training"])

logger = logging.getLogger(__name__)

# 滞留会话回收阈值（分钟）。一场演练正常几分钟内结束，provider 抖动时
# 单轮对话可能到 150s，所以不能设成"几十分钟"。默认 6 小时。
STALE_SESSION_MINUTES = int(os.getenv("SESSION_STALE_MINUTES", "360"))

# 教练评价的总时长上限（秒）。超时按 504 返回，且**不写库**——
# 宁可让用户重试，也不要留一份"半截报告"污染统计。
EVALUATE_DEADLINE_SECONDS = int(os.getenv("EVALUATE_DEADLINE_SECONDS", "240"))


class _EvaluationTimeout(Exception):
    """教练评价超过总时长预算。"""

    def __init__(self, seconds: int):
        super().__init__(f"评价超时（{seconds}s）")
        self.seconds = seconds


def _strip_think_tags(text: str) -> str:
    """移除 LLM 输出中的思考块。

    实现移到 `agent/reasoning.py`：路由层原本自己写了一份正则，而引擎层
    处理流式碎片必须用状态机，两份实现迟早不一致。这里只保留函数名兼容
    老调用点。
    """
    clean, _ = strip_reasoning(text or "")
    return clean.strip()


class TrainingStartRequest(BaseModel):
    # class_name: the DB column exists and upsert_trainee writes it, but the
    # signup form never collected it -- so it stayed NULL for every trainee
    # and per-class stats were impossible. Optional: empty keeps the stored
    # value (COALESCE in the upsert).
    class_name: str = ""

    student_name: str = Field(..., min_length=1, description="学生姓名")
    student_id: str = Field(..., min_length=1, description="学号")
    scenario_id: str = Field(..., min_length=1, description="场景 ID")


class EvaluateRequest(BaseModel):
    class_name: str = ""

    session_id: str = Field(..., min_length=1, description="演练 Session ID")
    student_name: str = Field(..., min_length=1, description="学生姓名")
    student_id: str = Field(..., min_length=1, description="学号")
    scenario_id: str = Field(..., min_length=1, description="场景 ID")


@router.get("/scenarios")
async def scenarios():
    """列出可用模拟场景。

    以内置场景为准：start/evaluate 用内置 ID（first_time 等）构建 prompt，
    MySQL 里的场景是历史迁移数据，ID 不同，不能作为 start 的选项返回。
    MySQL 场景通过 /api/scenarios/db 单独暴露供管理/展示用。
    """
    return {"scenarios": list_scenarios(), "source": "builtin"}


@router.get("/scenarios/db")
async def scenarios_from_db():
    """从 MySQL 读取历史场景定义（管理/展示用，不作为培训入口）。"""
    try:
        return {"scenarios": db.list_scenarios(), "source": "mysql"}
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=503, detail=f"MySQL 不可用：{exc}")


@router.post("/start")
async def start_training(
    req: TrainingStartRequest,
    manager: AgentManager = Depends(get_agent_manager),
    session_mgr: SessionManager = Depends(get_session_manager),
):
    """
    开始培训：
    1. 切换到客户 Agent
    2. 创建新 Session
    3. 根据场景生成客户开场消息
    4. 返回 session_id 和开场内容
    """
    scenario = get_scenario(req.scenario_id)
    if scenario is None:
        raise HTTPException(status_code=404, detail=f"场景不存在：{req.scenario_id}")

    # 告警收集器：DB 的任何一步失败都不该阻断演练，但要让人看得见。
    warnings: list[str] = []

    # 回收滞留会话：上一场演练人走了没点结束，sessions 就永远停在 active。
    # DB 挂了不该阻断开演，回收失败只记一笔。
    try:
        db.expire_stale_sessions(STALE_SESSION_MINUTES)
    except Exception as exc:  # noqa: BLE001
        warnings.append(f"回收滞留会话失败：{exc}")

    # 客户画像来自 MySQL。内置场景给的是"人设卡"，库里的画像给的是"剧本细则"
    #（隐藏需求、异议触发、信息释放节奏）。取不到画像不阻断演练——内置画像
    # 已足够开演——但必须留痕，否则"画像没生效"这件事就没人知道。
    profile = None
    try:
        profile = db.get_customer_profile(scenario.id)
    except Exception as exc:  # noqa: BLE001
        warnings.append(f"读取客户画像失败：{exc}")

    # 切换到客户 Agent
    manager.switch_agent("customer")

    # 创建新 Session，work_dir 中标记 agent 类型（供 chat 接口恢复上下文）
    # scenario_id 必须落进 session：后续每轮重建 system prompt 时，
    # 只能从 session 取"这场是哪个场景"（F-20261116-01）。
    session = session_mgr.new_session(
        work_dir="agent:customer",
        scenario_id=scenario.id,
    )

    # 场景正文登记进 config 映射，供每一轮的 <scenario> 段取用。
    # 在这里登记而不是只在下面拼 system_prompt：后者只在生成开场白时用一次。
    manager.register_scenario_prompt(
        scenario.id, build_scenario_brief(scenario, profile)
    )

    # 构建客户系统提示
    system_prompt = build_customer_system_prompt(scenario, req.student_name, profile)
    # 开场白不走 AgentLoop/ContextManager（它自己拼 system prompt），
    # 所以契约要显式补上，否则开场这一轮没有状态标记行。
    contract = getattr(getattr(manager, "config", None), "output_contract", "") or ""
    if contract:
        system_prompt = (
            f"{system_prompt}\n\n"
            f"<output_contract>\n{contract}\n</output_contract>"
        )

    # 用 LLM 生成客户开场
    try:
        response = manager.llm.chat_blocking(
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": (
                    "请开始你的角色，说出你进入门店后的第一句话。"
                    "直接以顾客身份说话，不要输出任何思考过程或内心独白标签。"
                    "可以用括号描述你的动作、神态和心理状态。"
                )},
            ],
        )
        opening = _strip_think_tags(response.content)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=500, detail=f"生成开场失败：{exc}")

    # 保存到 session（客户消息作为 assistant 角色）
    session.messages.append({"role": "assistant", "content": opening})
    session.touch()
    session_mgr.save_session(session)

    # 持久化到 MySQL：学员 + 会话（不阻断主流程，DB 失败只告警）
    db_session_id = None
    try:
        trainee = db.upsert_trainee(
            req.student_name,
            student_id=req.student_id,
            class_name=req.class_name,
        )
        trainee_id = int(trainee["trainee_id"])
        # customer_profile_id 必须指向真实存在的人设。此前这里取不到画像时
        # 回退成 scenario.id，等于把场景 ID 冒充成人设 ID——外键 30/36 孤儿
        # 就是这么来的。现在画像齐备时直接用真实 ID；仍取不到才退回场景 ID
        # 并明确告警（sessions.customer_profile_id 是 NOT NULL，不能留空）。
        profile_id = str((profile or {}).get("customer_profile_id") or "")
        if not profile_id:
            profile_id = scenario.id
            warnings.append(
                f"场景 {scenario.id} 没有对应的客户画像，"
                "customer_profile_id 退回用场景 ID 占位（外键不成立）"
            )
        attempt = db.next_attempt_no(trainee_id, scenario.id)
        db_session_id = db.create_session(
            trainee_id, scenario.id, profile_id, attempt
        )
        db.link_agent_session(db_session_id, session.id)
    except Exception as exc:  # noqa: BLE001
        warnings.append(str(exc))

    return {
        "session_id": session.id,
        "db_session_id": db_session_id,
        "opening_message": opening,
        "scenario": {
            "id": scenario.id,
            "title": scenario.title,
            "icon": scenario.icon,
        },
        # 前端可展示"这场用的是哪份人设"，出问题时能立刻定位到画像
        "customer_profile_id": (profile or {}).get("customer_profile_id"),
        **({"db_warning": "；".join(warnings)} if warnings else {}),
    }


@router.post("/evaluate")
async def evaluate(
    req: EvaluateRequest,
    manager: AgentManager = Depends(get_agent_manager),
    session_mgr: SessionManager = Depends(get_session_manager),
):
    """结束演练并触发教练评价（同一场演练串行 + 只评一次）。

    重复点击的后果不是"多一份报告"这么轻：两次评价并发跑，前端先超时的那次
    仍在后端跑完并写库，于是同一场演练出现两份时间戳不同、分数可能不同的报告，
    学员不知道该信哪一份。所以这里直接 409，让第二次点击看到明确原因。

    但 409 只挡"并发"，挡不住"顺序"：第一次评价已经写库、用户又点了一次结束，
    第二次会**再跑一遍模型**并再写一份（实测同一场演练出现总分 17.0 与 12.0
    两份报告）。真正的去重在 _evaluate_impl 里：已有报告就直接复用。
    """
    if not manager.try_acquire_session(req.session_id):
        raise HTTPException(
            status_code=409,
            detail="该场演练正在评估中，请等待本次评估完成，不要重复提交",
        )
    try:
        return await _evaluate_impl(req, manager, session_mgr)
    except _EvaluationTimeout as exc:
        eval_progress.finish(req.session_id, ok=False, detail=f"timeout after {exc.seconds}s")
        # 504 而不是 500：这是"上游模型太慢"，不是代码崩了。
        # 关键是不写库——宁可让用户重试，也不要留半截报告污染统计。
        raise HTTPException(
            status_code=504,
            detail=(
                f"教练评价超过 {exc.seconds} 秒仍未完成，已中断且未写入数据库。"
                "通常是模型服务响应过慢，请稍后重试。"
            ),
        )
    except HTTPException as exc:
        eval_progress.finish(req.session_id, ok=False, detail=str(exc.detail))
        raise
    finally:
        manager.release_session(req.session_id)


@router.get("/evaluate/progress")
async def evaluate_progress(session_id: str):
    """当前这场评价跑到哪一步了。

    评价是一次 40–300s 的长调用，前端只有一个转圈时用户分不清
    "在算" 和 "卡死了"。这里返回**真实**阶段与已耗时秒数，
    前端每 1.5s 轮询一次即可。

    查不到进度不是错误：可能是评价已经结束（进度条目还在，
    done=true），也可能是这一场根本没开始评价。
    """
    item = eval_progress.get(session_id)
    if item is None:
        return {"session_id": session_id, "stage": "idle", "label": "尚未开始评价",
                "detail": "", "elapsed": 0, "done": False, "ok": None}
    return item


def _load_json_field(value: Any) -> Any:
    """解析库里存成 JSON 文本的列；解析不了就返回 None，不猜。"""
    if value is None or value == "":
        return None
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return None


def _evaluate_deadline_seconds(manager: AgentManager) -> int:
    """本次评价允许占用的最长时间（秒）。

    优先取 config.yaml 的 llm.deadline；没配就用环境变量，再退回默认 240。
    这个值必须**小于**前端 /evaluate 的超时，否则前端会先放弃、
    后端还在写库——那正是"同一场演练出两份报告"的另一个来源。
    """
    configured = getattr(getattr(manager, "config", None), "llm", None)
    deadline = int(getattr(configured, "deadline", 0) or 0)
    return deadline if deadline > 0 else EVALUATE_DEADLINE_SECONDS


def _report_row_to_payload(row: dict) -> dict:
    """把 coach_reports 的一行还原成 /evaluate 的响应体形状。

    复用已有报告时，前端拿到的字段必须和首次生成时**完全一致**——
    否则第二次点击会渲染出少几个维度、或者看不到引用资料。
    """
    structured = {
        "dimension_scores": _load_json_field(row.get("dimension_scores")),
        "strengths": _load_json_field(row.get("strengths")),
        "weaknesses": _load_json_field(row.get("weaknesses")),
        "evidence_quotes": _load_json_field(row.get("evidence_quotes")),
        "rewrite_suggestions": _load_json_field(row.get("rewrite_suggestions")),
        "growth_summary": row.get("growth_summary") or None,
    }
    structured = {k: v for k, v in structured.items() if v not in (None, [], {})}
    return {
        "evaluation": row.get("markdown_report") or "",
        "db_report_id": row.get("report_id"),
        "dimension_scores": structured.get("dimension_scores") or None,
        "report_structured": structured or None,
        "citations": _load_json_field(row.get("citations")) or [],
        "total_reconciled": "reused",
    }


async def _evaluate_impl(
    req: EvaluateRequest,
    manager: AgentManager,
    session_mgr: SessionManager,
):
    """
    1. 加载对话历史
    2. 检索知识库，把参考资料拼进评价 prompt
    3. 用独立的教练配置跑评价（不动共享配置）
    4. 返回结构化评价报告并落库
    """
    # Real stage progress for the frontend to poll (see backend/eval_progress.py).
    eval_progress.start(req.session_id)
    scenario = get_scenario(req.scenario_id)
    if scenario is None:
        raise HTTPException(status_code=404, detail=f"场景不存在：{req.scenario_id}")

    try:
        session = session_mgr.load_session(req.session_id)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail=f"Session 不存在：{req.session_id}")

    # 先认领数据库会话：既用来做"只评一次"去重，也用来落库。
    db_sid = None
    trainee_id = None
    try:
        with db.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT session_id, trainee_id FROM sessions "
                    "WHERE agent_session_id = %s ORDER BY session_id DESC LIMIT 1",
                    (req.session_id,),
                )
                row = cur.fetchone()
        if row:
            db_sid, trainee_id = int(row[0]), int(row[1])
    except Exception:  # noqa: BLE001 - 查不到只影响去重，不阻断评价
        db_sid, trainee_id = None, None

    # 去重：这场演练已经评过了就把原报告原样返回，不再跑模型、不再写库。
    # 复用时额外回一个 reused 标记，前端据此提示"这是已有报告"。
    if db_sid is not None:
        try:
            existing = db.get_reports(session_id=db_sid)
        except Exception:  # noqa: BLE001
            existing = []
        if existing:
            payload = _report_row_to_payload(existing[0])
            # 复用路径同样要过滤引用原句：库里存的是**当时**解析出来的结果，
            # 那时还没有"只保留对话里真出现过的句子"这道关。历史报告里
            # 混着教练的转述，直接展示还是会让学员以为那是自己的原话。
            structured = payload.get("report_structured") or {}
            if structured.get("evidence_quotes"):
                try:
                    turns = db.get_turns(db_sid)
                    utterances = [
                        t
                        for row in turns
                        for t in (row.get("sales_message"), row.get("customer_message"))
                        if t
                    ]
                    structured["evidence_quotes"] = filter_quotes_to_transcript(
                        structured["evidence_quotes"], utterances
                    )
                    payload["report_structured"] = structured
                except Exception:  # noqa: BLE001 - 过滤失败就原样返回，不阻断复用
                    logger.warning(
                        "复用路径的引用原句过滤失败：session_id=%s", db_sid
                    )
            payload.update({
                "student_name": req.student_name,
                "student_id": req.student_id,
                "scenario": scenario.title,
                "reused": True,
                "retrieval_query": "",
            })
            eval_progress.finish(req.session_id, ok=True, detail="reused")
            return payload

    # 只取 user + assistant 的文本对话（过滤工具调用）
    # Keep the trainee row in sync. The signup form may not have collected
    # the class, but the evaluate request carries it -- record it here
    # instead of leaving class_name NULL forever.
    if req.class_name:
        try:
            db.upsert_trainee(
                req.student_name,
                student_id=req.student_id,
                class_name=req.class_name,
            )
        except Exception:  # noqa: BLE001 - never block the evaluation
            pass

    dialogue_lines = []
    sales_lines: list[str] = []
    customer_lines: list[str] = []
    for msg in session.messages:
        role = msg.get("role")
        content = msg.get("content", "")
        if not content or role not in ("user", "assistant"):
            continue
        # user = 销售顾问，assistant = 客户
        # 顾客 Agent 的回复尾部带 [state:...] 状态标记行。这些标签对教练没有
        # 意义，却会一路漏进检索 query（实测检索词里出现 "[state:observing]"，
        # 词法通道拿它去匹配知识库，纯属噪声），所以进正文前先剥掉。
        if role == "assistant":
            content = strip_customer_tags(content)
            if not content:
                continue
        speaker = "销售顾问" if role == "user" else "客户"
        dialogue_lines.append(f"{speaker}：{content}")
        (sales_lines if role == "user" else customer_lines).append(content)

    dialogue_text = "\n\n".join(dialogue_lines)
    if not dialogue_text:
        raise HTTPException(status_code=400, detail="对话历史为空，无法评价")

    # 评估前检索知识库：教练的工具白名单是空的（挂工具会陷入调用循环、报告卡几分钟），
    # 所以知识必须在 prompt 里就位，而不是让模型自己去查。
    eval_progress.update(req.session_id, "retrieving")
    retrieval = retrieval_for_evaluation(sales_lines, customer_lines)

    # 构建评价请求
    evaluation_prompt = build_evaluation_prompt(
        scenario, req.student_name, req.student_id, dialogue_text,
        reference_section=retrieval["reference_section"],
    )

    coach_loop = None
    coach_llm = None
    try:
        # 用配置副本跑教练，不 switch_agent：切换会改共享配置，一旦评价不再
        # 独占事件循环，并发的 chat 请求就会拿到教练身份去扮演顾客。
        eval_session = session_mgr.new_session(work_dir="agent:coach")
        coach_config = manager.build_isolated_coach_config()
        # 教练用独立的 LLMClient：共享那个的 read timeout 是按对话场景设的
        # （60s），而评价要一次性读完一整篇长报告，60s 会把每次尝试都砍断。
        coach_llm = manager.build_coach_llm(coach_config)
        coach_loop = AgentLoop(
            config=coach_config,
            session=eval_session,
            llm=coach_llm,
            skill_registry=manager.skill_registry,
            enabled_tools_override=[],
        )
        # 必须走 AgentLoop，不能裸调 LLM：
        # 教练的 95 行评价体系（5 个维度、输出格式、评分标准）在
        # workspace_coach/IDENTITY.md 里，只有 ContextManager 会把它拼进
        # system prompt。裸调用等于对一个看不见评价体系的模型说"按你的评价体系评"，
        # 结果就是它自己编一套 4 维度/100 分制——而且不报错。
        #
        # 放线程池：整段评价是同步阻塞调用（实测 29–229s），留在事件循环里
        # 期间所有接口都不响应。
        #
        # 为什么用 run_in_executor 而不是 run_in_threadpool：
        #   run_in_threadpool 走 anyio.to_thread.run_sync，默认
        #   abandon_on_cancel=False —— 取消会**等线程跑完**才生效，
        #   asyncio.wait_for 到了 deadline 也返回不了，超时形同虚设。
        #   run_in_executor 的 future 一取消就立刻返回，线程继续跑完但结果丢弃。
        eval_progress.update(req.session_id, "writing")
        deadline = _evaluate_deadline_seconds(manager)
        future = asyncio.get_running_loop().run_in_executor(
            None, coach_loop.run, evaluation_prompt
        )
        try:
            evaluation = await asyncio.wait_for(
                asyncio.shield(future), timeout=deadline
            )
        except (asyncio.TimeoutError, TimeoutError):
            # 超时：不写库、不返回半截报告，前端拿到明确的 504。
            future.cancel()
            raise _EvaluationTimeout(deadline)
        # 总分是派生值，不该由模型算：实测出现过「总分 24 / 五维之和 20」。
        # 解析不完整时此处原样放行（质检器 T-TOTAL-01 会继续抓）。
        eval_progress.update(req.session_id, "parsing")
        evaluation, total_info = reconcile_report_total(
            evaluation, COACH_EVALUATION_DIMENSIONS
        )
    except _EvaluationTimeout:
        # 超时不是"生成评价失败"，要原样抛给路由层转成 504。
        raise
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=500, detail=f"生成评价失败：{exc}")
    finally:
        if coach_loop is not None:
            coach_loop.close()
        if coach_llm is not None:
            coach_llm.close()

    # 持久化教练报告到 MySQL（从 session 找回 db_session_id）
    db_report_id = None
    db_error = None
    # 提出来先声明：落库那段在 try 里，一旦落库抛异常，返回体仍要能拿到
    # 已经解析好的结构化结果——报告本身已经生成，不该因为写库失败就连
    # 维度分一起丢掉。
    structured: dict = {}
    eval_progress.update(req.session_id, "saving")
    try:
        if db_sid is not None and trainee_id is not None:
            import re

            # 教练报告格式：### 综合得分：9 / 50 分
            # 也兼容"总分/总评/总计"等写法
            score_match = re.search(
                r"(?:综合得分|总分|总评|总计)[^\d]{0,10}(\d+(?:\.\d+)?)", evaluation
            )
            total_score = float(score_match.group(1)) if score_match else None
            # 结构化字段（五维分/亮点/待改进/引用原句/示范话术/总结）一并落库：
            # 只存 markdown 的话，"同一学员跨场次维度变化"只能靠解析文本，
            # 而每次报告的措辞并不稳定，等于把统计押在模型的语气上。
            structured = parse_report(evaluation)
            # 引用原句必须真的在对话里出现过。
            # 报告正文里教练也会用引号转述顾客的话（"经典、耐看、装电脑、
            # 通勤背也舒服"），那不是任何一方说过的原句；直接当"你的原话"
            # 展示会让学员以为自己说过这句话，溯源失真。
            # 判定用 turns 里的原文（学员侧 + 顾客侧），可验证。
            if db_sid is not None:
                try:
                    turns = db.get_turns(db_sid)
                    utterances = [
                        t
                        for row in turns
                        for t in (row.get("sales_message"), row.get("customer_message"))
                        if t
                    ]
                    structured["evidence_quotes"] = filter_quotes_to_transcript(
                        structured.get("evidence_quotes") or [], utterances
                    )
                except Exception:  # noqa: BLE001 - 过滤失败不该阻断落库
                    logger.warning(
                        "引用原句过滤失败，保留未过滤结果：session_id=%s", db_sid
                    )
            # 总分兜底：正文里既没有「综合得分」行、正则也没抓到分数时，
            # 用五个维度的和派生。五维之和是表里五个数字直接相加，
            # 是可验证的确定值，不是猜——报告 35 就属于这一类，
            # 结果 total_score 落库成 NULL，前端拿不到分数。
            if total_score is None:
                dims = {
                    k: v
                    for k, v in (structured.get("dimension_scores") or {}).items()
                    if k in COACH_EVALUATION_DIMENSIONS
                }
                if len(dims) == len(COACH_EVALUATION_DIMENSIONS):
                    total_score = float(sum(dims.values()))
            db_report_id = db.save_coach_report(
                db_sid, trainee_id, scenario.id, evaluation, total_score,
                citations=retrieval["citations_json"],
                structured=structured,
            )
            db.end_session(db_sid)
    except Exception as exc:  # noqa: BLE001
        db_error = str(exc)

    eval_progress.finish(req.session_id, ok=True)
    return {
        "evaluation": evaluation,
        "student_name": req.student_name,
        "student_id": req.student_id,
        "scenario": scenario.title,
        "db_report_id": db_report_id,
        # 本次是真的跑了一遍模型。复用旧报告时这个字段为 True，
        # 前端据此提示"已复用既有报告"，而不是假装刚生成。
        "reused": False,
        # 五维分数与四段结构化内容：既落库也回传。
        # 只落库不回传的话"解析出来了"只在 SQL 里成立，报告页仍然是一坨文本，
        # 用户看不到也没法核对。
        "dimension_scores": structured.get("dimension_scores") or None,
        "report_structured": structured or None,
        # 便于排查"报告总分看着不对"：ok/fixed/derived/no_total/partial/out_of_range
        "total_reconciled": total_info.get("reason"),
        # 本次评估依据的知识（前端可展示"报告引用了哪些资料"）
        "citations": retrieval["hits"],
        "retrieval_query": retrieval["query"],
        **({"retrieval_warning": retrieval["warning"]} if retrieval["warning"] else {}),
        **({"db_warning": db_error} if db_error else {}),
    }
