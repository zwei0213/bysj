<script setup>
import { ref, computed, watch } from 'vue'
import { adminApi } from '../../../api/modules/admin'
import { formatSampleType, formatSourceReason, formatLocalDateTime } from '../../../utils/labels'
import PaginationBar from '../../../components/PaginationBar.vue'
import { usePagination } from '../../../composables/usePagination'

const props = defineProps({
  samples: { type: Array, required: true },
  courses: { type: Array, default: () => [] },
})
const emit = defineEmits(['notify', 'refresh'])

// 1. 按比例随机抽检真实生成记录
const drawForm = ref({
  sample_type: 'all',
  ratio_pct: 20,
  course_id: '',
})
const drawingSamples = ref(false)
const drawnRecords = ref([])

// 2. 问题样本队列筛选、折叠展开与编辑态
const localSamples = ref([])
const activeTab = ref('pending') // pending | resolved | blocked | all
const filterCourseId = ref('')
const filterType = ref('all')
const filterReason = ref('')
const expandedIds = ref(new Set())
const editingId = ref('')
const showManualModal = ref(false)

// 3. 手工登记纠偏样本（弹窗）
const spotCheck = ref({
  course_id: '',
  sample_type: 'tutor_reply',
  input_text: '',
  model_output: '',
  corrected_output: '',
  admin_note: '',
})

const courseTitleMap = computed(() => {
  const m = {}
  for (const c of props.courses || []) m[c.id] = c.title
  return m
})

const EXTRA_REASON_LABELS = {
  spot_check: '管理员抽检',
  downvote: '学生点踩',
  report: '学生举报',
  reported: '学生举报',
  low_confidence: '低置信度捕获',
}

const SAMPLE_STATUS_LABELS = {
  pending: '待复核',
  pending_review: '待复核',
  corrected: '已修正生效',
  synced_eval: '已修正生效',
  blocked: '已合规屏蔽',
}

function displaySourceReason(val) {
  if (!val) return '人工抽检'
  return EXTRA_REASON_LABELS[val] || formatSourceReason(val)
}

function displaySampleStatus(status) {
  return SAMPLE_STATUS_LABELS[status] || '待复核'
}

function normalizeSampleBucket(status) {
  if (status === 'corrected' || status === 'synced_eval') return 'resolved'
  if (status === 'blocked') return 'blocked'
  return 'pending'
}

function formatShortTime(iso) {
  return formatLocalDateTime(iso)
}

watch(
  () => props.samples,
  (list) => {
    localSamples.value = (list || []).map((s) => ({
      ...s,
      _corrected: s.corrected_output ?? s.expected_correction ?? '',
      _note: s.admin_note ?? '',
    }))
  },
  { immediate: true }
)

const tabCounts = computed(() => {
  const c = { pending: 0, resolved: 0, blocked: 0, all: localSamples.value.length }
  for (const s of localSamples.value) {
    c[normalizeSampleBucket(s.status)] += 1
  }
  return c
})

const filteredSamples = computed(() => {
  return localSamples.value.filter((s) => {
    if (activeTab.value !== 'all' && normalizeSampleBucket(s.status) !== activeTab.value) return false
    if (filterCourseId.value && s.course_id !== filterCourseId.value) return false
    if (filterType.value !== 'all' && s.sample_type !== filterType.value) return false
    if (filterReason.value && s.source_reason !== filterReason.value) return false
    return true
  })
})

function toggleExpand(id) {
  const next = new Set(expandedIds.value)
  if (next.has(id)) next.delete(id)
  else next.add(id)
  expandedIds.value = next
}

function startEdit(s) {
  editingId.value = editingId.value === s.id ? '' : s.id
}

async function handleDrawSpotCheck() {
  if (drawingSamples.value) return
  drawingSamples.value = true
  try {
    const ratio = Math.max(1, Math.min(100, Number(drawForm.value.ratio_pct) || 20))
    const res = await adminApi.drawSpotCheckSamples({
      sample_type: drawForm.value.sample_type || 'all',
      sample_ratio_pct: ratio,
      max_count: 10,
      course_id: drawForm.value.course_id || null,
    })
    const items = res?.items || (Array.isArray(res) ? res : [])
    drawnRecords.value = items.map((r, i) => ({
      ...r,
      _uid: r.candidate_id || r.id || `draw_${i}_${Date.now()}`,
      _flagged: false,
      _flagNote: '',
    }))
    emit('notify', `随机抽检完成：从候选池（共 ${res?.total_pool_size ?? items.length} 条）抽取 ${drawnRecords.value.length} 条记录。`)
  } catch (err) {
    emit('notify', `抽检拉取失败：${err.message}`)
  } finally {
    drawingSamples.value = false
  }
}

