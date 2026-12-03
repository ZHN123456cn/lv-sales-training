<script setup>
/**
 * LV 销售培训系统 - 主组件。
 *
 * 培训流程：
 *   welcome → student_info → scenario_select → practicing → evaluation
 *
 * 核心机制：
 *   - practicing 阶段使用 customer Agent 模拟客户
 *   - 结束演练时切换到 coach Agent 生成评价
 */
import { ref, reactive, onMounted, onUnmounted, nextTick, computed } from 'vue'
import StudentInfoForm from './components/StudentInfoForm.vue'
import ScenarioPicker from './components/ScenarioPicker.vue'
import DemoHome from './components/DemoHome.vue'
import EvaluationReport from './components/EvaluationReport.vue'
import ChatMessage from './components/ChatMessage.vue'
import ChatInput from './components/ChatInput.vue'
import { trainingApi, healthApi, sessionApi } from './api'
import { streamChat } from './api/sse'

// ----- 流程阶段 -----
const stage = ref('welcome')  // welcome | student_info | scenario_select | practicing | evaluation
const connected = ref(false)

// ----- 培训数据 -----
const studentInfo = ref({ name: '', id: '' })
const scenarios = ref([])
const currentScenario = ref(null)
const sessionId = ref(null)
const dbSessionId = ref(null)  // MySQL 训练会话 ID（与 JSON session 双写关联）
const dbStatus = ref({ mysql: 'unknown', knowledge: null })

// ----- 对话 -----
const messages = reactive([])
const isStreaming = ref(false)
let abortController = null
const messagesContainer = ref(null)

// ----- 评价 -----
const evaluation = ref('')
const evaluationLoading = ref(false)
// 报告生成后从 MySQL 回读的快照。界面上的姓名/学号是本地 state 回显，
// 只有回读才能证明"这份报告真的进了库"，而不是前端自己拼给你看的。
const dbVerify = ref(null)
// 报告的解析结果（五维分数 + 亮点/待改进/引用原句/示范话术/总结）。
// 由后端 report_parser 从 markdown 里解出来，这里只负责展示，不自己再解析一遍：
// 两处解析必然出现两种口径，学员看到的分数和库里存的分数就会对不上。
const reportStructured = ref(null)

// ----- 错误 -----
const error = ref(null)

// ----- 初始化 -----
onMounted(async () => {
  // 先尝试加载场景（即使健康检查短暂失败也不阻塞）
  await loadScenarios()
  // 定期检查连接状态
  await checkHealth()
  // 每 5 秒重连一次（如果断连）
  // 30s 足够发现服务掉线；5s 会让前端高频踩后端健康检查，
    // 而健康检查一度每次都加载 Chroma 的 HNSW 索引（崩溃风险源）。
    healthCheckInterval = setInterval(checkHealth, 30000)
})

onUnmounted(() => {
  if (healthCheckInterval) clearInterval(healthCheckInterval)
})

let healthCheckInterval = null

async function checkHealth() {
  try {
    const data = await healthApi.check()
    connected.value = true
    dbStatus.value = {
      mysql: data.mysql || 'unknown',
      knowledge: data.knowledge?.count ?? null,
    }
    if (error.value && error.value.includes('连接')) error.value = null
  } catch {
    connected.value = false
    if (!error.value) error.value = '无法连接后端服务，请确认 FastAPI 已启动'
  }
}

async function loadScenarios() {
  try {
    const data = await trainingApi.scenarios()
    scenarios.value = data.scenarios || []
  } catch (e) {
    console.error('加载场景失败', e)
  }
}

// ----- 阶段流转 -----
function goStudentInfo() {
  error.value = null
  stage.value = 'student_info'
}

function goScenarioSelect(info) {
  studentInfo.value = info
  stage.value = 'scenario_select'
}

async function startScenario(scenarioId) {
  error.value = null
  const scenario = scenarios.value.find((s) => s.id === scenarioId)
  currentScenario.value = scenario

  try {
    const data = await trainingApi.start({
      student_name: studentInfo.value.name,
      student_id: studentInfo.value.id,
      scenario_id: scenarioId,
    })
    sessionId.value = data.session_id
    dbSessionId.value = data.db_session_id || null
    if (data.db_warning) console.warn('训练会话落库失败:', data.db_warning)
    // 客户开场消息
    messages.splice(0, messages.length)
    messages.push({
      role: 'assistant',
      content: data.opening_message,
      tools: [],
    })
    stage.value = 'practicing'
    await scrollToBottom()
  } catch (e) {
    error.value = e.message
  }
}

