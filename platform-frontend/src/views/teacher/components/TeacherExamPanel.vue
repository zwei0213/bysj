<script setup>
import { ref, computed, watch } from 'vue'
import { teacherApi } from '../../../api/modules/teacher'
import { formatQuestionType, formatDifficulty, formatLocalDateTime } from '../../../utils/labels'
import PaginationBar from '../../../components/PaginationBar.vue'
import { usePagination } from '../../../composables/usePagination'

const props = defineProps({
  courseId: { type: String, required: true },
  course: { type: Object, default: null },
  questions: { type: Array, default: () => [] },
})
const emit = defineEmits(['notify'])

const exams = ref([])
const loadingExams = ref(false)
const savingExam = ref(false)
const busyExamId = ref('')
const errorTip = ref('')

// 新建/编辑试卷弹窗控制
const showComposerModal = ref(false)
const editingExamId = ref('')
const pickerVideoId = ref('')
const pickerKeyword = ref('')
const pickerType = ref('')

const examForm = ref({
  title: '',
  description: '',
  questionIds: [],
  durationMinutes: 30,
  startLocal: '',
  endLocal: '',
  targetMode: 'all', // all | classes
  targetClassIds: [],
  maxAttempts: 1,
})

const courseClasses = computed(() => props.course?.classes || [])
const courseVideos = computed(() => props.course?.videos || [])
const videoTitleMap = computed(() => {
  const m = {}
  for (const v of courseVideos.value) {
    m[v.id] = v.title
  }
  return m
})
const approvedQuestions = computed(() => props.questions.filter((q) => q.review_status === 'approved'))

function countApprovedByVideo(videoId) {
  return approvedQuestions.value.filter((q) => q.video_id === videoId).length
}

const unassignedApprovedCount = computed(() => {
  return approvedQuestions.value.filter((q) => !q.video_id || !videoTitleMap.value[q.video_id]).length
})

const filteredPickerQuestions = computed(() => {
  const kw = pickerKeyword.value.trim().toLowerCase()
  return approvedQuestions.value.filter((q) => {
    if (pickerVideoId.value === '__unassigned__') {
      if (q.video_id && videoTitleMap.value[q.video_id]) return false
    } else if (pickerVideoId.value) {
      if (q.video_id !== pickerVideoId.value) return false
    }
    if (pickerType.value && q.question_type !== pickerType.value) return false
    if (kw) {
      const hitStem = String(q.stem || '').toLowerCase().includes(kw)
      const hitKp = String(q.knowledge_point || '').toLowerCase().includes(kw)
      if (!hitStem && !hitKp) return false
    }
    return true
  })
})

const selectedQuestionCount = computed(() => examForm.value.questionIds.length)

const {
  page: pickerPage,
  totalPages: pickerTotalPages,
  totalItems: pickerTotalItems,
  pagedItems: pagedPickerQuestions,
  setPage: setPickerPage,
} = usePagination(() => filteredPickerQuestions.value, 6)

const {
  page: examPage,
  totalPages: examTotalPages,
  totalItems: examTotalItems,
  pagedItems: pagedExams,
  setPage: setExamPage,
} = usePagination(() => exams.value, 6)

watch([pickerVideoId, pickerKeyword, pickerType, showComposerModal], () => setPickerPage(1))

