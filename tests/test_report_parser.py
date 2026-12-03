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