// ----- 对话（与客户 Agent）-----
// 注意：<think> 剥离已在后端 reasoning.py 完成（增量过滤 + flush），
// 前端不得再做一遍——旧版 createStreamFilter 因流结束未 flush 残留 buffer，
// 导致客户话末尾丢字、[[END_TRAINING]] 被切断检测不到。现已移除。
// END_TRAINING 判定统一由后端在完整文本上完成，通过 done 事件的
// purchase_detected 标志下发。
async function sendMessage(text) {
  if (isStreaming.value) return
  error.value = null

  // 销售顾问消息
  messages.push({ role: 'user', content: text, tools: [] })

  // 客户回复占位
  const customerMsg = reactive({
    role: 'assistant',
    content: '',
    tools: [],
    isStreaming: true,
  })
  messages.push(customerMsg)
  await scrollToBottom()

  isStreaming.value = true
  abortController = new AbortController()

  await streamChat({
    message: text,
    sessionId: sessionId.value,
    signal: abortController.signal,
    onToken: (content) => {
      // token 已由后端剥掉思考块，直接追加；不再做前端二次过滤（会吞尾字）
      if (content) {
        customerMsg.content += content
        scrollToBottom()
      }
    },
    onToolCall: (tool) => {
      customerMsg.tools.push({
        name: tool.name,
        arguments: tool.arguments,
        result: undefined,
        truncated: false,
      })
      scrollToBottom()
    },
    onToolResult: (result) => {
      const last = customerMsg.tools[customerMsg.tools.length - 1]
      if (last && last.name === result.name && last.result === undefined) {
        last.result = result.result
        last.truncated = result.truncated
      }
      scrollToBottom()
    },
    onDone: (data) => {
      customerMsg.isStreaming = false
      if (data.session_id) sessionId.value = data.session_id
      // 后端落库失败必须让用户看见，不能再静默丢数据
      if (data.db_warning) {
        error.value = data.db_warning
      }
      // 成交判定由后端在完整文本上完成（含 [[END_TRAINING]] 标记与购买话术兜底），
      // 前端只消费结果，不再逐 token 检测（避免跨 token 切断）。
      if (data.purchase_detected) {
        // 延迟一点让用户读完客户的成交话，再进入教练评价
        setTimeout(() => {
          endPractice()
        }, 1200)
      }
    },
    onError: (msg) => {
      customerMsg.isStreaming = false
      if (!customerMsg.content) {
        customerMsg.content = '⚠️ ' + msg
      } else {
        error.value = msg
      }
    },
  })

  isStreaming.value = false
  abortController = null
}

function stopGeneration() {
  if (abortController) abortController.abort()
}

// ----- 结束演练 + 教练评价 -----
async function endPractice() {
  if (isStreaming.value) return
  if (!sessionId.value) return

  evaluationLoading.value = true
  evaluation.value = ''
  reportStructured.value = null
  stage.value = 'evaluation'

  try {
    const data = await trainingApi.evaluate({
      session_id: sessionId.value,
      student_name: studentInfo.value.name,
      student_id: studentInfo.value.id,
      scenario_id: currentScenario.value.id,
    })
    evaluation.value = data.evaluation
    reportStructured.value = data.report_structured || null
    if (data.db_warning) console.warn('教练报告落库失败:', data.db_warning)
    if (data.db_report_id) console.info('报告已落库 ID:', data.db_report_id)

    // 回读数据库核对：报告是否真写入、轮次是否完整。
    // 回读失败不影响报告展示——报告已经拿到了，这里只是取证。
    dbVerify.value = null
    if (dbSessionId.value) {
      try {
        const snap = await sessionApi.getDb(dbSessionId.value)
        const s = snap.session || {}
        dbVerify.value = {
          sessionId: s.session_id,
          traineeName: s.trainee_name,
          studentId: s.student_id,
          turns: (snap.turns || []).length,
          reports: (snap.reports || []).length,
          latestScore: snap.reports?.[0]?.total_score ?? null,
        }
      } catch (e) {
        console.warn('数据库回读失败:', e.message)
        dbVerify.value = { error: e.message }
      }
    }
  } catch (e) {
    error.value = e.message
    evaluation.value = '⚠️ ' + e.message
  } finally {
    evaluationLoading.value = false
  }
}

// ----- 重新开始 -----
function restartTraining() {
  messages.splice(0, messages.length)
  sessionId.value = null
  dbSessionId.value = null
  currentScenario.value = null
  evaluation.value = ''
  dbVerify.value = null
  reportStructured.value = null
  error.value = null
  stage.value = 'welcome'
}

