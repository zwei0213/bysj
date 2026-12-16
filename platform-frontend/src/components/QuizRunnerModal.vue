<script setup>
import { ref, reactive, computed, onMounted, onUnmounted } from 'vue'
import { studentApi } from '../api/modules/student'
import { formatQuestionType, formatDifficulty, formatQuizTitle } from '../utils/labels'

const props = defineProps({
  session: { type: Object, required: true },
})

const emit = defineEmits(['close', 'submitted', 'jump-chapter'])

const selectedAnswers = reactive({ ...(props.session?.user_answers || {}) })
const submitting = ref(false)
const errorTip = ref('')
const result = ref(
  props.session?.status === 'submitted'
    ? {
        score: props.session.score ?? 0,
        total_score: props.session.total_score ?? 100,
        details: props.session.details || [],
      }
    : null
)
const remainingSec = ref(
  props.session?.remaining_seconds !== null && props.session?.remaining_seconds !== undefined
    ? Math.max(0, Number(props.session.remaining_seconds))
    : null
)
let countdownTimer = null

const countdownText = computed(() => {
  if (remainingSec.value === null) return ''
  const total = Math.max(0, remainingSec.value)
  const hrs = Math.floor(total / 3600)
  const mins = Math.floor((total % 3600) / 60)
  const secs = total % 60
  if (hrs > 0) {
    return `${String(hrs).padStart(2, '0')}:${String(mins).padStart(2, '0')}:${String(secs).padStart(2, '0')}`
  }
  return `${String(mins).padStart(2, '0')}:${String(secs).padStart(2, '0')}`
})

function stopCountdown() {
  if (countdownTimer) {
    clearInterval(countdownTimer)
    countdownTimer = null
  }
}

function requestClose() {
  if (submitting.value) return
  emit('close')
}

function onKeydown(e) {
  if (e.key === 'Escape') requestClose()
}

onMounted(() => {
  window.addEventListener('keydown', onKeydown)
  if (remainingSec.value !== null) {
    if (remainingSec.value <= 0) {
      submitPaper()
    } else {
      countdownTimer = setInterval(() => {
        if (result.value) {
          stopCountdown()
          return
        }
        if (remainingSec.value > 0) {
          remainingSec.value -= 1
        }
        if (remainingSec.value <= 0) {
          stopCountdown()
          submitPaper()
        }
      }, 1000)
    }
  }
})

onUnmounted(() => {
  stopCountdown()
  window.removeEventListener('keydown', onKeydown)
})

function toggleOption(q, key) {
  if (result.value) return
  if (q.question_type === 'multiple_choice') {
    const cur = selectedAnswers[q.id] || []
    selectedAnswers[q.id] = cur.includes(key) ? cur.filter((k) => k !== key) : [...cur, key]
  } else {
    selectedAnswers[q.id] = [key]
  }
}

async function submitPaper() {
  if (submitting.value || result.value) return
  submitting.value = true
  errorTip.value = ''
  try {
    const res = await studentApi.submitQuizAnswers(props.session.session_id, selectedAnswers)
    result.value = res
    stopCountdown()
    emit('submitted', res)
  } catch (err) {
    errorTip.value = err.message || '试卷提交失败'
    return
  } finally {
    submitting.value = false
  }
}
</script>

