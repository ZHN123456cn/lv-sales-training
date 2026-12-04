"""MySQL 客户画像必须真的进到顾客 prompt 里。

缺陷背景（2026-12-04 端到端验收）：
    customer_profiles 表里的 3 条人设绑的是 first_visit_needs /
    gift_recommendation / price_objection_value 三个**历史**场景 ID，
    而生产用的 5 个内置场景一条画像都没有。结果：
      * list_customer_profiles(内置场景) 永远返回空；
      * 路由回退成 profile_id = scenario.id 伪造外键；
      * 更关键的是 prompt 用的是内置 Scenario.customer_profile，
        MySQL 里的画像内容**一次都没进过 prompt**，整张表空转。

这些断言锁住"画像内容确实被注入"，以及"不注入该注入之外的东西"。
"""

from __future__ import annotations

from backend.training_scenarios import (
    build_customer_system_prompt,
    build_profile_section,
    build_scenario_brief,
    get_scenario,
)

PROFILE = {
    "customer_profile_id": "casual_browser",
    "scenario_id": "first_time",
    "name": "首次进店顾客",
    "persona_type": "casual_browser",
    "background": "28 岁职场女性，今天第一次走进 LV 门店。",
    "surface_behavior": "回应简短、有些拘谨。",
    "hidden_needs": "想找一只低调、耐用、通勤能用的包。",
    "budget_range": "10000-20000",
    "style_preference": "低调、经典",
    "main_concerns": "怕被强推。",
    "objection_triggers": "销售一上来就报价时触发防备。",
    "information_release_rules": "先只说随便看看，建立信任后才透露预算。",
    "state_transition_rules": "observing -> interested: 销售保持距离并问开放问题",
    "success_conditions": "客户愿意试背或比较两个方案。",
    "difficulty": "基础",
    "is_active": 1,
}


def test_profile_section_contains_every_injected_field():
    section = build_profile_section(PROFILE)
    assert "28 岁职场女性" in section
    assert "10000-20000" in section
    assert "怕被强推" in section
    assert "销售一上来就报价时触发防备" in section
    assert "客户愿意试背或比较两个方案" in section


def test_state_transition_rules_not_injected():
    """状态机已经写在 IDENTITY.md 里，再灌一遍等于给模型两份规则。"""
    section = build_profile_section(PROFILE)
    assert "observing -> interested" not in section
    assert "state_transition" not in section


def test_meta_columns_not_injected():
    """主键、is_active、persona_type 之类不该进 prompt。"""
    section = build_profile_section(PROFILE)
    assert "casual_browser" not in section
    assert "is_active" not in section
    assert "首次进店顾客" not in section  # name 已被内置画像覆盖


def test_empty_profile_returns_empty_section():
    assert build_profile_section(None) == ""
    assert build_profile_section({}) == ""


def test_system_prompt_contains_profile_details():
    scenario = get_scenario("first_time")
    assert scenario is not None
    prompt = build_customer_system_prompt(scenario, "张三", PROFILE)
    assert "28 岁职场女性" in prompt
    assert "剧本细则" in prompt
    # 内置人设不能被数据库画像顶掉
    assert "你是一位 28 岁的职场女性" in prompt


def test_system_prompt_without_profile_uses_builtin_only():
    scenario = get_scenario("first_time")
    assert scenario is not None
    prompt = build_customer_system_prompt(scenario, "张三")
    assert "剧本细则" not in prompt
    assert scenario.customer_profile in prompt


def test_scenario_brief_contains_profile_details():
    """每轮注入的 <scenario> 段也要带画像，否则第一轮有、后面几轮没有。"""
    scenario = get_scenario("first_time")
    assert scenario is not None
    brief = build_scenario_brief(scenario, PROFILE)
    assert "28 岁职场女性" in brief
    assert "剧本细则" in brief
