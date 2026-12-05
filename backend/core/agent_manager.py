"""
Agent Manager：后端 Agent 生命周期管理（单例）。

职责：
  - 加载 AgentConfig（复用现有 agent.config.load_config）
  - 非交互式初始化 AgentScope（绕过 CLI 的 input() 提示）
  - 维护共享的 LLMClient 和 SkillRegistry（只读，可跨请求复用）
  - 为每个 Session 缓存一个 AgentLoop（AgentLoop 持有 session 状态，且
    初始化可能启动 MCP 子进程，代价较高，不宜每请求重建）
  - 线程安全：使用锁保护 loop 字典，避免并发请求创建重复实例

使用方式：
  manager = AgentManager.get_instance()
  loop = manager.get_or_create_loop(session)
  for token in loop.stream_run(message):
      ...
"""

from __future__ import annotations

import copy
import threading
from pathlib import Path

from agent.agents import (
    ensure_agent_workspace,
    ensure_agent_workspace_contents,
    normalize_agent_id,
    read_identity,
    scope_for,
    workspace_exists,
)
from agent.config import AgentConfig, load_config
from agent.llm import LLMClient
from agent.loop import AgentLoop
from agent.session import Session, SessionManager
from agent.skills import SkillRegistry, load_skills


class AgentManager:
    """单例 Agent 管理器。"""

    _instance: "AgentManager | None" = None
    _instance_lock = threading.Lock()

    def __init__(self) -> None:
        self._config: AgentConfig = load_config()
        self._init_agent_scope(normalize_agent_id(self._config.agents.default))
        # LLMClient 延迟初始化：没有 API Key 时也能启动服务，
        # 仅在首次实际调用聊天时才创建（避免启动即崩溃）。
        self._llm: LLMClient | None = None
        self._llm_lock = threading.Lock()
        self._skill_registry: SkillRegistry = load_skills(self._config)
        # session_id -> AgentLoop
        self._loops: dict[str, AgentLoop] = {}
        self._loops_lock = threading.Lock()
        # 正在处理中的 session（防止同一 session 并发请求导致消息错乱）
        self._busy_sessions: set[str] = set()
        self._busy_lock = threading.Lock()
        # 固定的 SessionManager（使用项目根目录下的 .sessions，不随 agent 切换）
        # 这样培训 session 在 customer/coach agent 切换后仍能正确加载
        self._session_manager = SessionManager(self._config.project_root / ".sessions")

    # ------------------------------------------------------------------
    # 单例
    # ------------------------------------------------------------------

    @classmethod
    def get_instance(cls) -> "AgentManager":
        if cls._instance is None:
            with cls._instance_lock:
                if cls._instance is None:
                    cls._instance = cls()
        return cls._instance

    @classmethod
    def reset(cls) -> None:
        """关闭所有 loop 并重置单例（测试用）。"""
        if cls._instance is not None:
            cls._instance.close_all_loops()
        with cls._instance_lock:
            cls._instance = None

    # ------------------------------------------------------------------
    # AgentScope 初始化（非交互式，替代 main.py 的 setup_agent_scope）
    # ------------------------------------------------------------------

    def _init_agent_scope(self, agent_id: str) -> None:
        """确保指定 Agent workspace 存在，并绑定到 config。"""
        scope = scope_for(self._config.project_root, agent_id)
        if not workspace_exists(self._config.project_root, agent_id):
            ensure_agent_workspace(scope)
        else:
            ensure_agent_workspace_contents(scope)
        self._config.agent_scope = scope
        self._config.identity_text = read_identity(scope)
        # 输出契约跟着 agent 走：契约描述的是"这个 agent 怎么说话"，
        # 顾客要输出状态标记行、教练要输出评分表。放在 config.output_contract
        # 里由 ContextManager 钉到 system prompt 末尾（离生成最近的位置）。
        self._config.output_contract = self._output_contract_for(agent_id)

    @staticmethod
    def _output_contract_for(agent_id: str) -> str:
        """按 agent id 取输出契约。"""
        from backend.training_scenarios import (
            COACH_OUTPUT_CONTRACT,
            CUSTOMER_OUTPUT_CONTRACT,
        )

        if agent_id == "customer":
            return CUSTOMER_OUTPUT_CONTRACT
        if agent_id == "coach":
            return COACH_OUTPUT_CONTRACT
        return ""

    def switch_agent(self, agent_id: str) -> None:
        """切换当前 Agent（非交互式）。会清空所有缓存的 loop。"""
        agent_id = normalize_agent_id(agent_id)
        self.close_all_loops()
        self._init_agent_scope(agent_id)
        self._skill_registry = load_skills(self._config)

    # ------------------------------------------------------------------
    # 属性访问
    # ------------------------------------------------------------------

    @property
    def config(self) -> AgentConfig:
        return self._config

    @property
    def llm(self) -> LLMClient:
        """延迟初始化 LLMClient。没有 API Key 时抛出明确错误。"""
        if self._llm is None:
            with self._llm_lock:
                if self._llm is None:
                    if not self._config.llm.api_key:
                        raise RuntimeError(
                            "未配置 LLM API Key。请在 config.yaml 中设置 llm.api_key，"
                            "或在 .env 中设置 AGENT_API_KEY 环境变量。"
                        )
                    self._llm = LLMClient(self._config.llm)
        return self._llm

    @property
    def skill_registry(self) -> SkillRegistry:
        return self._skill_registry

    @property
    def current_agent_id(self) -> str:
        return self._config.agent_scope.id if self._config.agent_scope else "main"

    @property
    def session_manager(self) -> SessionManager:
        """固定的 SessionManager，使用项目根目录下的 .sessions，不随 agent 切换。"""
        return self._session_manager

    def build_isolated_coach_config(self) -> AgentConfig:
        """返回一份指向 coach workspace 的配置副本，**不改共享实例**。

        为什么需要副本：
            原来的做法是 switch_agent("coach") → 跑评价 → switch_agent("customer")。
            整个过程阻塞事件循环，所以"全局配置被临时改掉"不会被别的请求看到。
            一旦把评价挪到线程池、让事件循环继续服务其他请求，
            期间任何一 chat 请求都会拿到 coach 的身份去扮演顾客——
            表现为顾客突然用教练口吻点评，而且不报错。

            复制一份配置、只给这次评价用，就没有共享状态可被踩。
        """
        cfg = copy.deepcopy(self._config)
        scope = scope_for(cfg.project_root, "coach")
        if not workspace_exists(cfg.project_root, "coach"):
            ensure_agent_workspace(scope)
        cfg.agent_scope = scope
        cfg.identity_text = read_identity(scope)
        # 输出契约：副本是从共享 config 深拷贝来的，那份可能还留着顾客的
        # 状态标记行契约。这里换成教练的评分表契约——否则教练会按顾客
        # 的格式输出，报告结构解析不出来。
        cfg.output_contract = self._output_contract_for("coach")
        # 教练评价要生成一整篇长报告。沿用对话的 60s read timeout 会把
        # 每次尝试都砍断——非流式调用是一次性读完整 body，生成 200 秒的
        # 报告在 60s 处被判超时，SDK 再重试，实测一次评价跑了 4 次尝试、
        # 229 秒。评价有自己的超时口径。
        # （注：改成流式生成后这条注释的"非流式"前提已变，但独立超时
        #  口径仍然必要——流式下它是"两个 chunk 之间的空闲超时"。）
        if cfg.llm.evaluation_timeout > 0:
            cfg.llm.timeout = cfg.llm.evaluation_timeout
        return cfg

    def build_coach_llm(self, config: AgentConfig) -> LLMClient:
        """按教练配置新建一个独立的 LLMClient。

        为什么要独立实例：共享的那个 client 是按对话场景的超时建的
        （llm.timeout=60），而教练评价需要更宽的单次读超时。LLMClient
        在构造时就把 timeout 固化进 http client，事后改配置不生效，
        所以只能另建一个。调用方负责 close()。
        """
        return LLMClient(config.llm)

    def register_scenario_prompt(self, scenario_id: str, text: str) -> None:
        """登记场景正文，供 ContextManager 每轮拼 `<scenario>` 段。

        存在 `config.scenario_prompts` 这个**映射**里而不是 config 的单值字段：
        整个 manager 共享同一个 AgentConfig 实例，写单值会让后创建的会话
        覆盖先创建的会话（顾客 A 用着顾客 B 的场景，且不报错）。
        映射只读、按 id 取值，共享是安全的。
        """
        if not scenario_id:
            return
        self._config.scenario_prompts[str(scenario_id)] = str(text)

    # ------------------------------------------------------------------
    # AgentLoop 缓存
    # ------------------------------------------------------------------

    def get_or_create_loop(self, session: Session) -> AgentLoop:
        """
        获取或创建与 session 关联的 AgentLoop。
        同一 session_id 复用同一 loop；不同 session 各自独立。
        """
        with self._loops_lock:
            loop = self._loops.get(session.id)
            if loop is None:
                # 顾客模拟场景必须零工具：IDENTITY 要求顾客"完全沉浸角色、不输出思考"，
                # 任何工具调用（尤其 shell 会触发会话中出现的 🔧 shell 面板）
                # 都是角色穿帮。用空白名单从源头切断，而不是靠前端隐藏。
                # 教练评价同理：纯文本生成，不需要任何工具。挂工具会让模型
                # 陷入工具调用循环（实测 20 轮 × 阻塞 LLM = 报告卡几分钟）。
                is_scope_agent = session.work_dir in ("agent:customer", "agent:coach")
                loop = AgentLoop(
                    config=self._config,
                    session=session,
                    llm=self.llm,
                    skill_registry=self._skill_registry,
                    enabled_tools_override=[] if is_scope_agent else None,
                )
                self._loops[session.id] = loop
            return loop

    def invalidate_loop(self, session_id: str) -> None:
        """关闭并移除指定 session 的 loop（session 删除/切换时调用）。"""
        with self._loops_lock:
            loop = self._loops.pop(session_id, None)
        if loop is not None:
            loop.close()

    def close_all_loops(self) -> None:
        """关闭所有缓存的 loop。"""
        with self._loops_lock:
            loops = list(self._loops.values())
            self._loops.clear()
        for loop in loops:
            loop.close()

    # ------------------------------------------------------------------
    # Session 并发保护
    # ------------------------------------------------------------------

    def try_acquire_session(self, session_id: str) -> bool:
        """
        尝试占用一个 session，防止并发请求。
        返回 True 表示成功占用，False 表示该 session 正在处理其他请求。
        """
        with self._busy_lock:
            if session_id in self._busy_sessions:
                return False
            self._busy_sessions.add(session_id)
            return True

    def release_session(self, session_id: str) -> None:
        """释放 session 占用。"""
        with self._busy_lock:
            self._busy_sessions.discard(session_id)