<template>
  <div class="modal-backdrop" @click.self="requestClose">
    <div class="popover-surface quiz-modal" role="dialog" aria-modal="true" :aria-label="formatQuizTitle(session.title)">
      <div class="section-header quiz-head">
        <div>
          <h3 class="section-title">{{ formatQuizTitle(session.title) }}</h3>
          <div class="label-text">共 {{ session.questions?.length || 0 }} 题</div>
        </div>
        <div class="quiz-head-right">
          <span
            v-if="remainingSec !== null && !result"
            class="badge"
            :class="remainingSec <= 60 ? 'badge-danger' : 'badge-warning'"
            style="font-family: var(--font-mono); margin-right: 8px;"
          >
            剩余 {{ countdownText }}
          </span>
          <button type="button" class="btn btn-sm" :disabled="submitting" @click="requestClose">关闭</button>
        </div>
      </div>

      <div v-if="errorTip" class="callout callout-danger" role="alert" style="margin-bottom: 12px;">
        <span class="callout-icon" aria-hidden="true">!</span>
        <span>{{ errorTip }}</span>
      </div>

      <div v-if="result" class="callout callout-success" style="margin-bottom: 16px;">
        <span class="callout-icon" aria-hidden="true">✓</span>
        <div>
          <strong>批改得分：{{ result.score }} / {{ result.total_score }}</strong>
        </div>
      </div>

      <div class="questions-scroll">
        <div v-for="(q, idx) in session.questions" :key="q.id" class="q-item">
          <div class="q-meta">
            <span class="label-text">
              {{ idx + 1 }}. {{ formatQuestionType(q.question_type) }}
            </span>
            <span class="badge">{{ q.knowledge_point }}</span>
            <span class="badge">{{ formatDifficulty(q.difficulty) }}</span>
          </div>

          <div class="q-stem">{{ q.stem }}</div>

          <div class="block-list">
            <div
              v-for="opt in q.options"
              :key="opt.key"
              class="block-row opt-row"
              :class="{ 'is-selected': (selectedAnswers[q.id] || []).includes(opt.key) }"
              tabindex="0"
              @click="toggleOption(q, opt.key)"
              @keydown.enter.prevent="toggleOption(q, opt.key)"
              @keydown.space.prevent="toggleOption(q, opt.key)"
            >
              <span
                class="opt-indicator"
                :class="{
                  'is-multi': q.question_type === 'multiple_choice',
                  'is-checked': (selectedAnswers[q.id] || []).includes(opt.key),
                }"
                aria-hidden="true"
              >
                <svg v-if="(selectedAnswers[q.id] || []).includes(opt.key)" viewBox="0 0 12 12"><path d="M2.5 6.2 5 8.7 9.5 3.5" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" fill="none"/></svg>
              </span>
              <strong>{{ opt.key }}.</strong>
              <span class="block-body">{{ opt.text }}</span>
            </div>
          </div>

          <div v-if="result" class="explain-wrap">
            <template v-for="det in (result.details || []).filter((d) => d.question_id === q.id)" :key="det.question_id">
              <div class="callout" :class="det.is_correct ? 'callout-success' : 'callout-danger'">
                <span class="callout-icon" aria-hidden="true">{{ det.is_correct ? '✓' : '!' }}</span>
                <div>
                  <div class="verdict">
                    {{ det.is_correct ? '回答正确' : `回答有误（作答：${(det.user_answer || []).join(',') || '未选'} · 标准答案：${(det.standard_answer || []).join(',')}）` }}
                  </div>
                  <div style="margin-top: 4px;">解析：{{ det.explanation }}</div>
                  <button
                    v-if="det.chapter_id"
                    type="button"
                    class="btn btn-sm btn-link"
                    style="margin-top: 4px; padding-left: 0;"
                    @click="emit('jump-chapter', det.chapter_id)"
                  >
                    跳转至关联章节 →
                  </button>
                </div>
              </div>
            </template>
          </div>
        </div>
      </div>

      <div class="quiz-footer">
        <button v-if="!result" type="button" class="btn btn-primary" :disabled="submitting" @click="submitPaper">
          {{ submitting ? '判分中...' : '提交并查看解析' }}
        </button>
        <button v-else type="button" class="btn btn-primary" @click="emit('close')">完成复盘</button>
      </div>
    </div>
  </div>
</template>

<style scoped>
.quiz-modal {
  width: min(708px, 100%);
  max-height: 88vh;
  display: flex;
  flex-direction: column;
}

.quiz-head {
  padding-bottom: var(--spacing-12);
  border-bottom: 1px solid var(--color-hairline);
}

.quiz-head-right {
  display: flex;
  align-items: center;
  gap: var(--spacing-8);
}

.questions-scroll {
  flex: 1;
  overflow-y: auto;
  display: flex;
  flex-direction: column;
  gap: var(--spacing-24);
  padding: var(--spacing-8) 0;
}

.q-item {
  padding-bottom: var(--spacing-16);
  border-bottom: 1px solid var(--color-hairline);
}

.q-item:last-child {
  border-bottom: none;
}

.q-meta {
  display: flex;
  align-items: center;
  gap: var(--spacing-8);
  flex-wrap: wrap;
  margin-bottom: var(--spacing-8);
}

.q-stem {
  font-weight: var(--font-weight-medium);
  margin-bottom: var(--spacing-8);
}

.opt-row {
  margin-left: 0;
  align-items: center;
  cursor: pointer;
}

/* Custom radio/checkbox indicator replacing ASCII [ ] (§8.1) */
.opt-indicator {
  width: 18px;
  height: 18px;
  border-radius: var(--radius-pills);
  border: 1.5px solid var(--neutral-300);
  background-color: var(--surface-white-page);
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
  color: #ffffff;
  transition: border-color 150ms ease, background-color 150ms ease;
}

.opt-indicator.is-multi {
  border-radius: var(--radius-sm);
}

.opt-indicator.is-checked {
  border-color: var(--brand-600);
  background-color: var(--brand-600);
}

.opt-indicator svg {
  width: 12px;
  height: 12px;
}

.explain-wrap {
  margin-top: var(--spacing-12);
}

.verdict {
  font-size: var(--text-label);
  font-weight: var(--font-weight-semibold);
}

.quiz-footer {
  padding-top: var(--spacing-12);
  border-top: 1px solid var(--color-hairline);
  display: flex;
  justify-content: flex-end;
}
</style>
