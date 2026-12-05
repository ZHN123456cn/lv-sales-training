"""report_parser 的解析用例。

三种真实存在过的报告写法各一条，外加两个"不许编造"的边界：
解析不出东西时返回空结构、建议与示范话术不能混进问题描述。
"""
from backend.report_parser import parse_report

# 写法一：表格评分（现行格式）
FORMAT_TABLE = """## 📊 演练评估报告

### 综合得分：9 / 50 分

| 评价维度 | 得分 | 简评 |
|---------|------|------|
| 接待礼仪 | 2/10 | 未正式迎宾 |
| 需求挖掘 | 1/10 | 未提问 |
| 产品知识 | 1/10 | 未介绍 |
| 销售技巧 | 2/10 | 无价值塑造 |
| 沟通表达 | 3/10 | 逻辑偏离 |

### ✅ 亮点

1. **态度礼貌、情绪稳定**  
   两轮发言均未表现出不耐烦。

### 🔧 待改进

1. **问题：迎宾角色错位**  
   销售顾问首轮说“您好，我想找个通勤用的包”，把自己放在了顾客的位置。

   **建议**：使用三步式迎宾。  
   **示范话术**：  
   > “您好，欢迎光临 Louis Vuitton。您可以先慢慢看。”

2. **问题：预算异议处理消极**  
   顾客说“这款有点超预算了，我再看看别的品牌”，销售直接放弃。

   **建议**：尊重预算并回到需求。  
   **示范话术**：  
   > “完全理解，我们就在您的预算区间里看。”

### 📝 总结

本次演练角色定位有偏差，需先修正迎宾链路。
"""

# 写法二：标题式评分（旧格式，六维）
FORMAT_HEADING = """## 📊 综合评分

### 1. 需求挖掘 — 6.0/10
### 2. 客户共情 — 6.0/10
### 3. 推荐匹配 — 8.0/10
### 4. 异议处理 — 5.0/10
### 5. 成交推进 — 9.0/10 🏆
### 6. 专业表达 — 6.0/10

## ✨ 亮点总结

1. **需求总结精准**：Turn 6 的「低调简单、耐用」总结让客户感到被理解

## ⚠️ 待改进

1. **需求挖掘启动太晚**：前三轮连续推荐两款产品，但完全不了解客户

## 🔄 话术改写建议

### 改写 1：初次接待

| 类型 | 内容 |
|------|------|
| **原话** | 你好！你可以随便看看 |
| **改写** | 您好，欢迎光临！您可以先随意看看。 |
"""

# 写法三：加粗里带严重度、字段名独立成粗体
FORMAT_LABEL = """## 📊 演练评估报告

### 🔧 待改进

**1. 【严重】开场把顾客台词说给了自己**
- **问题**：顾客说"我就随便看看"，你的回答"我想看看今天有什么新款包包"是顾客会说的话。
- **建议**：开场完成欢迎、自我介绍、主动提供帮助三个动作。
- **示范话术**：
  > "欢迎光临路易威登，很高兴为您服务。"

### 🎯 下一步练习建议

1. 练开场三句
"""

# 写法四：裸标签同行 + 无总分行（实测 report_id=35 的真实形状）
FORMAT_BARE_LABEL = """## 评分表

| 评价维度 | 得分 | 简评 |
|---------|------|------|
| 接待礼仪 | 7/10 | 问候及时 |
| 需求挖掘 | 5/10 | 能确认异议 |
| 产品知识 | 3/10 | 表述笼统 |
| 销售技巧 | 4/10 | 方向对 |
| 沟通表达 | 6/10 | 简洁有礼 |

## 亮点
1. 对价格顾虑先表示理解，没有反驳顾客，符合处理价格异议时“不施压”的原则。

## 待改进
1. **问题**：价值塑造停留在“经典、耐看、会更有质感”等泛化表述，没有用具体事实解释价格差。 **建议**：按照材质、工艺复杂度逐项说明。 **示范话术**：“您在意价格很正常。与其只比较标价，我更希望和您把材质逐项看清楚。”

## 总结
本次演练展现了较好的接待意识。
"""


def test_table_format_five_dimensions():
    r = parse_report(FORMAT_TABLE)
    assert r["dimension_scores"] == {
        "接待礼仪": 2.0,
        "需求挖掘": 1.0,
        "产品知识": 1.0,
        "销售技巧": 2.0,
        "沟通表达": 3.0,
    }
    assert len(r["strengths"]) == 1
    assert r["strengths"][0]["title"] == "态度礼貌、情绪稳定"
    assert len(r["weaknesses"]) == 2
    assert r["weaknesses"][0]["problem"] == "迎宾角色错位"
    assert len(r["rewrite_suggestions"]) == 2
    assert "本次演练角色定位有偏差" in r["growth_summary"]


