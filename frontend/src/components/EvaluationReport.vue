<script setup>
/**
 * 教练评价报告展示组件。
 * Props: evaluation (markdown 文本), studentName, studentId, scenarioTitle
 * Emits: restart, back
 */
import { computed } from 'vue'

const props = defineProps({
  evaluation: { type: String, default: '' },
  studentName: { type: String, default: '' },
  studentId: { type: String, default: '' },
  scenarioTitle: { type: String, default: '' },
  loading: { type: Boolean, default: false },
  // 评价进度：后端真实阶段 + 已耗时秒数（App.vue 轮询 /training/evaluate/progress）
  evalProgress: { type: Object, default: null },
  // 报告生成后从 MySQL 回读的快照；null 表示没回读（例如落库失败）
  dbVerify: { type: Object, default: null },
  // 后端 report_parser.parse_report() 的结果。null = 没解析出来或接口没回传，
  // 与"解析出来但是空"要区分开，所以不默认成 {}。
  reportStructured: { type: Object, default: null },
  // true = 这一场此前已经评过，本次返回的是同一份报告（后端未重复跑模型、
  // 未重复入库）。用户重复点"结束演练"时会走到这里。
  reused: { type: Boolean, default: false },
})

const emit = defineEmits(['restart', 'back'])

// 评价的固定阶段顺序（与后端 backend/eval_progress.py 的 STAGE_LABELS 对应）。
// 前端只按后端给的 stage 名字点亮当前项，顺序只是用来画进度条。
const stageList = [
  { key: 'loading', label: '加载对话' },
  { key: 'retrieving', label: '检索资料' },
  { key: 'writing', label: '生成报告' },
  { key: 'parsing', label: '核对分数' },
  { key: 'saving', label: '写入数据库' },
]

const stageIndex = computed(
  () => stageList.findIndex((s) => s.key === props.evalProgress?.stage),
)

/** 过滤 think 标签 */
const displayEvaluation = computed(() => {
  if (!props.evaluation) return ''
  let text = props.evaluation
  text = text.replace(/<think>[\s\S]*?<\/think>/gi, '')
  text = text.replace(/<\/?think>/gi, '')
  return text.trim()
})

/**
 * 五维分数 → 可渲染的条形数据。
 * 量纲从数据里读：报告按 10 分制写（`| 接待礼仪 | 2/10 |`），但换一版提示词
 * 就可能变成 20 分制，写死 10 会让条形直接溢出到 100% 以上。
 */
const dimensionBars = computed(() => {
  const raw = props.reportStructured?.dimension_scores
  if (!raw || typeof raw !== 'object') return []
  const entries = Object.entries(raw).filter(
    ([, v]) => typeof v === 'number' && Number.isFinite(v)
  )
  if (!entries.length) return []
  const maxSeen = Math.max(...entries.map(([, v]) => v))
  const scale = maxSeen > 10 ? Math.ceil(maxSeen) : 10
  return entries.map(([name, score]) => ({
    name,
    score,
    scale,
    pct: Math.max(2, Math.min(100, Math.round((score / scale) * 100))),
  }))
})

const dimensionSum = computed(() =>
  dimensionBars.value.reduce((s, d) => s + d.score, 0)
)

/** 待改进条目：报告正文里已经写了，这里只取标题做速览 */
const weaknessTitles = computed(() => {
  const list = props.reportStructured?.weaknesses
  return Array.isArray(list) ? list.slice(0, 5) : []
})
</script>

<template>
  <div class="form-stage">
    <div class="form-card form-card-wide evaluation-card">
      <div class="form-icon">📋</div>
      <h2 class="form-title">演练评估报告</h2>
      <p class="form-desc">
        学员：{{ studentName }}（{{ studentId }}） | 场景：{{ scenarioTitle }}
      </p>

      <div v-if="loading" class="evaluation-loading">
        <div class="typing-indicator">
          <span></span><span></span><span></span>
        </div>
        <p v-if="evalProgress">
          {{ evalProgress.label }}
          <span class="eval-elapsed">· 已用 {{ Math.floor(evalProgress.elapsed || 0) }} 秒</span>
        </p>
        <p v-else>教练正在分析你的表现，请稍候...</p>

        <!-- 阶段条：让"在算"和"卡死"能被区分开 -->
        <ol v-if="evalProgress" class="eval-stages">
          <li
            v-for="s in stageList"
            :key="s.key"
            :class="{
              'is-active': s.key === evalProgress.stage,
              'is-done': stageIndex > s.index,
            }"
          >
            {{ s.label }}
          </li>
        </ol>
      </div>

      <div v-else class="evaluation-content">
        <div v-if="reused" class="reused-note">
          ℹ️ 本场演练此前已生成过报告，这里显示的是同一份报告（未重复生成、未重复入库）。
        </div>

        <!-- 五维分数：结构化数据，不再让人从正文里自己找 -->
        <div v-if="dimensionBars.length" class="dim-panel">
          <div class="dim-head">
            <span>五维得分</span>
            <span class="dim-total">{{ dimensionSum }} / {{ dimensionBars[0].scale * dimensionBars.length }}</span>
          </div>
          <div v-for="d in dimensionBars" :key="d.name" class="dim-row">
            <span class="dim-name">{{ d.name }}</span>
            <div class="dim-track"><i class="dim-fill" :style="{ width: d.pct + '%' }"></i></div>
            <span class="dim-score">{{ d.score }}<em>/{{ d.scale }}</em></span>
          </div>
          <p class="dim-note">分数由报告正文解析得出，与数据库记录同源。</p>
        </div>

        <!-- 待改进速览：点不出正文时这一屏也能用 -->
        <div v-else-if="weaknessTitles.length" class="dim-panel dim-panel-plain">
          <div class="dim-head">
            <span>待改进项</span>
          </div>
          <ul class="weak-list">
            <li v-for="(w, i) in weaknessTitles" :key="i">{{ w.problem || w.title }}</li>
          </ul>
        </div>

        <!-- 简单的 markdown 渲染：保留换行 -->
        <div class="markdown-body">{{ displayEvaluation }}</div>

        <!-- 回读证据：这段数据来自数据库，不是前端本地 state -->
        <div v-if="dbVerify" class="db-verify">
          <template v-if="dbVerify.error">
            ⚠️ 数据库回读失败：{{ dbVerify.error }}（报告已展示，但未核对入库）
          </template>
          <template v-else>
            ✅ 已从数据库回读 · 会话 #{{ dbVerify.sessionId }} ·
            {{ dbVerify.traineeName }}<span v-if="dbVerify.studentId">（{{ dbVerify.studentId }}）</span>
            <span v-if="dbVerify.className"> · {{ dbVerify.className }}</span>
            · 对话 {{ dbVerify.turns }} 轮 · 报告 {{ dbVerify.reports }} 份<span
              v-if="dbVerify.latestScore !== null"
            > · 最新总分 {{ dbVerify.latestScore }}</span>
          </template>
        </div>
      </div>

      <div class="form-actions">
        <button class="btn-secondary" @click="emit('back')">查看对话</button>
        <button class="btn-primary" @click="emit('restart')">重新开始培训</button>
      </div>
    </div>
  </div>