async function flagDrawnItemAsSample(rec) {
  try {
    await adminApi.createSpotCheckSample({
      course_id: rec.course_id || drawForm.value.course_id || props.courses?.[0]?.id || 'global',
      sample_type: rec.sample_type || 'tutor_reply',
      message_id: rec.message_id || null,
      input_text: rec.input_text || rec.question || rec.title || '抽检内容',
      model_output: rec.model_output || rec.content || rec.summary || '',
      admin_note: rec._flagNote?.trim() || '随机抽检标记为待复核样本',
    })
    rec._flagged = true
    activeTab.value = 'pending'
    emit('notify', '已将该抽检记录移入「待复核」问题样本队列。')
    emit('refresh')
  } catch (err) {
    emit('notify', `标记样本失败：${err.message}`)
  }
}

async function submitManualSpotCheck() {
  if (!spotCheck.value.input_text.trim()) return
  const targetCourseId = spotCheck.value.course_id || props.courses?.[0]?.id || 'global'
  const hasCorrection = Boolean(spotCheck.value.corrected_output.trim())
  try {
    await adminApi.createSpotCheckSample({
      ...spotCheck.value,
      course_id: targetCourseId,
    })
    spotCheck.value = {
      course_id: spotCheck.value.course_id,
      sample_type: spotCheck.value.sample_type,
      input_text: '',
      model_output: '',
      corrected_output: '',
      admin_note: '',
    }
    showManualModal.value = false
    activeTab.value = hasCorrection ? 'resolved' : 'pending'
    emit('notify', hasCorrection ? '已录入纠偏标准，AI 助教将优先遵循该标准作答。' : '已登记至待复核队列。')
    emit('refresh')
  } catch (err) {
    emit('notify', `录入样本失败：${err.message}`)
  }
}

async function resolveSample(sample, status) {
  const corrected = (sample._corrected || '').trim()
  if ((status === 'synced_eval' || status === 'corrected') && !corrected) {
    emit('notify', '请先填写期望标准答案后再保存生效。')
    return
  }
  const note = (sample._note || '').trim()
  try {
    await adminApi.resolveFeedbackSample(sample.id, {
      status,
      corrected_output: corrected,
      admin_note: note,
    })
    editingId.value = ''
    emit('notify', status === 'blocked' ? '已合规屏蔽该条样本及关联前台助教回答。' : '修正标准已保存，AI 助教问答将实时优先遵循该纠偏答案。')
    emit('refresh')
  } catch (err) {
    emit('notify', `处置样本失败：${err.message}`)
  }
}

async function handleDeleteSample(sample) {
  try {
    await adminApi.deleteFeedbackSample(sample.id)
    if (editingId.value === sample.id) editingId.value = ''
    emit('notify', '已删除该条问题样本记录。')
    emit('refresh')
  } catch (err) {
    emit('notify', `删除样本失败：${err.message}`)
  }
}

const {
  page: samplePage,
  totalPages: sampleTotalPages,
  totalItems: sampleTotalItems,
  pagedItems: pagedSamples,
  setPage: setSamplePage,
} = usePagination(() => filteredSamples.value, 8)
watch([activeTab, filterCourseId, filterType, filterReason], () => setSamplePage(1))
</script>

