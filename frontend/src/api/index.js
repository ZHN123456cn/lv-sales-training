/**
 * API 封装模块。
 * 所有请求基于 fetch，后端 API 前缀为 /api（dev 环境由 vite proxy 代理）。
 */

const BASE = '/api'

// 教练评价要跑 LLM，允许较长；其余接口 30s 足够。
// 超时主动 abort，避免后端卡住时前端无限转圈。
//
// evaluate 给 420s。后端现在有**确定性的总闸门**：llm.deadline=300s，
// 到了点就返回 504 且不写库（此前是"估出来"的最坏 240s，实际可能跑更久）。
// 前端必须比后端的闸门更耐心，否则会出现"前端已弹超时，后端仍在跑并写库"，
// 用户重试就多出一份报告。420 - 300 = 120s 余量，覆盖检索与落库的开销。
const TIMEOUT_MS = {
  '/training/evaluate': 420_000,
}
const DEFAULT_TIMEOUT_MS = 30_000

async function request(path, options = {}) {
  const controller = new AbortController()
  const timeoutMs = TIMEOUT_MS[path] ?? DEFAULT_TIMEOUT_MS
  const timer = setTimeout(() => controller.abort(), timeoutMs)
  try {
    const res = await fetch(`${BASE}${path}`, {
      headers: { 'Content-Type': 'application/json' },
      ...options,
      signal: options.signal ?? controller.signal,
    })
    if (!res.ok) {
      let detail = res.statusText
      try {
        const err = await res.json()
        detail = err.detail || err.message || detail
      } catch {
        // ignore
      }
      throw new Error(detail)
    }
    return await res.json()
  } catch (err) {
    if (err.name === 'AbortError' && !options.signal) {
      throw new Error(`请求超时（${Math.round(timeoutMs / 1000)}秒），请重试或检查后端服务`)
    }
    throw err
  } finally {
    clearTimeout(timer)
  }
}

// ----- Sessions -----
export const sessionApi = {
  // 默认从 MySQL 训练库读取（source=mysql），可传 source='file' 切回 JSON 会话
  list: (source = 'mysql') => request(`/sessions?source=${source}`),
  create: (workDir) =>
    request('/sessions', { method: 'POST', body: JSON.stringify({ work_dir: workDir }) }),
  get: (id) => request(`/sessions/${id}`),
  delete: (id) => request(`/sessions/${id}`, { method: 'DELETE' }),
  // MySQL 训练会话详情（含对话轮次 + 教练报告）
  getDb: (id) => request(`/sessions/${id}/db`),
  // 按学员姓名查历史报告
  traineeReports: (name) => request(`/sessions/trainee/${encodeURIComponent(name)}/reports`),
}

// ----- Agents -----
export const agentApi = {
  list: () => request('/agents'),
  current: () => request('/agents/current'),
  create: (name) =>
    request('/agents/create', { method: 'POST', body: JSON.stringify({ name }) }),
  switch: (id) => request(`/agents/${id}/switch`, { method: 'POST' }),
}

// ----- Tools / Skills / Config -----
export const toolsApi = {
  list: () => request('/tools'),
  skills: () => request('/skills'),
  config: () => request('/config'),
}

// ----- Training -----
export const trainingApi = {
  scenarios: () => request('/training/scenarios'),
  start: (data) =>
    request('/training/start', { method: 'POST', body: JSON.stringify(data) }),
  evaluate: (data) =>
    request('/training/evaluate', { method: 'POST', body: JSON.stringify(data) }),
  // 评价是 40–300s 的长调用，这里查真实阶段，供前端轮询展示进度
  evaluateProgress: (sessionId) =>
    request(
      '/training/evaluate/progress?session_id=' + encodeURIComponent(sessionId),
    ),
}

// ----- Knowledge (Chroma 向量检索) -----
export const knowledgeApi = {
  stats: () => request('/knowledge/stats'),
  search: (query, embedding = null, topK = 5) =>
    request('/knowledge/search', {
      method: 'POST',
      body: JSON.stringify({ query, embedding, top_k: topK }),
    }),
}

// ----- Trainees -----
export const traineeApi = {
  // 学员列表（含场次/报告数/最近得分），支持按班级与关键字筛选
  list: ({ className = '', keyword = '', limit = 200 } = {}) => {
    const qs = new URLSearchParams()
    if (className) qs.set('class_name', className)
    if (keyword) qs.set('keyword', keyword)
    qs.set('limit', String(limit))
    return request(`/trainees?${qs.toString()}`)
  },
  classes: () => request('/trainees/classes'),
}

// ----- Health -----
export const healthApi = {
  check: () => request('/health'),
}