</template>

<style scoped>
.evaluation-card {
  max-width: 760px;
}
.evaluation-loading {
  text-align: center;
  padding: 40px 0;
  color: var(--text-secondary);
}
.evaluation-loading p {
  margin-top: 16px;
  font-size: 14px;
}
.eval-elapsed {
  color: var(--text-tertiary, #8b8b8b);
  margin-left: 6px;
  font-variant-numeric: tabular-nums;
}
.eval-stages {
  display: flex;
  justify-content: center;
  flex-wrap: wrap;
  gap: 8px;
  list-style: none;
  margin: 20px auto 0;
  padding: 0;
  max-width: 520px;
}
.eval-stages li {
  font-size: 12px;
  padding: 4px 10px;
  border-radius: 999px;
  border: 1px solid var(--border-color, #e3e3e3);
  color: var(--text-tertiary, #8b8b8b);
  background: transparent;
}
.eval-stages li.is-done {
  color: #4a7c59;
  border-color: #bcd8c4;
  background: #f2f8f4;
}
.eval-stages li.is-active {
  color: #ffffff;
  border-color: var(--accent, #b8956a);
  background: var(--accent, #b8956a);
}
.dim-panel {
  margin-bottom: 16px;
  padding: 18px 20px;
  background: var(--bg-tertiary);
  border-radius: var(--radius-sm);
  border-left: 3px solid var(--accent, #b8956a);
  text-align: left;
}
.dim-head {
  display: flex;
  justify-content: space-between;
  align-items: baseline;
  font-size: 13px;
  font-weight: 600;
  letter-spacing: 0.04em;
  color: var(--text-secondary);
  margin-bottom: 12px;
}
.dim-total {
  font-variant-numeric: tabular-nums;
  color: var(--accent, #b8956a);
}
.dim-row {
  display: grid;
  grid-template-columns: 72px 1fr 54px;
  align-items: center;
  gap: 10px;
  margin-bottom: 8px;
  font-size: 13px;
}
.dim-name {
  color: var(--text-secondary);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.dim-track {
  height: 6px;
  border-radius: 3px;
  background: rgba(128, 128, 128, 0.22);
  overflow: hidden;
}
.dim-fill {
  display: block;
  height: 100%;
  border-radius: 3px;
  background: linear-gradient(90deg, var(--accent, #b8956a), #d9bd93);
  transition: width 0.4s ease;
}
.dim-score {
  text-align: right;
  font-variant-numeric: tabular-nums;
  color: var(--text-primary, inherit);
  font-weight: 600;
}
.dim-score em {
  font-style: normal;
  font-weight: 400;
  font-size: 11px;
  color: var(--text-secondary);
}
.dim-note {
  margin: 10px 0 0;
  font-size: 11px;
  color: var(--text-secondary);
  opacity: 0.8;
}
.weak-list {
  margin: 0;
  padding-left: 18px;
  font-size: 13px;
  line-height: 1.9;
  color: var(--text-secondary);
  text-align: left;
}
.markdown-body {
  white-space: pre-wrap;
  line-height: 1.8;
  font-size: 15px;
  text-align: left;
  padding: 24px;
  background: var(--bg-tertiary);
  border-radius: var(--radius-sm);
  max-height: 60vh;
  overflow-y: auto;
}
.db-verify {
  margin-top: 12px;
  padding: 10px 14px;
  font-size: 13px;
  line-height: 1.6;
  text-align: left;
  color: var(--text-secondary);
  background: var(--bg-tertiary);
  border-left: 3px solid var(--accent, #b8956a);
  border-radius: var(--radius-sm);
}

.reused-note {
  margin-bottom: 12px;
  padding: 8px 12px;
  font-size: 13px;
  line-height: 1.6;
  text-align: left;
  color: var(--text-secondary);
  background: var(--bg-tertiary);
  border-left: 3px solid var(--accent, #b8956a);
  border-radius: var(--radius-sm);
}
</style>