<template>
  <div>
    <!-- 1. 按比例随机抽检真实生成记录 -->
    <section class="doc-section">
      <div class="section-header">
        <h2 class="section-title">按比例随机质量抽检</h2>
      </div>

      <div class="card form-col">
        <div class="draw-toolbar">
          <div class="field">
            <label class="label-text">抽检内容类型</label>
            <select v-model="drawForm.sample_type" class="select">
              <option value="all">全部生成内容</option>
              <option value="tutor_reply">智能助教回答</option>
              <option value="outline">视频章节提纲</option>
              <option value="question">智能生成试题</option>
            </select>
          </div>

          <div class="field">
            <label class="label-text">抽检比例（%）</label>
            <input v-model.number="drawForm.ratio_pct" type="number" min="1" max="100" class="input" />
          </div>

          <div class="field">
            <label class="label-text">限定课程</label>
            <select v-model="drawForm.course_id" class="select">
              <option value="">全站全部课程</option>
              <option v-for="c in courses" :key="c.id" :value="c.id">{{ c.title }}</option>
            </select>
          </div>

          <button
            type="button"
            class="btn btn-primary btn-sm"
            style="align-self: end;"
            :disabled="drawingSamples"
            @click="handleDrawSpotCheck"
          >
            {{ drawingSamples ? '抽取中...' : '随机抽取记录' }}
          </button>
        </div>

        <div v-if="drawnRecords.length" class="drawn-list">
          <div class="label-text">本次抽检命中的 {{ drawnRecords.length }} 条生成记录：</div>
          <div v-for="rec in drawnRecords" :key="rec._uid" class="drawn-card">
            <div class="sample-head">
              <span class="badge">{{ formatSampleType(rec.sample_type || 'tutor_reply') }} · {{ courseTitleMap[rec.course_id] || '全站课程' }}</span>
              <span v-if="rec._flagged" class="badge badge-danger">已入待复核队列</span>
            </div>
            <div class="sample-question" style="margin-top: 4px; font-size: 13px;"><strong>输入：</strong>{{ rec.input_text || rec.question }}</div>
            <div class="sample-output" style="font-size: 12.5px; margin-top: 4px;">
              <span class="muted-text">输出：</span>{{ rec.model_output || rec.content || '（无输出内容）' }}
            </div>
            <div v-if="!rec._flagged" class="drawn-actions">
              <input v-model="rec._flagNote" class="inline-input" style="flex: 1;" placeholder="选填问题批注..." />
              <button type="button" class="btn btn-outline btn-sm btn-danger" @click="flagDrawnItemAsSample(rec)">
                标记为问题样本
              </button>
            </div>
          </div>
        </div>
      </div>
    </section>

    <!-- 2. 问题样本队列与实时纠偏回流（方案 A：修正答案在助教答疑时实时优先注入） -->
    <section class="doc-section">
      <div class="section-header">
        <h2 class="section-title">问题样本队列与纠偏回流</h2>
        <button type="button" class="btn btn-outline btn-sm" @click="showManualModal = true">
          + 手工录入纠偏
        </button>
      </div>

      <!-- 状态 Tabs + 多维筛选 -->
      <div class="queue-toolbar">
        <div class="tab-strip">
          <button
            type="button"
            class="tab-pill"
            :class="{ active: activeTab === 'pending' }"
            @click="activeTab = 'pending'"
          >
            待复核 <span class="tab-count">{{ tabCounts.pending }}</span>
          </button>
          <button
            type="button"
            class="tab-pill"
            :class="{ active: activeTab === 'resolved' }"
            @click="activeTab = 'resolved'"
          >
            已修正生效 <span class="tab-count">{{ tabCounts.resolved }}</span>
          </button>
          <button
            type="button"
            class="tab-pill"
            :class="{ active: activeTab === 'blocked' }"
            @click="activeTab = 'blocked'"
          >
            已合规屏蔽 <span class="tab-count">{{ tabCounts.blocked }}</span>
          </button>
          <button
            type="button"
            class="tab-pill"
            :class="{ active: activeTab === 'all' }"
            @click="activeTab = 'all'"
          >
            全部 <span class="tab-count">{{ tabCounts.all }}</span>
          </button>
        </div>

        <div class="filter-row">
          <select v-model="filterCourseId" class="select select-sm">
            <option value="">全部课程</option>
            <option v-for="c in courses" :key="c.id" :value="c.id">{{ c.title }}</option>
          </select>
          <select v-model="filterType" class="select select-sm">
            <option value="all">全部类型</option>
            <option value="tutor_reply">智能助教回答</option>
            <option value="outline">视频章节提纲</option>
            <option value="question">智能生成试题</option>
          </select>
          <select v-model="filterReason" class="select select-sm">
            <option value="">全部来源</option>
            <option value="student_downvote">学生点踩</option>
            <option value="reported">学生举报</option>
            <option value="teacher_feedback">教师上报</option>
            <option value="spot_check">随机抽检</option>
          </select>
        </div>
      </div>

      <!-- 精简问题样本列表 -->
      <div v-if="filteredSamples.length" class="sample-list">
        <div v-for="s in pagedSamples" :key="s.id" class="sample-entry">
          <div class="sample-head">
            <div class="meta-badges">
              <span class="badge">{{ displaySourceReason(s.source_reason) }}</span>
              <span class="badge">{{ formatSampleType(s.sample_type) }}</span>
              <span class="badge">{{ s.course_title || courseTitleMap[s.course_id] || '全站通用' }}</span>
              <span v-if="s.created_at" class="muted-text" style="font-size: 12px;">{{ formatShortTime(s.created_at) }}</span>
            </div>
            <span
              class="badge"
              :class="{
                'badge-link': normalizeSampleBucket(s.status) === 'resolved',
                'badge-danger': normalizeSampleBucket(s.status) === 'blocked',
              }"
            >
              {{ displaySampleStatus(s.status) }}
            </span>
          </div>

          <div class="sample-question"><strong>提问 / 输入：</strong>{{ s.input_text }}</div>

          <div class="sample-output">
            <span class="muted-text">原模型输出：</span>
            <span>
              {{
                s.sample_type === 'question' || s.sample_type === 'outline' || expandedIds.has(s.id) || String(s.model_output || '').length <= 320
                  ? (s.model_output || '（无输出内容）')
                  : String(s.model_output || '').slice(0, 320) + '...'
              }}
            </span>
            <button
              v-if="s.sample_type !== 'question' && s.sample_type !== 'outline' && String(s.model_output || '').length > 320"
              type="button"
              class="link-toggle"
              @click="toggleExpand(s.id)"
            >
              {{ expandedIds.has(s.id) ? '收起' : '展开全文' }}
            </button>
          </div>

          <div v-if="s.admin_note && editingId !== s.id" class="muted-text" style="font-size: 12.5px; margin-top: 4px;">
            批注：{{ s.admin_note }}
          </div>

          <div v-if="s.corrected_output && editingId !== s.id" class="corrected-preview">
            <strong>当前纠偏标准答案：</strong>{{ s.corrected_output }}
          </div>

          <!-- 点击「修正答案」时才展开编辑框 -->
          <div v-if="editingId === s.id" class="correction-box">
            <textarea
              v-model="s._corrected"
              class="textarea"
              rows="3"
              placeholder="请输入人工修正后的期望标准答案（保存后同课程相似提问将优先按此标准作答）..."
            ></textarea>
            <div class="corr-bottom">
              <input
                v-model="s._note"
                class="inline-input"
                style="flex: 1;"
                placeholder="复核批注（选填）..."
              />
              <div class="btn-row">
                <button type="button" class="btn btn-primary btn-sm" @click="resolveSample(s, 'synced_eval')">
                  保存并启用纠偏
                </button>
                <button type="button" class="btn btn-outline btn-sm" @click="editingId = ''">取消</button>
              </div>
            </div>
          </div>

          <div v-else class="sample-actions">
            <button type="button" class="btn btn-primary btn-sm" @click="startEdit(s)">
              {{ s.corrected_output ? '修改纠偏答案' : '修正答案并生效' }}
            </button>
            <button
              v-if="s.status !== 'blocked'"
              type="button"
              class="btn btn-outline btn-sm btn-danger"
              @click="resolveSample(s, 'blocked')"
            >
              合规屏蔽
            </button>
            <button type="button" class="btn btn-outline btn-sm btn-danger" @click="handleDeleteSample(s)">
              删除
            </button>
          </div>
        </div>
        <PaginationBar
          :page="samplePage"
          :total-pages="sampleTotalPages"
          :total-items="sampleTotalItems"
          unit-label="条"
          @update:page="setSamplePage"
        />
      </div>
      <p v-else class="muted-text" style="margin: 12px 0 18px;">当前筛选条件下暂无问题样本。</p>
    </section>

    <!-- 弹窗：手工录入纠偏样本 -->
    <div v-if="showManualModal" class="modal-backdrop" @click.self="showManualModal = false">
      <div class="popover-surface modal-wide" role="dialog" aria-modal="true" aria-label="手工录入纠偏">
        <div class="section-header">
          <h3 class="section-title">手工录入纠偏样本</h3>
          <button type="button" class="btn btn-sm" @click="showManualModal = false">关闭</button>
        </div>

        <div class="form-col">
          <div class="grid-2">
            <select v-model="spotCheck.sample_type" class="select">
              <option value="tutor_reply">智能助教回答</option>
              <option value="outline">视频章节提纲</option>
              <option value="question">智能生成试题</option>
            </select>
            <select v-model="spotCheck.course_id" class="select">
              <option value="">默认首门课程 / 全站通用</option>
              <option v-for="c in courses" :key="c.id" :value="c.id">{{ c.title }}</option>
            </select>
          </div>
          <input v-model="spotCheck.input_text" class="input" placeholder="问题输入原文 / 考查知识点..." />
          <input v-model="spotCheck.model_output" class="input" placeholder="原模型输出摘要（选填）..." />
          <textarea
            v-model="spotCheck.corrected_output"
            class="textarea"
            rows="3"
            placeholder="期望标准答案（填写后立即加入助教纠偏标准库并优先作答；留空则仅入待复核队列）..."
          ></textarea>
          <div style="display: flex; justify-content: flex-end; gap: 8px;">
            <button type="button" class="btn" @click="showManualModal = false">取消</button>
            <button
              type="button"
              class="btn btn-primary btn-sm"
              :disabled="!spotCheck.input_text.trim()"
              @click="submitManualSpotCheck"
            >
              {{ spotCheck.corrected_output.trim() ? '保存并启用纠偏' : '加入待复核队列' }}
            </button>
          </div>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.modal-wide {
  width: min(580px, 100%);
  max-height: 88vh;
  overflow-y: auto;
}

