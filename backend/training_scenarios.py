"""
LV 销售培训模拟场景配置。

每个场景定义一种顾客画像和进店情境，用于客户 Agent 角色扮演。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, asdict


@dataclass(frozen=True)
class Scenario:
    id: str
    title: str
    icon: str
    description: str
    # 注入到客户 Agent 的场景描述（会作为 system 上下文）
    customer_profile: str
    # 顾客开场行为描述
    opening_behavior: str


SCENARIOS: list[Scenario] = [
    Scenario(
        id="first_time",
        title="首次进店顾客",
        icon="🛍️",
        description="第一次走进 LV 门店的顾客，对品牌有认知但不深入，想找日常使用的包。",
        customer_profile=(
            "你是一位 28 岁的职场女性，今天第一次走进 LV 门店。"
            "你月薪 1.5 万，想找一个可以通勤用的包，预算 1-2 万。"
            "你对 LV 的了解仅限于知道它是名牌，看过别人背经典老花款。"
            "你有些拘谨，不太敢主动问价格，担心被推销。"
            "你希望销售顾问能亲切自然地接待你，不要一上来就强推贵的产品。"
        ),
        opening_behavior=(
            "你推门走进门店，环顾四周，有些拘谨地看了看展示的包，"
            "然后小声说：'你好，我就随便看看...'"
        ),
    ),
    Scenario(
        id="gift_buyer",
        title="送礼顾客",
        icon="🎁",
        description="要给妻子/女友买生日礼物的顾客，不确定选什么款式，需要专业建议。",
        customer_profile=(
            "你是一位 35 岁的男性，今天来 LV 给妻子买生日礼物。"
            "你们结婚 8 年，妻子一直很喜欢 LV 但自己舍不得买。"
            "你预算 2-3 万，希望选一款她会喜欢且实用的包。"
            "你对 LV 产品了解不多，需要销售顾问帮你推荐。"
            "你会关心款式是否适合 35 岁女性、包装是否精美、有没有贺卡服务。"
        ),
        opening_behavior=(
            "你走进门店，径直走向销售顾问，说：'你好，我想给我太太买个生日礼物，"
            "你们有什么推荐吗？'"
        ),
    ),
    Scenario(
        id="lv_expert",
        title="LV 资深顾客",
        icon="👑",
        description="已经拥有多个 LV 产品的老顾客，对品牌非常了解，专门来看看新款和限量款。",
        customer_profile=(
            "你是一位 30 岁的时尚达人，已经拥有 Speedy、Neverfull、Alma 等 5 个 LV 包。"
            "你对 LV 的系列、材质、限量款非常了解，能辨别真假和年份。"
            "今天你专门来看最新款 Capucines 和限量系列。"
            "你希望销售顾问也很专业，如果你提到的产品对方不知道，你会质疑其专业性。"
            "你会主动展示知识，考验销售顾问的产品功底。"
        ),
        opening_behavior=(
            "你走进门店，直接问：'你们这次 Capucines 新出的配色到货了吗？"
            "就是那个蟒蛇皮手柄的限定款。'"
        ),
    ),
    Scenario(
        id="high_net_worth",
        title="高净值客户",
        icon="💎",
        description="资产丰厚的 VIP 客户，关注品质和独特性，希望被重视，需要 VIP 级服务。",
        customer_profile=(
            "你是一位 45 岁的企业高管，穿着考究，佩戴百达翡丽手表。"
            "你是 LV 的 VIP 客户，每年消费 50 万以上。"
            "你不关注价格，只关注独特性、稀缺性和私人定制服务。"
            "你希望销售顾问能叫出你的姓氏，提供 VIP 室服务，"
            "推荐限量款或定制款，而不是大路货。"
            "如果被当作普通顾客接待，你会非常不满。"
        ),
        opening_behavior=(
            "你走进门店，气场强大，淡淡说：'我想看一些别人没有的款式。'"
        ),
    ),
    Scenario(
        id="hesitant",
        title="犹豫型顾客",
        icon="🤔",
        description="很喜欢某款产品但下不了决心，反复纠结，需要被专业说服。",
        customer_profile=(
            "你是一位 32 岁的白领，已经第 3 次来看同一款 LV 包了。"
            "你很喜欢这款包，但总觉得价格偏高，一直在纠结。"
            "你会说'再想想'、'有点贵'、'下次再来'，其实心里已经很想要了。"
            "你希望销售顾问能帮你下定决心，但不要用逼单的方式。"
            "如果对方能讲清楚产品价值和保值性，你会更容易被说服。"
        ),
        opening_behavior=(
            "你走进门店，直接走到之前看中的那款包前，说：'我又来了..."
            "这个包我看了好几次了，但还是有点下不去手...'"
        ),
    ),
]


def get_scenario(scenario_id: str) -> Scenario | None:
    """根据 ID 获取场景。"""
    for s in SCENARIOS:
        if s.id == scenario_id:
            return s
    return None


def list_scenarios() -> list[dict]:
    """返回场景列表（用于前端展示）。"""
    return [
        {
            "id": s.id,
            "title": s.title,
            "icon": s.icon,
            "description": s.description,
        }
        for s in SCENARIOS
    ]


# MySQL customer_profiles 里可以注入 prompt 的增量字段（字段名 -> 中文标签）。
#
# 为什么不把整行都灌进去：
#   * state_transition_rules 故意不注入——状态机（observing / interested /
#     hesitant / trust / disengaged）已经写在 workspace_customer/IDENTITY.md，
#     再灌一遍等于给模型两份规则，模型会挑着听，反而更容易跑偏。
#   * customer_profile_id / scenario_id / is_active / created_at 是主键与
#     元数据，对扮演顾客没有意义，灌进去只会稀释画像。
#   * persona_type / name 已被下面的"顾客画像"覆盖。
PROFILE_PROMPT_FIELDS: tuple[tuple[str, str], ...] = (
    ("background", "背景"),
    ("surface_behavior", "表面行为"),
    ("hidden_needs", "隐藏需求"),
    ("budget_range", "预算区间"),
    ("style_preference", "风格偏好"),
    ("main_concerns", "主要顾虑"),
    ("objection_triggers", "触发异议的情形"),
    ("information_release_rules", "信息释放规则"),
    ("success_conditions", "成交信号"),
)


def build_profile_section(profile: dict | None) -> str:
    """把 MySQL 里的客户画像压成可注入 prompt 的增量描述。

    画像为空时返回空串——内置场景（`Scenario.customer_profile`）已经够用，
    不该因为数据库里查不到画像就把顾客变成"没有人设的顾客"。
    """
    if not profile:
        return ""
    lines: list[str] = []
    for field, label in PROFILE_PROMPT_FIELDS:
        value = str(profile.get(field) or "").strip()
        if value:
            lines.append(f"- {label}：{value}")
    if not lines:
        return ""
    return "\n".join(lines)


def build_customer_system_prompt(
    scenario: Scenario,
    student_name: str,
    profile: dict | None = None,
) -> str:
    """构建客户 Agent 的完整系统提示（身份 + 场景 + 数据库画像）。

    profile 来自 MySQL customer_profiles。内置的 `Scenario.customer_profile`
    是"人设卡"，MySQL 画像是"剧本细则"（隐藏需求、异议触发、信息释放节奏），
    两者互补：前者决定"我是谁"，后者决定"我怎么演"。
    """
    extra = build_profile_section(profile)
    profile_block = (
        f"{scenario.customer_profile}\n\n【剧本细则】\n{extra}"
        if extra
        else scenario.customer_profile
    )
    return (
        f"你现在要扮演 LV 门店的一位真实顾客，与销售顾问 {student_name} 对话。\n\n"
        f"【场景设定】{scenario.title}\n"
        f"{scenario.description}\n\n"
        f"【顾客画像】\n{profile_block}\n\n"
        f"【你的开场行为】\n{scenario.opening_behavior}\n\n"
        "请严格按照以上设定扮演顾客，自然真实地与销售顾问对话。"
        "记住：你是顾客，不是 AI，不要出戏。"
    )


CUSTOMER_OUTPUT_CONTRACT = (
    "【本轮回复格式】\n"
    "先说台词，另起一行输出状态标记行。标记行是必填项，六个字段一个都不能少，"
    "少一个系统就记不到状态：\n"
    "[state:observing|interested|hesitant|trust|disengaged] "
    "[action:continue|purchase|leave] "
    "[emotion:2-6个中文字] [info:没有就写none] "
    "[objection:没有就写none] [signal:没有就写none]\n"
    "例：[state:trust] [action:purchase] [emotion:满意] [info:通勤用] "
    "[objection:none] [signal:明确要求打包]"
)


COACH_OUTPUT_CONTRACT = (
    "【本轮输出格式】\n"
    "直接输出评价报告正文，不要输出任何思考过程、分析或前言。\n"
    "报告必须包含且只包含以下结构，缺一段就解析不出结构化结果：\n"
    "## 演练评估报告\n"
    "\n"
    "**学员**：{姓名}  **学号**：{学号}  **场景**：{场景名}\n"
    "\n"
    "### 综合得分：X / 50 分\n"
    "\n"
    "| 评价维度 | 得分 | 简评 |\n"
    "|---------|------|------|\n"
    "| 接待礼仪 | X/10 | xxx |\n"
    "| 需求挖掘 | X/10 | xxx |\n"
    "| 产品知识 | X/10 | xxx |\n"
    "| 销售技巧 | X/10 | xxx |\n"
    "| 沟通表达 | X/10 | xxx |\n"
    "\n"
    "### ✅ 亮点\n"
    "1. **亮点标题**\n"
    "   亮点正文。\n"
    "\n"
    "### 🔧 待改进\n"
    "1. **问题：问题标题**\n"
    "   问题描述：具体现象，引用学员原话。\n"
    "   **建议**：改进建议\n"
    "   **示范话术**：\n"
    "   > \"示范话术内容\"\n"
    "\n"
    "### 📝 总结\n"
    "xxx\n"
    "\n"
    "### 🎯 下一步练习建议\n"
    "1. xxx\n"
    "\n"
    "硬性要求：\n"
    "1. 必须有「### 综合得分：X / 50 分」这一行，X 写五维之和；"
    "五个维度的得分各为 1-10 的整数，总分就是这五项相加的结果。\n"
    "2. 「**问题**」「**建议**」「**示范话术**」必须各占一行，"
    "示范话术用 `> \"...\"` 引用块单独成行——挤在一行会让解析器把示范话术"
    "当成建议的后半截。\n"
    "3. 亮点和待改进的每一条都要有加粗标题。\n"
    "4. 「**问题**」下一行必须写问题描述正文，并在里面引用学员的原话——"
    "这一行是评价原句的唯一来源，不写就取不到任何证据。"
)


def build_scenario_brief(scenario: Scenario, profile: dict | None = None) -> str:
    """场景正文：每轮注入 system prompt 的 `<scenario>` 段内容。

    只含"这一场是谁、预算多少、知识水平如何"这类**稳定事实**；
    不含「开场行为」——那句话只在第 1 轮有意义，每轮都注入会让顾客反复打招呼。

    这里**不再**带输出格式契约：契约改由 AgentConfig.output_contract
    钉到 system prompt 的末尾（见 agent/context.py）。原先契约写在本段里，
    后面还跟着 Skill rules、skills 列表、Memory rules、<memory>——
    几百上千 token 把契约埋在中段，模型经常漏掉格式要求，实测整场 6 轮
    全部漏掉状态标记行（turns 的 state/emotion 全为 NULL）。
    """
    extra = build_profile_section(profile)
    profile_block = (
        f"{scenario.customer_profile}\n\n【剧本细则】\n{extra}"
        if extra
        else scenario.customer_profile
    )
    return (
        f"【场景】{scenario.title}\n"
        f"{scenario.description}\n\n"
        f"【顾客画像】\n{profile_block}"
    )


def build_evaluation_prompt(
    scenario: Scenario,
    student_name: str,
    student_id: str,
    dialogue_text: str,
    reference_section: str = "",
) -> str:
    """教练评价请求正文（生产 /evaluate 与质检复现必须逐字一致）。

    抽成函数的原因：这段文本此前内联在路由里，质检侧只能手抄一份。
    手抄的副本一定会漂移——改了一边忘了另一边，两边测的就不是同一件事。
    现在生产调它、质检生成它、回归脚本比对它。

    reference_section: 检索到的【参考资料】+【资料使用要求】段，由
    backend/retrieval.py 组织。默认空串 → 输出与未接入知识库时逐字一致，
    这样历史复现脚本不会因为这次改造而失真。
    """
    return (
        f"请你作为 LV 销售培训教练，评价以下销售顾问的模拟演练表现。\n\n"
        f"【学员信息】\n"
        f"姓名：{student_name}\n"
        f"学号：{student_id}\n"
        f"模拟场景：{scenario.title} - {scenario.description}\n\n"
        f"【完整对话记录】\n{dialogue_text}\n\n"
        f"{reference_section}"
        "请按照你的评价体系，给出结构化评估报告（包含各维度打分、亮点、待改进、示范话术、总结和下一步练习建议）。\n"
        "直接输出评价报告，不要包含任何思考过程。"
    )


# ---------------------------------------------------------------------------
# 报告自洽性：总分按维度之和重算
# ---------------------------------------------------------------------------

# 维度行：`| 接待礼仪 | 5/10 | 简评 |`（简评可空，也可能没有第三列）
_DIM_ROW = re.compile(r"^\|\s*([^|]+?)\s*\|\s*(\d+(?:\.\d+)?)\s*/\s*10\s*\|", re.M)
# 总分：`### 综合得分：24 / 50 分`
_TOTAL = re.compile(r"(综合得分\s*[:：]\s*)(\d+(?:\.\d+)?)(\s*/\s*)(\d+(?:\.\d+)?)")

# 总分上限：五个维度各 1-10 分。
TOTAL_MAX = 50


def _insert_total_line(text: str, total: float) -> str:
    """把派生出来的总分写回正文，让下游正则照样能匹配到。

    插在评分表**前面**（表头之前），不能插在表头和第一行之间——
    那样会把表格撑成两段，markdown 直接坏掉。
    """
    lines = text.splitlines()
    idx = next((i for i, ln in enumerate(lines) if _DIM_ROW.match(ln)), None)
    if idx is None:
        return text
    start = idx
    # 回退到表头行（表头与分隔行都以 | 开头）
    while start > 0 and lines[start - 1].lstrip().startswith("|"):
        start -= 1
    lines.insert(start, "")
    lines.insert(
        start + 1,
        f"### 综合得分：{total:g} / {TOTAL_MAX} 分（总分按各维度之和派生）",
    )
    lines.insert(start + 2, "")
    return "\n".join(lines)


def reconcile_report_total(text: str, expected_dims: list[str]) -> tuple[str, dict]:
    """让「综合得分」等于各维度之和，并在改写处标注。

    为什么必须做（F-20261116-04）：
        实测出现过「综合得分 24 / 50」而五维是 5+3+3+4+5=20 的报告。
        格式完全正确、每个维度都写了，唯独总分是模型另算的一份。
        这种错误不会触发任何程序异常，只有把两个数字相加才看得出——
        而学员会照着错的分数决定下一步练什么。

    原则：**解析不完整就原样返回，绝不猜**。
        宁可保留一个可疑的总分（质检器的 T-TOTAL-01 会抓），
        也不能因为正则没匹配全就把报告改坏。

    唯一例外是「总分行整个缺失」：五维齐全时，维度之和是**可验证的派生值**
    （报告 35 实测就属于这一类——它写全了五个维度却没写总分行，
    导致 total_score 落库为 NULL、前端拿不到分数）。
    这不是猜：数值由表里的五个数字直接相加得到，且会把派生出的总分
    写回正文，让下游正则照样能匹配到。

    Returns:
        (新文本, info)。info.reason 取值：
        - `ok`            总分与维度之和一致，未改动
        - `fixed`         不一致，已按维度之和改写
        - `derived`       没找到「综合得分」，但五维齐全，已按维度之和补出总分
        - `no_total`      没找到「综合得分」，且维度不齐，不补
        - `no_dims`       没解析到任何维度分
        - `partial`       维度数与预期不符（可能缺项），不改
        - `out_of_range`  维度之和超过分母或为负，不改
    """
    dims: dict[str, float] = {}
    for name, score in _DIM_ROW.findall(text):
        name = name.strip()
        # 表头与分隔行也会命中 `| xxx | n/10 |` 形态的可能性极低，
        # 但仍要求维度名在预期集合里，避免把别的表格算进来。
        if name in expected_dims:
            dims[name] = float(score)

    total_match = _TOTAL.search(text)
    if total_match is None:
        # 没有总分行：五维齐全就派生一个，维度不齐就原样放行。
        if not dims:
            return text, {"reason": "no_total"}
        if len(dims) != len(expected_dims):
            return text, {"reason": "no_total", "found": sorted(dims), "dims": dims}
        computed = sum(dims.values())
        if computed <= 0 or computed > TOTAL_MAX:
            return text, {"reason": "out_of_range", "computed": computed, "max": TOTAL_MAX}
        return (
            _insert_total_line(text, computed),
            {"reason": "derived", "computed": computed, "dims": dims},
        )

    if not dims:
        return text, {"reason": "no_dims"}
    if len(dims) != len(expected_dims):
        return text, {"reason": "partial", "found": sorted(dims), "dims": dims}

    reported = float(total_match.group(2))
    total_max = float(total_match.group(4))
    computed = sum(dims.values())

    if computed <= 0 or computed > total_max:
        return text, {"reason": "out_of_range", "computed": computed, "max": total_max}

    info = {
        "reason": "ok",
        "reported": reported,
        "computed": computed,
        "dims": dims,
    }
    if abs(reported - computed) < 1e-6:
        return text, info

    # 改写：只替换分数本身，保留原有分隔与单位写法。
    new_total = f"{computed:g}"
    replaced = (
        text[: total_match.start(2)]
        + new_total
        + text[total_match.end(2) :]
    )
    # 在前面那行（"### 综合得分…"所在行）末尾补一句说明，避免看起来像模型自己算的。
    line_start = replaced.rfind("\n", 0, total_match.start(1)) + 1
    line_end = replaced.find("\n", total_match.start(1))
    line_end = len(replaced) if line_end < 0 else line_end
    note = f"（总分已按各维度之和校正，原报告写作 {reported:g}）"
    replaced = replaced[:line_end] + note + replaced[line_end:]

    info["reason"] = "fixed"
    return replaced, info


# 教练报告的 5 个维度。这里是**唯一**允许出现维度名列表的地方：
# 路由用它做总分校正，测试用它和 workspace_coach/IDENTITY.md 比对。
# 别在别处再抄一份——此前口头约定的"产品推荐/品牌知识/成交"就是这么错的，
# 结果报告明明合格却被判 3/5。
COACH_EVALUATION_DIMENSIONS: list[str] = [
    "接待礼仪",
    "需求挖掘",
    "产品知识",
    "销售技巧",
    "沟通表达",
]
