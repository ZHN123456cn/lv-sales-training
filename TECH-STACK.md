# 技术栈清单（LV 门店销售培训系统）

> 事实来源：当前仓库代码 + 运行时数据库，非设计稿。行数、数字均为实测。
> 生成时间：2026-12-04 · 对应提交 `23d8aac`

## 一、这个系统是什么

把「店长花 40 分钟陪新销售练一遍话术再点评」压成学生自己点几下就能跑完的闭环：

```
客户 Agent 演顾客  →  学生打字应对（网页）  →  教练 Agent 按 5 维 50 分制出报告
                                                  ↓
                                          分数与原文入库 → 下次看哪一维在涨
```

三个价值：**可重复**（同一场景练多少遍都行）、**可量化**（五维分数而非"感觉还行"）、
**可追溯**（报告里每句示范话术对应哪条知识库切片）。

代码规模：`agent/` 20 文件 5701 行 · `backend/` 32 文件 4702 行 ·
`frontend/src` 11 文件 2102 行 · `tests/` 20 文件 3650 行。

---

## 二、分层清单

| 层 | 技术 | 怎么用的 | 解决什么问题 |
|---|---|---|---|
| 前端 | Vue 3（Composition API）+ Vite 5 | 7 个单文件组件：学员信息 → 选场景 → 对话 → 评价报告 | 把只能跑 CLI 的演练变成学生能直接用的网页 |
| 前端通信 | fetch + ReadableStream 手写 SSE | `sse.js` 自行解析 `text/event-stream`，因为 EventSource 只支持 GET 而聊天要 POST | 客户回复逐字显示，等待 30–60s 不白屏；带 130s 空闲 / 300s 总时长兜底 |
| 接口层 | FastAPI + uvicorn + Pydantic 2 | 六组路由：`chat` / `training` / `sessions` / `agents` / `knowledge` / `tools` | HTTP 服务；`run_in_threadpool` 把阻塞的模型调用移出事件循环，评估期间其他接口不假死 |
| 并发保护 | 409 防重 + 单实例文件锁 | `try_acquire_session()` 同一场演练只能评一次；`single_instance.py` 锁区放 1024 字节偏移 | 防重复点击写出两份分数不同的报告；防两个后端进程抢同一个库 |
| Agent 引擎 | **自研 ReAct**（不依赖框架） | `loop.py` 387 行循环（最多 20 轮）/ `context.py` 拼 system prompt / `tools.py` 543 行 11 个工具 / `skills.py` / `memory.py` 1092 行 / `session.py` | 客户 Agent 与教练 Agent 各自独立人设、记忆、工具白名单，互不污染 |
| 多 Agent | 三个 workspace + 配置副本 | `main` / `coach` / `customer`，各自 `IDENTITY.md` + `memory.sqlite3` + `skills/` | 同进程跑两种角色；教练评价用配置副本而非 switch，避免并发请求拿到错身份 |
| 模型接入 | openai SDK → DeepSeek | `base_url=https://api.deepseek.com/v1`，`timeout 60`、`max_retries 3`、流式输出 | 国内可用；OpenAI 兼容意味着换供应商只改配置 |
| 知识检索 | 哈希向量 + 内存精确余弦 + 多路召回 | 见第四节 | 教练点评必须有品牌依据，不能是模型编的 |
| 持久化 | MySQL 8.0 七张表 + `.sessions` JSON 双写 | `sessions.agent_session_id` 桥接两边 | JSON 给 agent 运行时读；MySQL 给业务查——成长曲线一条 SQL |
| 报告结构化 | `report_parser.py` 290 行 | 兼容三代报告写法，解析五维分 / 亮点 / 待改进 / 引用原句 / 示范话术 / 总结 | 报告措辞每次都不一样，统计不能押在模型的语气上 |
| 工程 | pytest | 20 个测试文件，240 passed；含真实路由 + 假 AgentLoop 的端到端断言 | 防"改 A 坏 B"，也防测试只断言字符串存在 |

---

## 三、三套 Agent 实现（并存，不是两套）

| # | 位置 | 规模 | 角色 | 生产在用 |
|---|---|---|---|---|
| 1 | `agent/loop.py` 及同目录引擎模块 | ≈4818 行 | **手写 ReAct**，生产唯一引擎 | ✅ |
| 2 | `agent/langgraph_impl/` | 883 行 | **LangGraph A/B 对照** | ❌ 生产 0 引用 |
| 3 | `ReAct_agent_loop_tool_schema.py`（根目录） | 单文件 | 原生 LangChain 教学脚本 | ❌ 不在链路 |

第 2 套拆开：`graph.py` 282 行用 `StateGraph` + `MemorySaver` 复刻 ReAct 控制流；
`training_graph.py` 172 行用 `Command(goto=...)` 复刻三角色切换；
`ab_compare.py` 285 行跑同一黄金 case 集出对比报告。

已有对比结论（`agent/langgraph_impl/COMPARISON.md`）：质量 3/3 一致、Token 完全一致、
延迟 3.44ms（手写） vs 11.59ms（LangGraph），差值来自图调度开销。
判定口径是契约式检查（非空 / 关键内容 / 思考块不泄漏 / 工具结果入历史），不是人眼主观打分。