.draw-toolbar {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr)) auto;
  gap: var(--spacing-8);
}

@media (max-width: 680px) {
  .draw-toolbar {
    grid-template-columns: 1fr;
  }
}

.grid-2 {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: var(--spacing-12);
}

@media (max-width: 640px) {
  .grid-2 {
    grid-template-columns: 1fr;
  }
}

.drawn-list {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-8);
  padding-top: var(--spacing-8);
  border-top: 1px solid var(--color-hairline);
}

.drawn-card {
  padding: var(--spacing-8) var(--spacing-12);
  border: 1px solid var(--color-hairline);
  border-radius: var(--radius-cards);
  background-color: var(--surface-white-page);
}

.drawn-actions {
  display: flex;
  align-items: center;
  gap: var(--spacing-8);
  margin-top: var(--spacing-8);
  border-top: 1px dashed var(--color-hairline);
  padding-top: var(--spacing-4);
}

.queue-toolbar {
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  align-items: center;
  gap: var(--spacing-8);
  margin-bottom: var(--spacing-12);
  padding-bottom: var(--spacing-8);
  border-bottom: 1px solid var(--color-hairline);
}

.tab-strip {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}

.tab-pill {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 6px 12px;
  border-radius: 999px;
  border: 1px solid var(--color-hairline);
  background: #ffffff;
  color: var(--color-ink-secondary);
  font-size: 13px;
  cursor: pointer;
}

