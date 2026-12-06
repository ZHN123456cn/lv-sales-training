<script setup>
/**
 * 学员记录：按班级/关键字查学员，看每个人练了几场、最近得分多少。
 *
 * 为什么需要这一页：
 *   优化前没有学员列表接口——GET /api/trainees 返回的是 SPA 的 index.html，
 *   想查某个学员的历史只能逐个姓名调 /sessions/trainee/{name}/reports。
 *   培训管理员连"一共多少人、哪个班、谁没练过"都看不到。
 *
 * 数据全部来自后端聚合（backend/database.list_trainees），前端不做二次统计。
 */
import { ref, computed, onMounted } from 'vue'
import { traineeApi, sessionApi } from '../api'

const emit = defineEmits(['back'])

const trainees = ref([])
const classes = ref([])
const loading = ref(false)
const error = ref('')
const keyword = ref('')
const className = ref('')

// 展开的学员 + 其报告列表
const expandedName = ref('')
const reports = ref([])
const reportsLoading = ref(false)
const reportsError = ref('')
const openReportId = ref(null)

const totalCount = computed(() => trainees.value.length)
const practicedCount = computed(
  () => trainees.value.filter((t) => Number(t.session_count) > 0).length,
)

async function load() {
  loading.value = true
  error.value = ''
  try {
    const data = await traineeApi.list({
      className: className.value,
      keyword: keyword.value.trim(),
    })
    trainees.value = data.trainees || []
  } catch (e) {
    error.value = e.message
  } finally {
    loading.value = false
  }
}

async function loadClasses() {
  try {
    const data = await traineeApi.classes()
    classes.value = data.classes || []
  } catch (e) {
    // 班级筛选只是辅助，失败不影响列表本身
    console.warn('加载班级失败', e)
  }
}

async function toggle(name) {
  if (expandedName.value === name) {
    expandedName.value = ''
    reports.value = []
    openReportId.value = null
    return
  }
  expandedName.value = name
  reports.value = []
  openReportId.value = null
  reportsError.value = ''
  reportsLoading.value = true
  try {
    const data = await sessionApi.traineeReports(name)
    reports.value = data.reports || []
  } catch (e) {
    reportsError.value = e.message
  } finally {
    reportsLoading.value = false
  }
}

function toggleReport(id) {
  openReportId.value = openReportId.value === id ? null : id
}

function fmtTime(value) {
  if (!value) return '—'
  return String(value).replace('T', ' ').slice(0, 16)
}

function scoreText(row) {
  if (row.latest_score === null || row.latest_score === undefined) return '—'
  return Number(row.latest_score).toFixed(1)
}

onMounted(() => {
  loadClasses()
  load()
})
</script>

<template>
  <div class="form-stage trainee-stage">
    <div class="form-card form-card-wide trainee-card">
      <div class="trainee-head">
        <div>
          <h2 class="form-title">学员记录</h2>
          <p class="form-desc">
            共 {{ totalCount }} 人 · 已开练 {{ practicedCount }} 人
          </p>
        </div>
        <button class="btn-secondary" type="button" @click="emit('back')">返回</button>
      </div>

      <div class="trainee-filters">
        <input
          v-model="keyword"
          class="form-input"
          type="search"
          placeholder="搜姓名或学号"
          @keyup.enter="load"
        />
        <select v-model="className" class="form-input" @change="load">
          <option value="">全部班级</option>
          <option v-for="c in classes" :key="c.class_name" :value="c.class_name">
            {{ c.class_name || '未分班' }}（{{ c.trainee_count }}）
          </option>
        </select>
        <button class="btn-secondary" type="button" :disabled="loading" @click="load">
          {{ loading ? '查询中…' : '查询' }}
        </button>
      </div>

      <div v-if="error" class="error-banner">{{ error }}</div>

      <div v-else-if="loading" class="trainee-empty">加载中…</div>

      <div v-else-if="!trainees.length" class="trainee-empty">没有匹配的学员</div>

      <table v-else class="trainee-table">
        <thead>
          <tr>
            <th>姓名</th>
            <th>学号</th>
            <th>班级</th>
            <th class="num">场次</th>
            <th class="num">报告</th>
            <th class="num">最近得分</th>
            <th>最近练习</th>
          </tr>
        </thead>
        <tbody>
          <template v-for="t in trainees" :key="t.trainee_id">
            <tr
              class="trainee-row"
              :class="{ 'is-open': expandedName === t.name }"
              @click="toggle(t.name)"
            >
              <td class="strong">{{ t.name }}</td>
              <td class="mono">{{ t.student_id || '—' }}</td>
              <td>
                <span v-if="t.class_name">{{ t.class_name }}</span>
                <span v-else class="muted">未分班</span>
              </td>
              <td class="num">{{ t.session_count }}</td>
              <td class="num">{{ t.report_count }}</td>
              <td class="num">
                <span :class="{ muted: scoreText(t) === '—' }">{{ scoreText(t) }}</span>
              </td>
              <td class="muted">{{ fmtTime(t.last_started_at) }}</td>
            </tr>
            <tr v-if="expandedName === t.name" class="trainee-detail">
              <td colspan="7">
                <div v-if="reportsLoading" class="muted">读取报告…</div>
                <div v-else-if="reportsError" class="error-banner">{{ reportsError }}</div>
                <div v-else-if="!reports.length" class="muted">这位学员还没有教练报告</div>
                <ul v-else class="report-list">
                  <li v-for="r in reports" :key="r.report_id" class="report-item">
                    <button
                      type="button"
                      class="report-head"
                      @click.stop="toggleReport(r.report_id)"
                    >
                      <span class="mono">#{{ r.report_id }}</span>
                      <span>{{ r.scenario_id }}</span>
                      <span class="num">
                        {{ r.total_score === null ? '—' : Number(r.total_score).toFixed(1) }} 分
                      </span>
                      <span class="muted">{{ fmtTime(r.created_at) }}</span>
                    </button>
                    <div v-if="openReportId === r.report_id" class="report-body">
                      {{ r.markdown_report || '（这份报告没有正文）' }}
                    </div>
                  </li>
                </ul>
              </td>
            </tr>
          </template>
        </tbody>
      </table>
    </div>
  </div>