async function scrollToBottom() {
  await nextTick()
  const el = messagesContainer.value
  if (el) el.scrollTop = el.scrollHeight
}

// ----- 计算属性 -----
const headerTitle = computed(() => {
  if (stage.value === 'practicing' && currentScenario.value) {
    return `${currentScenario.value.icon} ${currentScenario.value.title}`
  }
  return 'LV 销售培训模拟'
})
</script>

<template>
  <div class="app-layout">
    <main class="chat-main">
      <!-- ===== 顶部栏 ===== -->
      <header class="chat-header">
        <div>
          <div class="chat-header-title">{{ headerTitle }}</div>
          <div v-if="stage === 'practicing'" class="chat-header-info">
            学员：{{ studentInfo.name }}（{{ studentInfo.id }}） · 与客户对话中
          </div>
          <div v-else class="chat-header-info">
            LV 销售培训模拟系统
          </div>
        </div>
        <div style="display: flex; align-items: center; gap: 12px;">
          <button
            v-if="stage === 'practicing'"
            class="restart-btn"
            @click="endPractice"
            :disabled="isStreaming"
            title="结束演练并获取教练评价"
          >
            <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
              <rect x="6" y="6" width="12" height="12" rx="2" />
            </svg>
            结束演练
          </button>
          <div
            class="status-badge"
            :title="`MySQL: ${dbStatus.mysql} · 知识库: ${dbStatus.knowledge ?? 'N/A'} 条切片`"
          >
            <span class="status-dot" :class="{ active: connected }"></span>
            {{ connected ? '已连接' : '未连接' }}
            <span v-if="dbStatus.knowledge !== null" style="opacity:.7; margin-left:4px;">
              · {{ dbStatus.knowledge }} 条知识
            </span>
          </div>
        </div>
      </header>

      <!-- ===== 错误提示 ===== -->
      <div v-if="error" class="error-banner" style="margin: 16px 24px 0;">
        {{ error }}
        <button style="margin-left: 8px; color: var(--error); text-decoration: underline;" @click="error = null">关闭</button>
      </div>

      <!-- ===== Welcome 阶段 ===== -->
      <DemoHome v-if="stage === 'welcome'" @start="goStudentInfo" />

      <!-- ===== 学生信息阶段 ===== -->
      <StudentInfoForm
        v-else-if="stage === 'student_info'"
        @submit="goScenarioSelect"
        @back="stage = 'welcome'"
      />

      <!-- ===== 场景选择阶段 ===== -->
      <ScenarioPicker
        v-else-if="stage === 'scenario_select'"
        :scenarios="scenarios"
        @select="startScenario"
        @back="stage = 'student_info'"
      />

      <!-- ===== 演练对话阶段 ===== -->
      <template v-else-if="stage === 'practicing'">
        <div class="messages-container" ref="messagesContainer">
          <div class="messages-inner">
            <ChatMessage
              v-for="(msg, idx) in messages"
              :key="idx"
              :message="msg"
              :is-customer-mode="true"
            />
          </div>
        </div>

        <ChatInput
          :disabled="isStreaming"
          placeholder="输入你对客户说的话..."
          @send="sendMessage"
          @stop="stopGeneration"
        />
      </template>

      <!-- ===== 评价报告阶段 ===== -->
      <EvaluationReport
        v-else-if="stage === 'evaluation'"
        :evaluation="evaluation"
        :student-name="studentInfo.name"
        :student-id="studentInfo.id"
        :scenario-title="currentScenario?.title || ''"
        :loading="evaluationLoading"
        :db-verify="dbVerify"
        :report-structured="reportStructured"
        @restart="restartTraining"
        @back="stage = 'practicing'"
      />
    </main>
  </div>
</template>

<style scoped>
.message {
  margin-bottom: 24px;
  display: flex;
  gap: 12px;
}
.message-avatar {
  width: 36px;
  height: 36px;
  border-radius: 50%;
  flex-shrink: 0;
  display: flex;
  align-items: center;
  justify-content: center;
  font-size: 15px;
  font-weight: 600;
}
.message.user .message-avatar {
  background: var(--accent);
  color: white;
}
.message.assistant .message-avatar {
  background: #e3f2fd;
  color: #1976d2;
}
.message-content {
  flex: 1;
  min-width: 0;
}
.message-role {
  font-size: 13px;
  font-weight: 600;
  margin-bottom: 6px;
  color: var(--text-secondary);
}
</style>