def test_heading_format_six_dimensions():
    r = parse_report(FORMAT_HEADING)
    assert len(r["dimension_scores"]) == 6
    assert r["dimension_scores"]["成交推进"] == 9.0
    assert r["dimension_scores"]["异议处理"] == 5.0
    # 旧格式的改写藏在表格里，不在「待改进」段
    assert any("您可以先随意看看" in d for d in r["rewrite_suggestions"])
    # 亮点总结不能被当成「总结」段
    assert "需求总结精准" not in r["growth_summary"]


def test_label_format_with_severity():
    r = parse_report(FORMAT_LABEL)
    assert r["weaknesses"][0]["severity"] == "严重"
    assert r["weaknesses"][0]["problem"] == "开场把顾客台词说给了自己"
    assert "三个动作" in r["weaknesses"][0]["suggestion"]
    # 「下一步练习建议」不是总结，不能被误抓
    assert r["growth_summary"] == ""


def test_suggestion_and_demo_not_leaked_into_detail():
    r = parse_report(FORMAT_TABLE)
    first = r["weaknesses"][0]
    assert "三步式迎宾" not in first["detail"]      # 建议内容
    assert "欢迎光临 Louis Vuitton" not in first["detail"]  # 示范话术


def test_quotes_exclude_demo_scripts():
    r = parse_report(FORMAT_TABLE)
    # 只取学员/顾客真实发言，教练给的示范话术不算证据
    assert "您好，我想找个通勤用的包" in r["evidence_quotes"]
    assert all("欢迎光临 Louis Vuitton" not in q for q in r["evidence_quotes"])


def test_empty_input_returns_empty_structure():
    r = parse_report("")
    assert r["dimension_scores"] == {}
    assert r["strengths"] == []
    assert r["weaknesses"] == []
    assert r["evidence_quotes"] == []
    assert r["rewrite_suggestions"] == []
    assert r["growth_summary"] == ""


def test_no_fabrication_when_sections_missing():
    r = parse_report("## 只有一段话\n随便写点东西。")
    assert r["dimension_scores"] == {}
    assert r["weaknesses"] == []
    assert r["growth_summary"] == ""


def test_bare_label_format_keeps_problem_detail():
    """裸标签写法（`**问题**：xxx`）必须留下问题描述。

    实测 report_id=35 就是这个形状：加粗部分被识别成字段名「问题」后
    被清空，detail 跟着被清空——detail 一空，引用原句就一个都取不到，
    evidence_quotes 恒为空。
    """
    r = parse_report(FORMAT_BARE_LABEL)
    assert len(r["weaknesses"]) == 1
    w = r["weaknesses"][0]
    assert w["detail"], "问题描述不能丢"
    assert "价值塑造停留在" in w["detail"]


def test_bare_label_format_quotes_are_extracted():
    """问题描述里的引号内容要能进 evidence_quotes。"""
    r = parse_report(FORMAT_BARE_LABEL)
    assert r["evidence_quotes"], "引用原句不能为空"
    assert any("经典、耐看、会更有质感" in q for q in r["evidence_quotes"])


def test_bare_label_format_suggestion_excludes_demo():
    """建议里不能混进示范话术——report_id=35 串味就串在这里。"""
    r = parse_report(FORMAT_BARE_LABEL)
    suggestion = r["weaknesses"][0]["suggestion"]
    assert "按材质" in suggestion or "按照材质" in suggestion
    assert "示范话术" not in suggestion
    assert "与其只比较标价" not in suggestion


def test_bare_label_format_rewrite_suggestions_extracted():
    r = parse_report(FORMAT_BARE_LABEL)
    assert len(r["rewrite_suggestions"]) == 1
    assert "与其只比较标价" in r["rewrite_suggestions"][0]


def test_bare_label_strength_without_bold_title():
    """亮点没有加粗标题时（`1. xxx`），正文不能被清空。"""
    r = parse_report(FORMAT_BARE_LABEL)
    assert len(r["strengths"]) == 1
    assert r["strengths"][0]["detail"], "亮点正文不能丢"
    assert "对价格顾虑先表示理解" in r["strengths"][0]["detail"]
