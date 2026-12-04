"""让 MySQL 的客户画像真正覆盖 5 个内置训练场景。

背景（2026-12-04 端到端验收发现）：
    生产用的 5 个场景 ID 是 first_time / gift_buyer / lv_expert /
    high_net_worth / hesitant（backend/training_scenarios.py），
    而 customer_profiles 里那 3 条人设绑的是 first_visit_needs /
    gift_recommendation / price_objection_value —— 三个**历史遗留**的场景 ID，
    根本不在内置场景里。后果是：

      * list_customer_profiles("first_time") 永远返回空列表；
      * 路由只好回退成 profile_id = scenario.id 伪造一个"画像 ID"；
      * 更关键的是，顾客 system prompt 用的是内置 Scenario.customer_profile，
        MySQL 里的画像内容**从来不进 prompt**，等于这张表全程空转。

本脚本做三件事：
    1. 3 条历史画像**原样保留**在它们的历史场景上（first_visit_needs /
       gift_recommendation / price_objection_value），只置为 inactive：
       它们仍被 10 条历史会话引用，不能挪走，挪了那些会话的外键就断了。
    2. 给 5 个内置场景各建一份**新**画像（profile_* 前缀）。新建而不是
       改绑，是因为画像 ID 必须和场景 ID 长得不一样：曾经把 session 的
       customer_profile_id 填成 scenario.id，看起来"有值"，其实是假的，
       再用同名会把这个坑重新埋一遍。
    3. 建一条 is_active=0 的 legacy_unknown 哨兵画像，给场景标识未知的
       历史会话一个合法的外键目标（inactive → 永远不会被注入 prompt）。

用法：
    python backend/scripts/migrate_customer_profiles.py           # 预览
    python backend/scripts/migrate_customer_profiles.py --apply   # 执行
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT_ROOT))

from backend import database as db  # noqa: E402

# 历史场景的画像：原样保留，只置为 inactive。
# 为什么保留：10 条 2026 年 5-6 月的历史会话引用着它们（customer_profile_id
# 指向 casual_browser / gift_hesitant / budget_sensitive）。把画像挪给内置
# 场景，这些会话的外键就断了；历史会话的外键本来就该指向"它当时那场
# 演练的人设"，不是指向另一个场景的人设。
LEGACY_PROFILES: list[dict] = [
    {
        "customer_profile_id": "casual_browser",
        "scenario_id": "first_visit_needs",
        "name": "随意浏览型客户",
        "persona_type": "casual_browser",
        "background": "周末路过门店，表面只是看看，其实近期想给自己买一个通勤包。",
        "surface_behavior": "回应简短，抗拒被紧跟；如果销售保持距离并提出轻量问题，会逐步打开。",
        "hidden_needs": "想找一个低调、耐用、能通勤也能周末用的包。",
        "budget_range": "15000-25000",
        "style_preference": "低调、经典、不要太显眼",
        "main_concerns": "怕被强推，怕买了不实用。",
        "objection_triggers": "销售一上来就报价或连续推荐具体款式时触发防备。",
        "information_release_rules": "先只说随便看看；被问到用途时透露通勤；被问到风格时透露低调偏好；建立信任后透露预算。",
        "state_transition_rules": (
            "observing -> interested: 销售保持距离并问开放问题; "
            "interested -> trust: 推荐前复述需求; "
            "observing/interested -> disengaged: 强推或忽视边界"
        ),
        "success_conditions": "客户愿意试背或比较两个方案。",
        "difficulty": "基础",
        "is_active": 0,
    },
    {
        "customer_profile_id": "gift_hesitant",
        "scenario_id": "gift_recommendation",
        "name": "送礼犹豫型客户",
        "persona_type": "gift_hesitant",
        "background": "客户想给重要对象送礼，但不了解对方具体喜好，担心送错。",
        "surface_behavior": "反复说不确定，容易在多个选择之间摇摆，需要销售帮助降低决策风险。",
        "hidden_needs": "想送一份体面但不过分张扬、对方日常能用的礼物。",
        "budget_range": "8000-20000",
        "style_preference": "稳妥、精致、易搭配",
        "main_concerns": "担心风格不合适、尺寸不合适、礼物显得太随意或太高调。",
        "objection_triggers": "销售直接推荐昂贵产品却不问对象关系和使用场合时触发迟疑。",
        "information_release_rules": "先说送人；被问到对象后透露关系；被问到场合后透露纪念日；被问预算后给出范围。",
        "state_transition_rules": (
            "observing -> interested: 销售问对象和场合; "
            "interested -> hesitant: 选择过多或理由不足; "
            "hesitant -> trust: 销售给出稳妥理由和替代方案; "
            "hesitant -> disengaged: 强推高价款"
        ),
        "success_conditions": "客户愿意在两个礼物方案中做选择。",
        "difficulty": "中等",
        "is_active": 0,
    },
    {
        "customer_profile_id": "budget_sensitive",
        "scenario_id": "price_objection_value",
        "name": "预算敏感型客户",
        "persona_type": "budget_sensitive",
        "background": "客户喜欢品牌但对价格敏感，会拿代购、折扣和其他品牌做比较。",
        "surface_behavior": "会直接说贵、试探有没有优惠；销售只强调高端反而更反感。",
        "hidden_needs": "想买一件能长期使用、保值感强、不容易过时的产品。",
        "budget_range": "10000-18000",
        "style_preference": "经典、耐看、维护成本低",
        "main_concerns": "担心价格虚高，担心售后和耐用性不值这个价。",
        "objection_triggers": "销售用面子、高端、限量压迫客户，或回避价格比较时触发异议升级。",
        "information_release_rules": (
            "先表达贵；被共情后说明比较过其他渠道；"
            "销售解释材质工艺和售后后透露长期使用需求。"
        ),
        "state_transition_rules": (
            "observing -> hesitant: 客户提出价格异议; "
            "hesitant -> interested: 销售共情并澄清顾虑; "
            "interested -> trust: 销售用具体价值解释而非空话; "
            "hesitant -> disengaged: 逼单或贬低其他渠道"
        ),
        "success_conditions": "客户愿意继续了解价值依据或询问售后细节。",
        "difficulty": "中等",
        "is_active": 0,
    },
]

# 内置场景 ID -> 画像内容。
# 画像字段含义见 customer_profiles 建表语句；budget_range 必须和
# backend/training_scenarios.py 里写的预算对得上，否则两段 prompt 打架。
BUILTIN_PROFILES: list[dict] = [
    {
        "customer_profile_id": "profile_first_time",
        "scenario_id": "first_time",
        "name": "首次进店顾客",
        "persona_type": "casual_browser",
        "background": (
            "28 岁职场女性，今天第一次走进 LV 门店。对品牌有认知但不深入，"
            "想找一只日常通勤用的包。"
        ),
        "surface_behavior": (
            "回应简短、有些拘谨，不太敢主动问价格；"
            "销售保持距离并提出轻量问题时会逐步打开。"
        ),
        "hidden_needs": "想找一只低调、耐用、通勤和周末都能用的包。",
        "budget_range": "10000-20000",
        "style_preference": "低调、经典、不要太显眼",
        "main_concerns": "怕被强推，怕买了不实用。",
        "objection_triggers": "销售一上来就报价或连续推荐具体款式时触发防备。",
        "information_release_rules": (
            "先只说随便看看；被问到用途时透露通勤；被问到风格时透露低调偏好；"
            "建立信任后才透露预算。"
        ),
        "state_transition_rules": (
            "observing -> interested: 销售保持距离并问开放问题; "
            "interested -> trust: 推荐前复述需求; "
            "observing/interested -> disengaged: 强推或忽视边界"
        ),
        "success_conditions": "客户愿意试背或比较两个方案。",
        "difficulty": "基础",
    },
    {
        "customer_profile_id": "profile_gift_buyer",
        "scenario_id": "gift_buyer",
        "name": "送礼顾客",
        "persona_type": "gift_hesitant",
        "background": (
            "35 岁男性，今天来给结婚 8 年的妻子买生日礼物；"
            "妻子一直很喜欢 LV 但自己舍不得买。"
        ),
        "surface_behavior": (
            "主动说出需求，但对款式没把握，容易在多个推荐之间摇摆，"
            "需要销售帮他降低决策风险。"
        ),
        "hidden_needs": "想送一份体面、不过分张扬、妻子日常用得上的礼物。",
        "budget_range": "20000-30000",
        "style_preference": "稳妥、精致、易搭配",
        "main_concerns": (
            "担心款式是否适合 35 岁女性、尺寸是否合适、"
            "包装够不够精美、有没有贺卡服务。"
        ),
        "objection_triggers": "销售直接推荐昂贵产品却不问对象关系和使用场合时触发迟疑。",
        "information_release_rules": (
            "先说送人；被问到对象后透露是妻子；被问到场合后透露是生日；"
            "被问预算后给出范围。"
        ),
        "state_transition_rules": (
            "observing -> interested: 销售问对象和场合; "
            "interested -> hesitant: 选择过多或理由不足; "
            "hesitant -> trust: 销售给出稳妥理由和替代方案; "
            "hesitant -> disengaged: 强推高价款"
        ),
        "success_conditions": "客户愿意在两个礼物方案中做选择。",
        "difficulty": "中等",
    },
    {
        "customer_profile_id": "profile_hesitant",
        "scenario_id": "hesitant",
        "name": "犹豫型顾客",
        "persona_type": "budget_sensitive",
        "background": (
            "32 岁白领，已经第 3 次来看同一款 LV 包，很喜欢但总觉得价格偏高；"
            "会拿代购、折扣和其他品牌做比较。"
        ),
        "surface_behavior": "会直接说贵、试探有没有优惠；销售只强调高端反而更反感。",
        "hidden_needs": "想买一件能长期使用、保值感强、不容易过时的产品。",
        "budget_range": "10000-18000",
        "style_preference": "经典、耐看、维护成本低",
        "main_concerns": "担心价格虚高，担心售后和耐用性不值这个价。",
        "objection_triggers": "销售用面子、高端、限量压迫客户，或回避价格比较时触发异议升级。",
        "information_release_rules": (
            "先表达贵；被共情后说明比较过其他渠道；"
            "销售解释材质工艺和售后后透露长期使用需求。"
        ),
        "state_transition_rules": (
            "observing -> hesitant: 客户提出价格异议; "
            "hesitant -> interested: 销售共情并澄清顾虑; "
            "interested -> trust: 销售用具体价值解释而非空话; "
            "hesitant -> disengaged: 逼单或贬低其他渠道"
        ),
        "success_conditions": "客户愿意继续了解价值依据或询问售后细节。",
        "difficulty": "中等",
    },
    {
        "customer_profile_id": "profile_lv_expert",
        "scenario_id": "lv_expert",
        "name": "LV 资深顾客",
        "persona_type": "fashion_expert",
        "background": (
            "30 岁时尚达人，已经拥有 Speedy、Neverfull、Alma 等 5 个 LV 包，"
            "对系列、材质和限量款非常熟悉，能辨别真假和年份。"
        ),
        "surface_behavior": (
            "会主动抛专业问题考销售顾问；对方答不上来会立刻质疑其专业性。"
        ),
        "hidden_needs": "想确认新款与限量款的真实差异，并看到销售拿出同等水准的判断力。",
        "budget_range": "不受预算限制（关注新款与限量款）",
        "style_preference": "设计细节、限量编号、当季配色",
        "main_concerns": "怕买到常规款，怕销售顾问用话术糊弄。",
        "objection_triggers": "销售顾问说不出系列差异、材质或年份时被当场质疑。",
        "information_release_rules": (
            "先考销售顾问的产品功底；对方答得上才透露自己在等哪一款配色。"
        ),
        "state_transition_rules": (
            "observing -> interested: 销售答得出系列与材质差异; "
            "interested -> trust: 给出有依据的新款对比; "
            "interested -> disengaged: 销售明显不懂产品"
        ),
        "success_conditions": "客户认可销售的专业度，愿意聊新款或限量款的细节。",
        "difficulty": "高级",
    },
    {
        "customer_profile_id": "profile_vip_client",
        "scenario_id": "high_net_worth",
        "name": "高净值客户",
        "persona_type": "vip_client",
        "background": (
            "45 岁企业高管，穿着考究，是 LV 的 VIP 客户，每年消费 50 万以上。"
        ),
        "surface_behavior": (
            "语气简短、节奏慢，默认对方应该认识自己；"
            "被当普通顾客接待会明显不满。"
        ),
        "hidden_needs": "要的是稀缺性、独特性和被重视的服务体验，而不是价格优惠。",
        "budget_range": "不受预算限制（年消费 50 万以上）",
        "style_preference": "限量款、定制款、稀缺配色，不接受大路货",
        "main_concerns": "被怠慢；只推常规款；没有专属服务。",
        "objection_triggers": (
            "销售叫不出姓氏、没有 VIP 服务意识、直接推常规款时触发不满。"
        ),
        "information_release_rules": (
            "先暗示身份与需求，不主动报预算；被识别为 VIP 后才谈具体款式。"
        ),
        "state_transition_rules": (
            "observing -> interested: 销售识别出 VIP 身份并提供专属服务; "
            "interested -> trust: 提供限量或定制选项; "
            "interested -> disengaged: 被当普通顾客接待"
        ),
        "success_conditions": "客户认可服务规格，愿意进入 VIP 室并考虑限量或定制款。",
        "difficulty": "困难",
    },
]

# 场景标识未知的历史会话用这条哨兵画像兜底。
# is_active=0 → 永远不会被 get_customer_profile() 取到，也就永远不会被
# 注入 prompt；它只是让 sessions.customer_profile_id 有个合法的外键目标。
LEGACY_UNKNOWN_PROFILE = {
    "customer_profile_id": "legacy_unknown",
    "scenario_id": "unknown",
    "name": "历史会话（场景标识未知）",
    "persona_type": "unknown",
    "background": "历史迁移数据，原始记录未标注场景。",
    "surface_behavior": "",
    "hidden_needs": "",
    "budget_range": "",
    "style_preference": "",
    "main_concerns": "",
    "objection_triggers": "",
    "information_release_rules": "",
    "state_transition_rules": "",
    "success_conditions": "",
    "difficulty": "",
    "is_active": 0,
}

FIELDS = (
    "scenario_id", "name", "persona_type", "background", "surface_behavior",
    "hidden_needs", "budget_range", "style_preference", "main_concerns",
    "objection_triggers", "information_release_rules", "state_transition_rules",
    "success_conditions", "difficulty", "is_active",
)

# 重复画像：第一次改绑方案时用场景名当画像 ID 建过这两条，
# 与后来的 profile_* 内容完全重复。置为 inactive 保留（历史会话可能
# 还引用着它们），但不再参与 prompt 注入——同一个场景挂两份生效画像，
# 取哪一份全看 ORDER BY，那是运气不是设计。
DEPRECATED_PROFILE_IDS = ("lv_expert", "vip_client")


def _diff(old: dict, item: dict) -> list[str]:
    changes: list[str] = []
    for field in FIELDS:
        new = item.get(field, 1 if field == "is_active" else None)
        if field in old and str(old[field]) != str(new):
            changes.append(f"{field}: {old[field]!r} -> {new!r}")
    return changes


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true", help="真正写入数据库")
    args = parser.parse_args()

    with db.get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT customer_profile_id, scenario_id, name, budget_range, is_active "
                "FROM customer_profiles ORDER BY customer_profile_id"
            )
            cols = [d[0] for d in cur.description]
            existing = {r[0]: dict(zip(cols, r)) for r in cur.fetchall()}

    targets = LEGACY_PROFILES + BUILTIN_PROFILES + [LEGACY_UNKNOWN_PROFILE]
    print("=== 目标画像 ===")
    for item in targets:
        print(f"  {item['customer_profile_id']:<18} -> {item['scenario_id']:<22} {item['name']}")
        old = existing.get(item["customer_profile_id"])
        if not old:
            print("      新建")
            continue
        print(f"      现有 scenario_id={old['scenario_id']} "
              f"budget={old.get('budget_range')!r} active={old.get('is_active')}")
        changes = _diff(old, item)
        for change in changes:
            print(f"      改 {change}")
        if not changes:
            print("      无变化")

    if not args.apply:
        print("\n[dry-run] 加 --apply 执行。")
        return 0

    with db.get_conn() as conn:
        with conn.cursor() as cur:
            for item in targets:
                values = [item["customer_profile_id"]]
                for field in FIELDS:
                    values.append(item.get(field, 1 if field == "is_active" else None))
                placeholders = ",".join(["%s"] * (len(FIELDS) + 1))
                updates = ",".join([f"{f}=VALUES({f})" for f in FIELDS])
                cur.execute(
                    f"INSERT INTO customer_profiles "
                    f"(customer_profile_id,{','.join(FIELDS)}) VALUES ({placeholders}) "
                    f"ON DUPLICATE KEY UPDATE {updates}",
                    tuple(values),
                )
            placeholders = ",".join(["%s"] * len(DEPRECATED_PROFILE_IDS))
            cur.execute(
                f"UPDATE customer_profiles SET is_active = 0 "
                f"WHERE customer_profile_id IN ({placeholders})",
                DEPRECATED_PROFILE_IDS,
            )
    print(f"[OK] 已写入 {len(targets)} 条客户画像")
    return 0


if __name__ == "__main__":
    sys.exit(main())
