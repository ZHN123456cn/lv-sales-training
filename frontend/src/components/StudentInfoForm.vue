<script setup>
/**
 * 学生信息表单：输入姓名、学号和班级（三项必填）。
 * Emits: submit({ name, id, className }), back
 */
import { ref } from 'vue'

const emit = defineEmits(['submit', 'back'])
const name = ref('')
const studentId = ref('')
// 必填。此前这一项是选填，结果 sales_trainees.class_name 有 37/45 是 NULL，
// 按班级统计直接失真。存量 NULL 由 backend/scripts/backfill_class_name.py 处理，
// 这里只负责不再产生新的 NULL。
const className = ref('')

function handleSubmit() {
  if (!name.value.trim() || !studentId.value.trim() || !className.value.trim()) return
  emit('submit', {
    name: name.value.trim(),
    id: studentId.value.trim(),
    className: className.value.trim(),
  })
}
</script>

<template>
  <div class="form-stage">
    <div class="form-card">
      <div class="form-icon">👨‍🎓</div>
      <h2 class="form-title">学员信息</h2>
      <p class="form-desc">请填写你的基本信息，用于培训记录和教练评价。</p>

      <div class="form-group">
        <label class="form-label">姓名</label>
        <input
          v-model="name"
          type="text"
          class="form-input"
          placeholder="请输入你的姓名"
          @keyup.enter="handleSubmit"
        />
      </div>

      <div class="form-group">
        <label class="form-label">学号</label>
        <input
          v-model="studentId"
          type="text"
          class="form-input"
          placeholder="请输入你的学号"
          @keyup.enter="handleSubmit"
        />
      </div>

      <div class="form-group">
        <label class="form-label">班级</label>
        <input
          v-model="className"
          type="text"
          class="form-input"
          placeholder="例如 2026 销售 3 班"
          @keyup.enter="handleSubmit"
        />
      </div>

      <div class="form-actions">
        <button class="btn-secondary" @click="emit('back')">返回</button>
        <button
          class="btn-primary"
          :disabled="!name.trim() || !studentId.trim() || !className.trim()"
          @click="handleSubmit"
        >
          下一步：选择场景 →
        </button>
      </div>
    </div>
  </div>
</template>