</template>

<style scoped>
.trainee-card {
  max-width: 920px;
  text-align: left;
}
.trainee-head {
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  gap: 16px;
  margin-bottom: 16px;
}
.trainee-filters {
  display: grid;
  grid-template-columns: 1fr 200px auto;
  gap: 10px;
  margin-bottom: 16px;
}
.trainee-empty {
  padding: 32px 0;
  text-align: center;
  color: var(--text-secondary);
  font-size: 14px;
}
.trainee-table {
  width: 100%;
  border-collapse: collapse;
  font-size: 13px;
}
.trainee-table th {
  text-align: left;
  font-weight: 600;
  font-size: 12px;
  letter-spacing: 0.04em;
  color: var(--text-secondary);
  padding: 8px 10px;
  border-bottom: 1px solid var(--border-color);
  white-space: nowrap;
}
.trainee-table td {
  padding: 9px 10px;
  border-bottom: 1px solid var(--border-color);
  vertical-align: middle;
}
.trainee-table .num {
  text-align: right;
  font-variant-numeric: tabular-nums;
}
.trainee-table .strong {
  font-weight: 600;
}
.trainee-table .mono {
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 12px;
  color: var(--text-secondary);
}
.trainee-table .muted {
  color: var(--text-tertiary);
}
.trainee-row {
  cursor: pointer;
  transition: background var(--transition);
}
.trainee-row:hover {
  background: var(--bg-tertiary);
}
.trainee-row.is-open {
  background: var(--accent-light);
}
.trainee-detail td {
  background: var(--bg-tertiary);
  padding: 12px 14px;
}
.report-list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.report-head {
  width: 100%;
  display: grid;
  grid-template-columns: 64px 1fr 90px 150px;
  gap: 10px;
  align-items: center;
  text-align: left;
  padding: 8px 10px;
  background: var(--bg-secondary);
  border: 1px solid var(--border-color);
  border-radius: var(--radius-sm);
  font-size: 13px;
  color: var(--text-primary);
}
.report-head:hover {
  border-color: var(--accent);
}
.report-head .mono {
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 12px;
  color: var(--text-secondary);
}
.report-head .num {
  text-align: right;
  font-variant-numeric: tabular-nums;
  font-weight: 600;
}
.report-head .muted {
  color: var(--text-tertiary);
  text-align: right;
}
.report-body {
  margin-top: 6px;
  padding: 14px 16px;
  background: var(--bg-secondary);
  border: 1px solid var(--border-color);
  border-radius: var(--radius-sm);
  white-space: pre-wrap;
  line-height: 1.75;
  font-size: 13px;
  max-height: 44vh;
  overflow-y: auto;
}
@media (max-width: 720px) {
  .trainee-filters {
    grid-template-columns: 1fr;
  }
  .trainee-table th:nth-child(2),
  .trainee-table td:nth-child(2),
  .trainee-table th:nth-child(7),
  .trainee-table td:nth-child(7) {
    display: none;
  }
  .report-head {
    grid-template-columns: 56px 1fr 76px;
  }
  .report-head .muted {
    display: none;
  }
}
</style>