function toLocalInputValue(isoStr) {
  if (!isoStr) return ''
  const d = new Date(isoStr)
  if (Number.isNaN(d.getTime())) return ''
  const pad = (n) => String(n).padStart(2, '0')
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`
}

function examStatusMeta(status) {
  if (status === 'published') return { label: '已发布', cls: 'badge-success' }
  if (status === 'closed') return { label: '已截止', cls: 'badge-danger' }
  return { label: '草稿', cls: 'badge-warning' }
}

async function loadExams() {
  if (!props.courseId) return
  loadingExams.value = true
  errorTip.value = ''
  try {
    const res = await teacherApi.fetchCourseExams(props.courseId)
    exams.value = res.items || []
  } catch (err) {
    errorTip.value = err.message || '加载试卷列表失败'
  } finally {
    loadingExams.value = false
  }
}

watch(() => props.courseId, loadExams, { immediate: true })

function openCreateModal() {
  editingExamId.value = ''
  pickerVideoId.value = ''
  pickerKeyword.value = ''
  pickerType.value = ''
  examForm.value = {
    title: '',
    description: '',
    questionIds: [],
    durationMinutes: 30,
    startLocal: '',
    endLocal: '',
    targetMode: 'all',
    targetClassIds: [],
    maxAttempts: 1,
  }
  errorTip.value = ''
  showComposerModal.value = true
}

function openEditModal(exam) {
  editingExamId.value = exam.id
  pickerVideoId.value = ''
  pickerKeyword.value = ''
  pickerType.value = ''
  const targetCids = Array.isArray(exam.target_class_ids) ? [...exam.target_class_ids] : []
  examForm.value = {
    title: exam.title || '',
    description: exam.description || '',
    questionIds: Array.isArray(exam.question_ids) ? [...exam.question_ids] : [],
    durationMinutes: exam.duration_minutes ?? 0,
    startLocal: toLocalInputValue(exam.start_at),
    endLocal: toLocalInputValue(exam.end_at),
    targetMode: targetCids.length ? 'classes' : 'all',
    targetClassIds: targetCids,
    maxAttempts: Number(exam.max_attempts ?? 1),
  }
  errorTip.value = ''
  showComposerModal.value = true
}

function toggleSelectQuestion(qid) {
  const list = examForm.value.questionIds
  if (list.includes(qid)) {
    examForm.value.questionIds = list.filter((id) => id !== qid)
  } else {
    examForm.value.questionIds = [...list, qid]
  }
}

function selectAllFilteredQuestions() {
  const next = new Set(examForm.value.questionIds)
  for (const q of filteredPickerQuestions.value) {
    next.add(q.id)
  }
  examForm.value.questionIds = Array.from(next)
}

function clearSelectedQuestions() {
  examForm.value.questionIds = []
}

async function submitExam(publishImmediately = false) {
  errorTip.value = ''
  const title = examForm.value.title.trim()
  if (title.length < 2) {
    errorTip.value = '请填写至少 2 个字的试卷名称'
    return
  }
  if (!examForm.value.questionIds.length) {
    errorTip.value = '请从题库中至少勾选 1 道已采纳试题'
    return
  }
  const startIso = examForm.value.startLocal ? new Date(examForm.value.startLocal).toISOString() : null
  const endIso = examForm.value.endLocal ? new Date(examForm.value.endLocal).toISOString() : null
  if (startIso && endIso && new Date(endIso).getTime() <= new Date(startIso).getTime()) {
    errorTip.value = '截止时间必须晚于开放开始时间'
    return
  }
  if (examForm.value.targetMode === 'classes' && !examForm.value.targetClassIds.length) {
    errorTip.value = '已选择按班级发布，请至少勾选 1 个教学班级或切换为面向全部学员'
    return
  }

  const payload = {
    title,
    description: examForm.value.description.trim(),
    question_ids: examForm.value.questionIds,
    duration_minutes: Number(examForm.value.durationMinutes) > 0 ? Number(examForm.value.durationMinutes) : null,
    start_at: startIso,
    end_at: endIso,
    target_class_ids: examForm.value.targetMode === 'classes' ? examForm.value.targetClassIds : [],
    max_attempts: Math.max(0, Number(examForm.value.maxAttempts) || 0),
  }

  savingExam.value = true
  try {
    if (editingExamId.value) {
      await teacherApi.updateCourseExam(editingExamId.value, {
        ...payload,
        status: publishImmediately ? 'published' : undefined,
      })
      emit('notify', publishImmediately ? '试卷已更新并发布给目标学员。' : '试卷设置已保存。')
    } else {
      await teacherApi.createCourseExam(props.courseId, {
        ...payload,
        publish_immediately: publishImmediately,
      })
      emit('notify', publishImmediately ? '组卷完成并已立即发布给目标学员。' : '试卷已保存为草稿，可随时校准后发布。')
    }
    showComposerModal.value = false
    await loadExams()
  } catch (err) {
    errorTip.value = err.message || '保存试卷失败'
  } finally {
    savingExam.value = false
  }
}

async function handlePublishExam(exam) {
  if (busyExamId.value) return
  busyExamId.value = exam.id
  errorTip.value = ''
  try {
    await teacherApi.publishCourseExam(exam.id)
    emit('notify', `试卷《${exam.title}》已正式发布。`)
    await loadExams()
  } catch (err) {
    errorTip.value = err.message || '发布试卷失败'
  } finally {
    busyExamId.value = ''
  }
}

async function handleToggleClose(exam) {
  if (busyExamId.value) return
  busyExamId.value = exam.id
  errorTip.value = ''
  const nextStatus = exam.status === 'closed' ? 'published' : 'closed'
  try {
    await teacherApi.updateCourseExam(exam.id, { status: nextStatus })
    emit('notify', nextStatus === 'closed' ? `试卷《${exam.title}》已设为截止。` : `试卷《${exam.title}》已重新开放作答。`)
    await loadExams()
  } catch (err) {
    errorTip.value = err.message || '更新试卷状态失败'
  } finally {
    busyExamId.value = ''
  }
}

async function handleDeleteExam(exam) {
  if (busyExamId.value) return
  if (typeof window !== 'undefined' && !window.confirm(`确认删除试卷《${exam.title}》吗？`)) return
  busyExamId.value = exam.id
  errorTip.value = ''
  try {
    await teacherApi.deleteCourseExam(exam.id)
    emit('notify', `试卷《${exam.title}》已删除。`)
    await loadExams()
  } catch (err) {
    errorTip.value = err.message || '删除试卷失败'
  } finally {
    busyExamId.value = ''
  }
}

function formatTimeRange(exam) {
  if (!exam.start_at && !exam.end_at) return '发布后长期开放'
  const s = exam.start_at ? formatLocalDateTime(exam.start_at) : '立即开放'
  const e = exam.end_at ? formatLocalDateTime(exam.end_at) : '不限截止'
  return `${s} ~ ${e}`
}
</script>

<template>
  <div>
    <div class="exam-top-bar">
      <div>
        <h2 class="section-title" style="margin: 0;">组卷与测验发布 ({{ exams.length }})</h2>
        <p class="muted-text" style="margin-top: 4px; font-size: 13px;">
          从已采纳（审核通过）的课程题库中选题组卷，支持设定开放时间窗、答题时长、适用班级对象与作答次数上限。
        </p>
      </div>
      <button type="button" class="btn btn-primary btn-sm" @click="openCreateModal">
        + 从题库选题组卷
      </button>
    </div>

    <div v-if="errorTip && !showComposerModal" class="callout callout-danger" style="margin-bottom: 12px;" role="alert">
      <span class="callout-icon" aria-hidden="true">!</span>
      <span>{{ errorTip }}</span>
    </div>

    <p v-if="loadingExams" class="muted-text">正在加载已组试卷...</p>

    <template v-else-if="exams.length">
      <div class="exam-list">
        <div v-for="ex in pagedExams" :key="ex.id" class="card exam-card">
          <div class="exam-card-head">
            <div class="exam-title-wrap">
              <span class="badge" :class="examStatusMeta(ex.status).cls">
                {{ examStatusMeta(ex.status).label }}
              </span>
              <strong class="exam-title">{{ ex.title }}</strong>
              <span class="badge">{{ ex.question_count }} 题</span>
            </div>

            <div class="btn-row">
              <button
                v-if="ex.status === 'draft'"
                type="button"
                class="btn btn-primary btn-sm"
                :disabled="busyExamId === ex.id"
                @click="handlePublishExam(ex)"
              >
                发布试卷
              </button>
              <button
                v-else
                type="button"
                class="btn btn-outline btn-sm"
                :disabled="busyExamId === ex.id"
                @click="handleToggleClose(ex)"
              >
                {{ ex.status === 'closed' ? '重新开放' : '截止作答' }}
              </button>
              <button type="button" class="btn btn-outline btn-sm" @click="openEditModal(ex)">
                编辑设置
              </button>
              <button
                type="button"
                class="btn btn-outline btn-sm btn-danger"
                :disabled="busyExamId === ex.id"
                @click="handleDeleteExam(ex)"
              >
                删除
              </button>
            </div>
          </div>

          <p v-if="ex.description" class="muted-text" style="margin-top: 6px; font-size: 13px;">
            {{ ex.description }}
          </p>

          <div class="exam-meta-grid">
            <div><span class="label-text">开放时间：</span>{{ formatTimeRange(ex) }}</div>
            <div><span class="label-text">答题限时：</span>{{ ex.duration_minutes ? `${ex.duration_minutes} 分钟` : '不限时' }}</div>
            <div>
              <span class="label-text">适用对象：</span>
              {{ ex.target_classes?.length ? ex.target_classes.map((c) => c.name).join('、') : '全部选修学员' }}
            </div>
            <div><span class="label-text">次数限制：</span>{{ ex.max_attempts > 0 ? `限作答 ${ex.max_attempts} 次` : '不限次数' }}</div>
            <div>
              <span class="label-text">作答统计：</span>
              已交卷 {{ ex.submitted_count }} 人次{{ ex.avg_score !== null ? ` · 均分 ${ex.avg_score} 分` : '' }}
            </div>
          </div>
        </div>
      </div>

      <PaginationBar
        :page="examPage"
        :total-pages="examTotalPages"
        :total-items="examTotalItems"
        unit-label="份"
        @update:page="setExamPage"
      />
    </template>

    <div v-else class="empty-state empty-state-compact">
      <div class="empty-state-title">尚未创建测验试卷</div>
      <p class="empty-state-desc">先在「题库审阅与管理」审核通过所需试题，再点击右上角「+ 从题库选题组卷」即可发布测验。</p>
    </div>

    <!-- 弹窗：从题库选题组卷并设定限制 -->
    <div v-if="showComposerModal" class="modal-backdrop" @click.self="showComposerModal = false">
      <div class="popover-surface modal-wide exam-modal" role="dialog" aria-modal="true" aria-label="组卷与发布设置">
        <div class="section-header" style="margin-bottom: 10px;">
          <h3 class="section-title">{{ editingExamId ? '编辑试卷与发布限制' : '从题库选题组卷' }}</h3>
          <button type="button" class="btn btn-sm" @click="showComposerModal = false">关闭</button>
        </div>

        <div v-if="errorTip" class="callout callout-danger" style="margin-bottom: 12px;" role="alert">
          <span class="callout-icon" aria-hidden="true">!</span>
          <span>{{ errorTip }}</span>
        </div>

        <div class="exam-form-grid">
          <label class="field-item field-span-2">
            <span class="label-text">试卷名称 *</span>
            <input v-model="examForm.title" class="input" placeholder="如：第一章阶段随堂测验" />
          </label>

          <label class="field-item field-span-2">
            <span class="label-text">测验说明（选填）</span>
            <input v-model="examForm.description" class="input" placeholder="填写作答要求或考查范围说明..." />
          </label>

          <label class="field-item">
            <span class="label-text">开放开始时间（选填，留空则立即开放）</span>
            <input v-model="examForm.startLocal" type="datetime-local" class="input" />
          </label>

          <label class="field-item">
            <span class="label-text">作答截止时间（选填，留空则不限截止）</span>
            <input v-model="examForm.endLocal" type="datetime-local" class="input" />
          </label>

          <label class="field-item">
            <span class="label-text">答题限时（分钟，0 表示不限时）</span>
            <input v-model.number="examForm.durationMinutes" type="number" min="0" max="600" class="input" />
          </label>

          <label class="field-item">
            <span class="label-text">允许作答次数（0 表示不限次）</span>
            <input v-model.number="examForm.maxAttempts" type="number" min="0" max="50" class="input" />
          </label>

          <div class="field-item field-span-2">
            <span class="label-text">适用对象限制</span>
            <div class="target-mode-row">
              <label class="chk-pill">
                <input type="radio" v-model="examForm.targetMode" value="all" />
                <span>全部选修学员</span>
              </label>
              <label class="chk-pill">
                <input type="radio" v-model="examForm.targetMode" value="classes" />
                <span>指定教学班级</span>
              </label>
            </div>

            <div v-if="examForm.targetMode === 'classes'" class="class-pick-row">
              <template v-if="courseClasses.length">
                <label v-for="cl in courseClasses" :key="cl.id" class="chk-pill">
                  <input type="checkbox" :value="cl.id" v-model="examForm.targetClassIds" />
                  <span>{{ cl.name }}</span>
                </label>
              </template>
              <span v-else class="label-text">当前课程暂未划分教学班级，请先在「课程与资料」中创建班级或选择全部学员。</span>
            </div>
          </div>
        </div>

        <!-- 题库选题区 -->
        <div class="picker-box">
          <div class="picker-head">
            <div>
              <strong>从已采纳题库勾选试题</strong>
              <span class="badge badge-link" style="margin-left: 8px;">已选 {{ selectedQuestionCount }} 题</span>
            </div>
            <div class="btn-row">
              <button type="button" class="btn btn-outline btn-sm" :disabled="!filteredPickerQuestions.length" @click="selectAllFilteredQuestions">
                全选筛选结果
              </button>
              <button type="button" class="btn btn-sm" :disabled="!selectedQuestionCount" @click="clearSelectedQuestions">
                清空已选
              </button>
            </div>
          </div>

          <div class="picker-filters">
            <select v-model="pickerVideoId" class="select" aria-label="按视频筛选试题" style="max-width: 220px;">
              <option value="">全部视频 ({{ approvedQuestions.length }})</option>
              <option v-for="v in courseVideos" :key="v.id" :value="v.id">
                {{ v.title }} ({{ countApprovedByVideo(v.id) }})
              </option>
              <option v-if="unassignedApprovedCount > 0" value="__unassigned__">
                其他试题 ({{ unassignedApprovedCount }})
              </option>
            </select>
            <select v-model="pickerType" class="select" style="width: 130px;">
              <option value="">全部题型</option>
              <option value="single_choice">单选题</option>
              <option value="multiple_choice">多选题</option>
              <option value="true_false">判断题</option>
            </select>
            <input v-model="pickerKeyword" class="input" style="flex: 1; min-width: 140px;" placeholder="按题干或知识点检索..." />
          </div>

          <div v-if="pagedPickerQuestions.length" class="picker-list">
            <label v-for="q in pagedPickerQuestions" :key="q.id" class="picker-item">
              <input
                type="checkbox"
                :checked="examForm.questionIds.includes(q.id)"
                @change="toggleSelectQuestion(q.id)"
              />
              <div class="picker-item-body">
                <div class="picker-item-meta">
                  <span v-if="q.video_id && videoTitleMap[q.video_id]" class="badge badge-link">
                    {{ videoTitleMap[q.video_id] }}
                  </span>
                  <span class="badge">{{ formatQuestionType(q.question_type) }}</span>
                  <span class="badge">{{ formatDifficulty(q.difficulty) }}</span>
                  <span class="badge">{{ q.knowledge_point }}</span>
                </div>
                <div class="picker-item-stem">{{ q.stem }}</div>
              </div>
            </label>
          </div>
          <p v-else class="muted-text" style="margin-top: 8px;">
            {{ approvedQuestions.length ? '未匹配到符合条件的已采纳试题。' : '当前题库暂无已采纳（审核通过）的试题，请先在题库列表中审核采纳试题。' }}
          </p>

          <PaginationBar
            :page="pickerPage"
            :total-pages="pickerTotalPages"
            :total-items="pickerTotalItems"
            unit-label="题"
            @update:page="setPickerPage"
          />
        </div>

        <div class="modal-footer">
          <button type="button" class="btn btn-sm" :disabled="savingExam" @click="showComposerModal = false">
            取消
          </button>
          <button type="button" class="btn btn-outline btn-sm" :disabled="savingExam" @click="submitExam(false)">
            {{ savingExam ? '保存中...' : '保存为草稿' }}
          </button>
          <button type="button" class="btn btn-primary btn-sm" :disabled="savingExam" @click="submitExam(true)">
            {{ savingExam ? '发布中...' : '保存并发布' }}
          </button>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.exam-top-bar {
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  gap: var(--spacing-12);
  flex-wrap: wrap;
  margin-bottom: var(--spacing-16);
}

.exam-list {
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.exam-card {
  padding: 14px 16px;
}

.exam-card-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
}

.exam-title-wrap {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.exam-title {
  font-size: 15px;
  color: var(--color-ink);
}

.exam-meta-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(220px, 1fr));
  gap: 6px 14px;
  margin-top: 10px;
  padding-top: 10px;
  border-top: 1px solid var(--color-hairline);
  font-size: 13px;
}

.exam-modal {
  width: min(820px, 94vw);
  max-height: 90vh;
  overflow-y: auto;
  padding: 20px 22px;
}

.exam-form-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 10px 14px;
}

.field-item {
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.field-span-2 {
  grid-column: 1 / -1;
}

.target-mode-row,
.class-pick-row {
  display: flex;
  flex-wrap: wrap;
  gap: 10px;
  margin-top: 4px;
}

.chk-pill {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: 13px;
  cursor: pointer;
}

.picker-box {
  margin-top: 14px;
  padding: 12px;
  border: 1px solid var(--color-hairline);
  border-radius: var(--radius-cards);
  background-color: var(--surface-sidebar);
}

.picker-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
}

.picker-filters {
  display: flex;
  gap: 8px;
  margin-top: 10px;
}

.picker-list {
  display: flex;
  flex-direction: column;
  gap: 8px;
  margin-top: 10px;
}

.picker-item {
  display: flex;
  align-items: flex-start;
  gap: 10px;
  padding: 8px 10px;
  border: 1px solid var(--color-hairline);
  border-radius: var(--radius-md);
  background-color: var(--surface-white-page);
  cursor: pointer;
}

.picker-item-body {
  flex: 1;
  min-width: 0;
}

.picker-item-meta {
  display: flex;
  gap: 6px;
  flex-wrap: wrap;
  margin-bottom: 4px;
}

.picker-item-stem {
  font-size: 13px;
  color: var(--color-ink);
  line-height: 1.45;
}

.btn-row {
  display: flex;
  gap: 6px;
  flex-wrap: wrap;
}

.modal-footer {
  display: flex;
  justify-content: flex-end;
  gap: 8px;
  margin-top: 16px;
}

@media (max-width: 680px) {
  .exam-form-grid {
    grid-template-columns: 1fr;
  }
}
</style>