> 注意：这里是 **LangGraph**（LangChain 生态的图编排库），不是 LangChain 本身。
> 第 3 套才用了原生 LangChain API。

---

## 四、检索链路拆开看

| 环节 | 实现 | 说明 |
|---|---|---|
| 存储 | MySQL `rag_chunks`，56 条 | 向量存 float32 blob，不额外引向量数据库 |
| 索引 | `vector_index.py` 懒加载进内存 + numpy 精确余弦 | 56×1024 规模下精确计算比近似索引更快更准 |
| Embedding | `embedding.py` 字符 n-gram MD5 → 1024 维 L2 归一 | 本机 Chroma 在 Python 3.12 新建空库即段错误（Rust 绑定，except 拦不住），改自研；Ollama 未安装故不用真模型 |
| 召回策略 | `retrieval.py` 按句拆到最多 12 路查询后合并，`MIN_SCORE=0.20` | 整段拼接会稀释相似度（0.09 vs 单句 0.22），拆开才有召回 |
| 评测 | `scripts/eval_retrieval.py` + 20 可答 / 4 覆盖外 | **hit@1 0.65、hit@3 0.75、hit@5 0.75、MRR 0.6917**；阈值 0.20 是扫描标定，不是凭感觉 |

知识源：`luxury_sales/` 7 篇（品牌基础、产品基础、服务礼仪、需求挖掘、价值塑造、送礼策略、话术对照）。

---

## 五、数据库（实测行数）

| 表 | 行数 | 作用 |
|---|---|---|
| `sales_trainees` | 22 | 学员（姓名 + 学号，`student_id` 独立列） |
| `scenarios` | 9 | 5 个内置场景 + 同步来的场景 + `unknown` 哨兵 |
| `customer_profiles` | 3 | 场景绑定的客户人设 |
| `sessions` | 36 | 一场演练；`agent_session_id` 桥接 JSON 会话 |
| `turns` | 123 | 逐轮对话 |
| `coach_reports` | 15 | 报告正文 + 总分 + 五维分 + 四段结构化列 + `citations` |
| `rag_chunks` | 56 | 知识切片 + float32 向量 |

设计取舍：`coach_reports` 同时存 markdown 原文与结构化列。只存原文，统计要重新解析、
而措辞不稳定；只存结构化，原文丢了没法核对。`citations` 存本次注入的切片清单，
用来回答"报告里那句示范话术从哪来"。

---

## 六、依赖真实使用情况

14 个直接依赖，其中三处与直觉不符，需要知道：

| 依赖 | 状态 |
|---|---|
| `langgraph>=1.0.0` | **新补**（`23d8aac`）。仅 A/B 对照与测试需要，生产不 import |
| `sqlalchemy>=2.0.0` | **死依赖**：全项目 0 处 import，实际数据层用 `pymysql` 手写参数化 SQL |
| `chromadb` | **已移除**：Rust 绑定在本机 Python 3.12 新建空库即段错误，检索改自研 |
| `jieba` / `sqlite-vec` | 仅服务 `agent/memory.py` 的可选路径；`config.yaml` 里 `vector_enabled: false`，实际走关键词检索 |
| `langchain` / `langchain-openai` / `langchain-community` | 已安装但**不在清单内**：只有根目录教学脚本需要 |

`langchain-core` 由 `langgraph` 传递引入（当前 1.6.1），不单独钉版本——两个包各自钉下限，
升级节奏不一致时解析器会判冲突。

---

## 七、怎么跑

```bash
# 依赖
pip install -r requirements.txt

# 一键起前后端（后端 8000，前端 5173）
python run_all.py

# 或分开起
D:/anaconda3/python.exe -m uvicorn backend.main:app --host 127.0.0.1 --port 8000
cd frontend && npm run dev

# 健康检查（浅检 MySQL + 知识库统计；深检走 /api/health/knowledge）
curl http://127.0.0.1:8000/api/health

# 测试
python -m pytest -q

# 检索评测（可 --save baseline 重存基线）
python -m backend.scripts.eval_retrieval
```

配置在 `config.yaml`（LLM、记忆、工具白名单、会话），密钥建议放 `.env` 的 `AGENT_API_KEY`。

---

## 八、已知限制

1. **评估慢且脆**：`timeout 60 × (max_retries 3 + 1) = 240s`，provider 抖动时整条 `/evaluate` 返回 500，
   已生成的内容一起丢。修法（`max_retries` 3→1、超时返回部分内容）尚未实施。
2. **Embedding 不是语义模型**：字符 n-gram 哈希只对字面重合敏感，同义改写检索不到。
   换真 embedding 必须重标 `MIN_SCORE`，旧基线作废。
3. **未做混合召回**：MySQL 全文/ngram + RRF 融合尚未接入。
4. **无鉴权**：接口裸奔，仅绑定 127.0.0.1，适合内网/演示，不适合公网。
5. **`sqlalchemy` 死依赖**未清理。
