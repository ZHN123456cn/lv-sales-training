"""
培训路由：模拟客户 + 教练评价。

GET  /api/training/scenarios           列出可用场景
POST /api/training/start               开始培训（学生信息 + 场景）
POST /api/training/evaluate            结束演练，教练评价
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from agent.loop import AgentLoop
from agent.reasoning import strip_reasoning
from agent.session import Session, SessionManager

from .. import database as db
from ..core.agent_manager import AgentManager
from ..dependencies import get_agent_manager, get_session_manager
from ..report_parser import parse_report
from ..retrieval import retrieval_for_evaluation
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


def _strip_think_tags(text: str) -> str:
    """移除 LLM 输出中的思考块。

    实现移到 `agent/reasoning.py`：路由层原本自己写了一份正则，而引擎层
    处理流式碎片必须用状态机，两份实现迟早不一致。这里只保留函数名兼容
    老调用点。
    """
    clean, _ = strip_reasoning(text or "")
    return clean.strip()


class TrainingStartRequest(BaseModel):
    student_name: str = Field(..., min_length=1, description="学生姓名")
    student_id: str = Field(..., min_length=1, description="学号")
    scenario_id: str = Field(..., min_length=1, description="场景 ID")


class EvaluateRequest(BaseModel):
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
    manager.register_scenario_prompt(scenario.id, build_scenario_brief(scenario))

    # 构建客户系统提示
    system_prompt = build_customer_system_prompt(scenario, req.student_name)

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
    db_error = None
    try:
        trainee = db.upsert_trainee(req.student_name, student_id=req.student_id)
        trainee_id = int(trainee["trainee_id"])
        profiles = db.list_customer_profiles(scenario.id)
        profile_id = profiles[0]["customer_profile_id"] if profiles else ""
        attempt = db.next_attempt_no(trainee_id, scenario.id)
        db_session_id = db.create_session(
            trainee_id, scenario.id, profile_id or scenario.id, attempt
        )
        db.link_agent_session(db_session_id, session.id)
    except Exception as exc:  # noqa: BLE001
        db_error = str(exc)

    return {
        "session_id": session.id,
        "db_session_id": db_session_id,
        "opening_message": opening,
        "scenario": {
            "id": scenario.id,
            "title": scenario.title,
            "icon": scenario.icon,
        },
        **({"db_warning": db_error} if db_error else {}),
    }


@router.post("/evaluate")
async def evaluate(
    req: EvaluateRequest,
    manager: AgentManager = Depends(get_agent_manager),
    session_mgr: SessionManager = Depends(get_session_manager),
):
    """结束演练并触发教练评价（同一场演练串行，防重复报告）。

    重复点击的后果不是"多一份报告"这么轻：两次评价并发跑，前端先超时的那次
    仍在后端跑完并写库，于是同一场演练出现两份时间戳不同、分数可能不同的报告，
    学员不知道该信哪一份。所以这里直接 409，让第二次点击看到明确原因。
    """
    if not manager.try_acquire_session(req.session_id):
        raise HTTPException(
            status_code=409,
            detail="该场演练正在评估中，请等待本次评估完成，不要重复提交",
        )
    try:
        return await _evaluate_impl(req, manager, session_mgr)
    finally:
        manager.release_session(req.session_id)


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
    scenario = get_scenario(req.scenario_id)
    if scenario is None:
        raise HTTPException(status_code=404, detail=f"场景不存在：{req.scenario_id}")

    try:
        session = session_mgr.load_session(req.session_id)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail=f"Session 不存在：{req.session_id}")

    # 只取 user + assistant 的文本对话（过滤工具调用）
    dialogue_lines = []
    sales_lines: list[str] = []
    customer_lines: list[str] = []
    for msg in session.messages:
        role = msg.get("role")
        content = msg.get("content", "")
        if not content or role not in ("user", "assistant"):
            continue
        # user = 销售顾问，assistant = 客户
        speaker = "销售顾问" if role == "user" else "客户"
        dialogue_lines.append(f"{speaker}：{content}")
        (sales_lines if role == "user" else customer_lines).append(content)

    dialogue_text = "\n\n".join(dialogue_lines)
    if not dialogue_text:
        raise HTTPException(status_code=400, detail="对话历史为空，无法评价")

    # 评估前检索知识库：教练的工具白名单是空的（挂工具会陷入调用循环、报告卡几分钟），
    # 所以知识必须在 prompt 里就位，而不是让模型自己去查。
    retrieval = retrieval_for_evaluation(sales_lines, customer_lines)

    # 构建评价请求
    evaluation_prompt = build_evaluation_prompt(
        scenario, req.student_name, req.student_id, dialogue_text,
        reference_section=retrieval["reference_section"],
    )

    coach_loop = None
    try:
        # 用配置副本跑教练，不 switch_agent：切换会改共享配置，一旦评价不再
        # 独占事件循环，并发的 chat 请求就会拿到教练身份去扮演顾客。
        eval_session = session_mgr.new_session(work_dir="agent:coach")
        coach_loop = AgentLoop(
            config=manager.build_isolated_coach_config(),
            session=eval_session,
            llm=manager.llm,
            skill_registry=manager.skill_registry,
            enabled_tools_override=[],
        )
        # 必须走 AgentLoop，不能裸调 LLM：
        # 教练的 95 行评价体系（5 个维度、输出格式、评分标准）在
        # workspace_coach/IDENTITY.md 里，只有 ContextManager 会把它拼进
        # system prompt。裸调用等于对一个看不见评价体系的模型说"按你的评价体系评"，
        # 结果就是它自己编一套 4 维度/100 分制——而且不报错。
        #
        # 放线程池：整段评价是同步阻塞调用（实测 29–55s），留在事件循环里
        # 期间所有接口都不响应。
        evaluation = await run_in_threadpool(coach_loop.run, evaluation_prompt)
        # 总分是派生值，不该由模型算：实测出现过「总分 24 / 五维之和 20」。
        # 解析不完整时此处原样放行（质检器 T-TOTAL-01 会继续抓）。
        evaluation, total_info = reconcile_report_total(
            evaluation, COACH_EVALUATION_DIMENSIONS
        )
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=500, detail=f"生成评价失败：{exc}")
    finally:
        if coach_loop is not None:
            coach_loop.close()

    # 持久化教练报告到 MySQL（从 session 找回 db_session_id）
    db_report_id = None
    db_error = None
    # 提出来先声明：落库那段在 try 里，一旦落库抛异常，返回体仍要能拿到
    # 已经解析好的结构化结果——报告本身已经生成，不该因为写库失败就连
    # 维度分一起丢掉。
    structured: dict = {}
    try:
        with db.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT session_id, trainee_id FROM sessions WHERE agent_session_id = %s ORDER BY session_id DESC LIMIT 1",
                    (req.session_id,),
                )
                row = cur.fetchone()
        if row:
            db_sid, trainee_id = int(row[0]), int(row[1])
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
            db_report_id = db.save_coach_report(
                db_sid, trainee_id, scenario.id, evaluation, total_score,
                citations=retrieval["citations_json"],
                structured=structured,
            )
            db.end_session(db_sid)
    except Exception as exc:  # noqa: BLE001
        db_error = str(exc)

    return {
        "evaluation": evaluation,
        "student_name": req.student_name,
        "student_id": req.student_id,
        "scenario": scenario.title,
        "db_report_id": db_report_id,
        # 五维分数与四段结构化内容：既落库也回传。
        # 只落库不回传的话"解析出来了"只在 SQL 里成立，报告页仍然是一坨文本，
        # 用户看不到也没法核对。
        "dimension_scores": structured.get("dimension_scores") or None,
        "report_structured": structured or None,
        # 便于排查"报告总分看着不对"：ok/fixed/no_total/partial/out_of_range
        "total_reconciled": total_info.get("reason"),
        # 本次评估依据的知识（前端可展示"报告引用了哪些资料"）
        "citations": retrieval["hits"],
        "retrieval_query": retrieval["query"],
        **({"retrieval_warning": retrieval["warning"]} if retrieval["warning"] else {}),
        **({"db_warning": db_error} if db_error else {}),
    }
