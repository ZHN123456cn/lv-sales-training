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
  // 报告生成后从 MySQL 回读的快照；null 表示没回读（例如落库失败）
  dbVerify: { type: Object, default: null },
})

const emit = defineEmits(['restart', 'back'])

/** 过滤 think 标签 */
const displayEvaluation = computed(() => {
  if (!props.evaluation) return ''
  let text = props.evaluation
  text = text.replace(/<think>[\s\S]*?<\/think>/gi, '')
  text = text.replace(/<\/?think>/gi, '')
  return text.trim()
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
        <p>教练正在分析你的表现，请稍候...</p>
      </div>

      <div v-else class="evaluation-content">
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
</style>