.tab-pill.active {
  background: var(--color-ink);
  color: #ffffff;
  border-color: var(--color-ink);
  font-weight: 600;
}

.tab-count {
  font-family: var(--font-mono);
  font-size: 12px;
  opacity: 0.85;
}

.filter-row {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}

.select-sm {
  min-width: 124px;
  padding: 5px 8px;
  font-size: 13px;
}

.sample-list {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-12);
}

.sample-entry {
  padding: 12px 14px;
  border: 1px solid var(--color-hairline);
  border-radius: var(--radius-cards);
  background: #ffffff;
}

.sample-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: var(--spacing-8);
  flex-wrap: wrap;
}

.meta-badges {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}

.sample-question {
  margin-top: 8px;
  font-size: 14px;
  line-height: 1.55;
  white-space: pre-wrap;
  color: var(--color-ink);
}

.sample-output {
  margin-top: 6px;
  font-size: 13px;
  line-height: 1.6;
  white-space: pre-wrap;
  color: var(--color-ink-secondary);
}

.link-toggle {
  margin-left: 6px;
  border: none;
  background: transparent;
  color: var(--color-brand);
  cursor: pointer;
  font-size: 12.5px;
  padding: 0;
}

.corrected-preview {
  margin-top: 8px;
  padding: 8px 10px;
  border-radius: 6px;
  background: var(--color-brand-soft);
  font-size: 13px;
  white-space: pre-wrap;
  color: var(--color-ink);
}

.sample-actions {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin-top: 10px;
  padding-top: 8px;
  border-top: 1px dashed var(--color-hairline);
}

.correction-box {
  margin-top: var(--spacing-8);
  display: flex;
  flex-direction: column;
  gap: var(--spacing-8);
  padding-top: 8px;
  border-top: 1px dashed var(--color-hairline);
}

.corr-bottom {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: var(--spacing-8);
  flex-wrap: wrap;
}

.btn-row {
  display: flex;
  gap: var(--spacing-4);
  flex-wrap: wrap;
}

.form-col {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-12);
}

.field {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-4);
}
</style>
