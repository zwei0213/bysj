<script setup>
import { ref, computed, watch } from 'vue'
import { teacherApi } from '../../../api/modules/teacher'
import { formatStatus, formatQuestionType, formatDifficulty } from '../../../utils/labels'
import PaginationBar from '../../../components/PaginationBar.vue'
import TeacherExamPanel from '../components/TeacherExamPanel.vue'
import { usePagination } from '../../../composables/usePagination'

const props = defineProps({
  courseId: { type: String, required: true },
  course: { type: Object, default: null },
})
const emit = defineEmits(['notify'])

const questions = ref([])
const loading = ref(false)
const generating = ref(false)
const genErrorTip = ref('')
const manualErrorTip = ref('')
const qualityErrorTip = ref('')

const activeSubTab = ref('bank') // bank | exams
const showAiGenModal = ref(false)

// 按视频分离题库筛选：'all' | video_id | '__unassigned__'
const activeVideoTab = ref('all')
const videoFilterOpen = ref(true)
const filterStatus = ref('') // '' | pending_review | approved | rejected
const filterKp = ref('')

// 1. 按视频智能批量命题表单
const genForm = ref({
  video_id: '',
  knowledge_points_str: '',
  question_types: ['single_choice', 'multiple_choice', 'true_false'],
  difficulty: 'mixed',
  count: 3,
})

// 2. 手动新增试题折叠表单
const showManualForm = ref(false)
const creatingManual = ref(false)
const manualForm = ref({
  video_id: '',
  question_type: 'single_choice',
  knowledge_point: '核心概念',
  difficulty: 'medium',
  stem: '',
  options: [
    { key: 'A', text: '' },
    { key: 'B', text: '' },
    { key: 'C', text: '' },
    { key: 'D', text: '' },
  ],
  answer: ['A'],
  explanation: '',
})

const courseVideos = computed(() => props.course?.videos || [])

const videoTitleMap = computed(() => {
  const m = {}
  for (const v of courseVideos.value) {
    m[v.id] = v.title
  }
  return m
})

const unassignedCount = computed(() => {
  return questions.value.filter((q) => !q.video_id || !videoTitleMap.value[q.video_id]).length
})

function countByVideo(videoId) {
  return questions.value.filter((q) => q.video_id === videoId).length
}

const videoFilterEntries = computed(() => {
  const rows = [
    { key: 'all', label: '全部视频', count: questions.value.length, idxText: '全部' },
    ...courseVideos.value.map((v, i) => ({
      key: v.id,
      label: v.title,
      count: countByVideo(v.id),
      idxText: `第 ${i + 1} 讲`,
    })),
  ]
  if (unassignedCount.value > 0) {
    rows.push({ key: '__unassigned__', label: '其他试题（未关联视频）', count: unassignedCount.value, idxText: '其他' })
  }
  return rows
})

const activeVideoLabel = computed(() => {
  const hit = videoFilterEntries.value.find((e) => e.key === activeVideoTab.value)
  return hit ? `${hit.label} (${hit.count})` : `全部视频 (${questions.value.length})`
})

const {
  page: vfPage,
  totalPages: vfTotalPages,
  totalItems: vfTotalItems,
  pagedItems: pagedVideoFilters,
  setPage: setVfPage,
} = usePagination(() => videoFilterEntries.value, 6)

watch(() => props.courseId, () => setVfPage(1))

const displayedQuestions = computed(() => {
  const kw = filterKp.value.trim().toLowerCase()
  return questions.value.filter((q) => {
    if (activeVideoTab.value === '__unassigned__') {
      if (q.video_id && videoTitleMap.value[q.video_id]) return false
    } else if (activeVideoTab.value !== 'all') {
      if (q.video_id !== activeVideoTab.value) return false
    }
    if (filterStatus.value && q.review_status !== filterStatus.value) return false
    if (kw) {
      const hitKp = String(q.knowledge_point || '').toLowerCase().includes(kw)
      const hitStem = String(q.stem || '').toLowerCase().includes(kw)
      if (!hitKp && !hitStem) return false
    }
    return true
  })
})

watch(
  courseVideos,
  (vids) => {
    if (!vids.length) {
      genForm.value.video_id = ''
      manualForm.value.video_id = ''
      activeVideoTab.value = 'all'
      return
    }
    if (!vids.some((v) => v.id === genForm.value.video_id)) {
      genForm.value.video_id = vids[0].id
    }
    if (manualForm.value.video_id && !vids.some((v) => v.id === manualForm.value.video_id)) {
      manualForm.value.video_id = vids[0].id
    } else if (!manualForm.value.video_id) {
      manualForm.value.video_id = vids[0].id
    }
    if (
      activeVideoTab.value !== 'all' &&
      activeVideoTab.value !== '__unassigned__' &&
      !vids.some((v) => v.id === activeVideoTab.value)
    ) {
      activeVideoTab.value = 'all'
    }
  },
  { immediate: true }
)

async function loadQuestions() {
  if (!props.courseId) return
  loading.value = true
  try {
    const qRes = await teacherApi.fetchQuestions(props.courseId)
    questions.value = (qRes.items || []).map((q) => ({
      ...q,
      options: Array.isArray(q.options) ? q.options : [],
      answer: Array.isArray(q.answer) ? q.answer : ['A'],
      _expandedEdit: false,
    }))
  } catch (err) {
    emit('notify', `加载题库失败：${err.message || '请稍后重试'}`)
  } finally {
    loading.value = false
  }
}

watch(
  () => props.courseId,
  () => {
    activeVideoTab.value = 'all'
    loadQuestions()
  },
  { immediate: true }
)

function openAiGenModal() {
  genErrorTip.value = ''
  if (activeVideoTab.value !== 'all' && activeVideoTab.value !== '__unassigned__') {
    genForm.value.video_id = activeVideoTab.value
  }
  showAiGenModal.value = true
}

function openManualCreate() {
  manualErrorTip.value = ''
  if (activeVideoTab.value !== 'all' && activeVideoTab.value !== '__unassigned__') {
    manualForm.value.video_id = activeVideoTab.value
  }
  showManualForm.value = true
}

function toggleInlineEdit(q) {
  if (q._expandedEdit) {
    cancelInlineEdit(q)
    return
  }
  q._editBackup = JSON.stringify({
    stem: q.stem,
    knowledge_point: q.knowledge_point,
    options: q.options,
    answer: q.answer,
    explanation: q.explanation,
  })
  q._expandedEdit = true
}

function cancelInlineEdit(q) {
  if (q._editBackup) {
    try {
      const snap = JSON.parse(q._editBackup)
      q.stem = snap.stem
      q.knowledge_point = snap.knowledge_point
      q.options = snap.options
      q.answer = snap.answer
      q.explanation = snap.explanation
    } catch {
      // ignore
    }
    delete q._editBackup
  }
  q._expandedEdit = false
}

function onManualTypeChange() {
  if (manualForm.value.question_type === 'true_false') {
    manualForm.value.options = [
      { key: 'A', text: '正确' },
      { key: 'B', text: '错误' },
    ]
    manualForm.value.answer = ['A']
  } else if (manualForm.value.options.length < 4) {
    manualForm.value.options = [
      { key: 'A', text: '' },
      { key: 'B', text: '' },
      { key: 'C', text: '' },
      { key: 'D', text: '' },
    ]
    manualForm.value.answer = ['A']
  } else if (manualForm.value.question_type === 'single_choice' && manualForm.value.answer.length > 1) {
    manualForm.value.answer = [manualForm.value.answer[0] || 'A']
  }
}

function toggleAnswerKey(targetObj, key) {
  if (targetObj.question_type === 'multiple_choice') {
    const cur = targetObj.answer || []
    if (cur.includes(key)) {
      if (cur.length > 1) {
        targetObj.answer = cur.filter((k) => k !== key)
      }
    } else {
      targetObj.answer = [...cur, key].sort()
    }
  } else {
    targetObj.answer = [key]
  }
}

async function createManualQuestion() {
  if (creatingManual.value) return
  manualErrorTip.value = ''
  if (manualForm.value.stem.trim().length < 2) {
    manualErrorTip.value = '题干至少需要 2 个字符'
    return
  }
  const cleanedOptions = manualForm.value.options.map((o) => ({
    key: o.key,
    text: String(o.text || '').trim(),
  }))
  if (cleanedOptions.some((o) => !o.text)) {
    manualErrorTip.value = '请填写全部选项的文本内容'
    return
  }
  creatingManual.value = true
  try {
    await teacherApi.createQuestion(props.courseId, {
      video_id: manualForm.value.video_id || null,
      question_type: manualForm.value.question_type,
      knowledge_point: manualForm.value.knowledge_point.trim() || '核心概念',
      difficulty: manualForm.value.difficulty,
      stem: manualForm.value.stem.trim(),
      options: cleanedOptions,
      answer: manualForm.value.answer,
      explanation: manualForm.value.explanation.trim(),
    })
    manualForm.value.stem = ''
    manualForm.value.explanation = ''
    if (manualForm.value.question_type !== 'true_false') {
      manualForm.value.options.forEach((o) => {
        o.text = ''
      })
    }
    showManualForm.value = false
    if (manualForm.value.video_id) {
      activeVideoTab.value = manualForm.value.video_id
    }
    emit('notify', '手动新增试题已保存并自动采纳入库。')
    await loadQuestions()
  } catch (err) {
    manualErrorTip.value = `新增试题失败：${err.message}`
  } finally {
    creatingManual.value = false
  }
}

async function generateAiQuestions() {
  if (generating.value) return
  if (!genForm.value.video_id) {
    genErrorTip.value = '请先选择要出题的授课视频'
    return
  }
  generating.value = true
  genErrorTip.value = ''
  try {
    const kps = genForm.value.knowledge_points_str
      .split(/[,，]/)
      .map((s) => s.trim())
      .filter(Boolean)
    const types = genForm.value.question_types.length
      ? genForm.value.question_types
      : ['single_choice', 'multiple_choice', 'true_false']

    const res = await teacherApi.generateQuestions(props.courseId, {
      video_id: genForm.value.video_id,
      knowledge_points: kps,
      question_types: types,
      difficulty: genForm.value.difficulty,
      count: Number(genForm.value.count) || 3,
    })
    activeVideoTab.value = genForm.value.video_id
    showAiGenModal.value = false
    const vTitle = videoTitleMap.value[genForm.value.video_id] || '所选视频'
    emit('notify', `已围绕《${vTitle}》生成 ${res.generated_count} 道待审试题，请在下方审阅采纳。`)
    await loadQuestions()
  } catch (err) {
    genErrorTip.value = `智能命题失败：${err.message}`
    emit('notify', genErrorTip.value)
  } finally {
    generating.value = false
  }
}

const showQualityModal = ref(false)
const submittingQuality = ref(false)
const qualityTargetQuestion = ref(null)
const qualityReason = ref('')

async function saveOrReviewQuestion(q, nextStatus = null) {
  const targetStatus = nextStatus || q.review_status
  try {
    await teacherApi.reviewQuestion(q.id, {
      stem: q.stem,
      options: q.options,
      answer: q.answer,
      explanation: q.explanation,
      difficulty: q.difficulty,
      knowledge_point: q.knowledge_point,
      video_id: q.video_id || null,
      review_status: targetStatus,
    })
    q.review_status = targetStatus
    delete q._editBackup
    q._expandedEdit = false
    emit('notify', nextStatus ? `题目状态已更新为：${formatStatus(targetStatus)}` : '题目修改已保存。')
  } catch (err) {
    emit('notify', `题目操作失败：${err.message}`)
  }
}

async function removeQuestion(q) {
  try {
    await teacherApi.deleteQuestion(q.id)
    questions.value = questions.value.filter((item) => item.id !== q.id)
    emit('notify', '题目已从题库删除。')
  } catch (err) {
    emit('notify', `删除题目失败：${err.message}`)
  }
}

function openQualityModal(q) {
  qualityTargetQuestion.value = q
  qualityReason.value = ''
  qualityErrorTip.value = ''
  showQualityModal.value = true
}

async function submitQuestionQuality() {
  const q = qualityTargetQuestion.value
  const reason = qualityReason.value.trim()
  if (!q || !reason || submittingQuality.value) return
  qualityErrorTip.value = ''
  submittingQuality.value = true
  try {
    await teacherApi.submitQualityFeedback(props.courseId, {
      sample_type: 'question',
      input_text: `考点：${q.knowledge_point || '未标注'} | 题干：${q.stem}`,
      model_output: JSON.stringify({
        question_type: q.question_type,
        options: q.options,
        answer: q.answer,
      }),
      reason,
    })
    showQualityModal.value = false
    emit('notify', '已上报 AI 试题质量问题至评测样本池。')
  } catch (err) {
    qualityErrorTip.value = `上报质量问题失败：${err.message}`
  } finally {
    submittingQuality.value = false
  }
}

const {
  page: qPage,
  totalPages: qTotalPages,
  totalItems: qTotalItems,
  pagedItems: pagedQuestions,
  setPage: setQPage,
} = usePagination(() => displayedQuestions.value, 8)
watch([activeVideoTab, filterStatus, filterKp, () => props.courseId], () => setQPage(1))
</script>

<template>
  <div>
    <div class="tabs-bar" style="margin-bottom: 16px;">
      <button type="button" class="tab-pill" :class="{ active: activeSubTab === 'bank' }" @click="activeSubTab = 'bank'">
        题库审阅与管理 ({{ questions.length }})
      </button>
      <button type="button" class="tab-pill" :class="{ active: activeSubTab === 'exams' }" @click="activeSubTab = 'exams'">
        组卷与发布
      </button>
    </div>

    <TeacherExamPanel
      v-if="activeSubTab === 'exams'"
      :course-id="courseId"
      :course="course"
      :questions="questions"
      @notify="(msg) => emit('notify', msg)"
    />

    <template v-else>
    <!-- 顶部标题栏与新建试题操作 -->
    <div class="qb-top-bar">
      <div class="section-header" style="margin-bottom: 0; flex: 1;">
        <h2 class="section-title">题库审阅与管理 ({{ questions.length }})</h2>
      </div>

      <div class="qb-create-actions">
        <button type="button" class="btn btn-outline btn-sm" @click="openManualCreate">
          + 手动新增试题
        </button>
        <button type="button" class="btn btn-primary btn-sm" @click="openAiGenModal">
          + 智能按视频出题
        </button>
      </div>
    </div>

    <!-- 题库审阅与管理 -->
    <section class="doc-section">
      <!-- 按视频可折叠筛选列表 -->
      <div class="video-filter-box">
        <div class="video-filter-header">
          <div class="video-filter-title-row">
            <strong style="font-size: 13.5px;">按视频筛选题库</strong>
            <span class="badge badge-link">{{ activeVideoLabel }}</span>
          </div>
          <button
            type="button"
            class="btn btn-outline btn-sm"
            :aria-expanded="videoFilterOpen"
            @click="videoFilterOpen = !videoFilterOpen"
          >
            {{ videoFilterOpen ? '收起视频列表 ▲' : '展开视频列表 ▼' }}
          </button>
        </div>

        <div v-show="videoFilterOpen" class="video-filter-body">
          <div class="video-filter-list">
            <button
              v-for="entry in pagedVideoFilters"
              :key="entry.key"
              type="button"
              class="video-filter-item"
              :class="{ active: activeVideoTab === entry.key }"
              @click="activeVideoTab = entry.key"
            >
              <div class="video-filter-item-left">
                <span class="video-filter-idx">{{ entry.idxText }}</span>
                <span class="video-filter-name">{{ entry.label }}</span>
              </div>
              <div class="video-filter-item-right">
                <span class="label-text">{{ entry.count }} 题</span>
                <span v-if="activeVideoTab === entry.key" class="badge badge-link">当前</span>
              </div>
            </button>
          </div>
          <PaginationBar
            :page="vfPage"
            :total-pages="vfTotalPages"
            :total-items="vfTotalItems"
            unit-label="项"
            @update:page="setVfPage"
          />
        </div>
      </div>

      <!-- 状态与关键词筛选栏 -->
      <div class="filter-bar">
        <div class="status-pills">
          <button type="button" class="btn btn-sm" :class="{ 'is-filter-on': filterStatus === '' }" @click="filterStatus = ''">
            全部 ({{ displayedQuestions.length }})
          </button>
          <button type="button" class="btn btn-sm" :class="{ 'is-filter-on': filterStatus === 'pending_review' }" @click="filterStatus = 'pending_review'">
            待审核
          </button>
          <button type="button" class="btn btn-sm" :class="{ 'is-filter-on': filterStatus === 'approved' }" @click="filterStatus = 'approved'">
            已采纳
          </button>
          <button type="button" class="btn btn-sm" :class="{ 'is-filter-on': filterStatus === 'rejected' }" @click="filterStatus = 'rejected'">
            已淘汰
          </button>
        </div>

        <input
          v-model="filterKp"
          class="input"
          style="width: 220px; padding: 6px 10px;"
          placeholder="按题干或考点过滤..."
        />
      </div>

      <p v-if="loading" class="muted-text">正在加载题库...</p>

      <div v-else-if="displayedQuestions.length" class="q-list">
        <div v-for="q in pagedQuestions" :key="q.id" class="card q-card">
          <div class="q-top">
            <div class="q-badges">
              <span
                class="badge"
                :class="{
                  'badge-success': q.review_status === 'approved',
                  'badge-warning': q.review_status === 'pending_review',
                  'badge-danger': q.review_status === 'rejected',
                }"
              >
                {{ formatStatus(q.review_status) }}
              </span>
              <span v-if="q.video_id && videoTitleMap[q.video_id]" class="badge badge-link">
                {{ videoTitleMap[q.video_id] }}
              </span>
              <span class="badge">{{ q.knowledge_point }}</span>
              <span class="badge">{{ formatQuestionType(q.question_type) }} · {{ formatDifficulty(q.difficulty) }}</span>
            </div>

            <div class="btn-row">
              <button
                v-if="q.review_status !== 'approved'"
                type="button"
                class="btn btn-sm btn-primary"
                @click="saveOrReviewQuestion(q, 'approved')"
              >
                采纳
              </button>
              <button
                v-if="q.review_status !== 'rejected'"
                type="button"
                class="btn btn-sm"
                @click="saveOrReviewQuestion(q, 'rejected')"
              >
                淘汰
              </button>
              <button type="button" class="btn btn-sm btn-outline" @click="toggleInlineEdit(q)">
                {{ q._expandedEdit ? '收起编辑' : '编辑' }}
              </button>
              <button type="button" class="btn btn-sm" @click="openQualityModal(q)">
                上报 AI 质量问题
              </button>
            </div>
          </div>

          <!-- 阅读态：清晰展示题干、选项、标准答案与解析 -->
          <template v-if="!q._expandedEdit">
            <div class="q-stem-read">{{ q.stem }}</div>
            <div class="opt-summary">
              <span v-for="o in q.options" :key="o.key" style="margin-right: 12px;">
                <strong>{{ o.key }}.</strong> {{ o.text }}
              </span>
              <span class="badge badge-link">答案：{{ (q.answer || []).join(',') }}</span>
            </div>
            <div v-if="q.explanation" class="muted-text" style="font-size: 13px; margin-top: 6px;">
              解析：{{ q.explanation }}
            </div>
          </template>

          <!-- 编辑态：展开完整编辑表单 -->
          <div v-else class="q-edit-drawer">
            <div class="gen-row">
              <div class="field" style="flex: 1;">
                <label class="label-text">考查知识点</label>
                <input v-model="q.knowledge_point" class="input" />
              </div>
            </div>

            <div class="field">
              <label class="label-text">题干内容</label>
              <textarea v-model="q.stem" class="textarea" rows="2"></textarea>
            </div>

            <div class="opt-editor-grid">
              <div v-for="o in q.options" :key="o.key" class="opt-edit-line">
                <button
                  type="button"
                  class="btn btn-sm ans-pill"
                  :class="{ 'ans-active': (q.answer || []).includes(o.key) }"
                  title="点击切换是否为标准答案"
                  @click="toggleAnswerKey(q, o.key)"
                >
                  {{ (q.answer || []).includes(o.key) ? `✓ ${o.key}` : o.key }}
                </button>
                <input v-model="o.text" class="input" :placeholder="`选项 ${o.key} 内容`" />
              </div>
            </div>

            <div class="field">
              <label class="label-text">答案解析</label>
              <input v-model="q.explanation" class="input" placeholder="答案解析（学生交卷后可见）..." />
            </div>

            <div style="display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 8px;">
              <button type="button" class="btn btn-sm btn-danger" @click="removeQuestion(q)">删除题目</button>
              <div style="display: flex; gap: 6px;">
                <button type="button" class="btn btn-sm" @click="cancelInlineEdit(q)">取消</button>
                <button type="button" class="btn btn-sm btn-primary" @click="saveOrReviewQuestion(q, null)">保存修改</button>
              </div>
            </div>
          </div>
        </div>
        <PaginationBar
          :page="qPage"
          :total-pages="qTotalPages"
          :total-items="qTotalItems"
          unit-label="题"
          @update:page="setQPage"
        />
      </div>

      <p v-else class="muted-text">当前视频分类下暂无符合条件的试题，可点击右上角「+ 智能按视频出题」。</p>
    </section>
    </template>

    <!-- 弹窗 1：智能按视频出题 -->
    <div v-if="showAiGenModal" class="modal-backdrop" @click.self="showAiGenModal = false">
      <div class="popover-surface modal-wide" role="dialog" aria-modal="true" aria-label="智能按视频出题">
        <div class="section-header">
          <h3 class="section-title">智能按视频出题</h3>
          <button type="button" class="btn btn-sm" @click="showAiGenModal = false">关闭</button>
        </div>

        <div class="tool-stack">
          <div class="field">
            <label class="label-text">选择目标视频</label>
            <select v-model="genForm.video_id" class="select" :disabled="!courseVideos.length">
              <option v-if="!courseVideos.length" value="">当前课程暂无授课视频</option>
              <option v-for="v in courseVideos" :key="v.id" :value="v.id">{{ v.title }}</option>
            </select>
          </div>

          <div class="gen-row">
            <div class="field" style="flex: 1; min-width: 180px;">
              <label class="label-text">考查方向（选填）</label>
              <input v-model="genForm.knowledge_points_str" class="input" placeholder="留空则围绕视频自动提炼" />
            </div>
            <div class="field diff-select">
              <label class="label-text">难度</label>
              <select v-model="genForm.difficulty" class="select">
                <option value="mixed">综合难度</option>
                <option value="easy">基础</option>
                <option value="medium">中等</option>
                <option value="hard">进阶</option>
              </select>
            </div>
            <div class="field cnt-input">
              <label class="label-text">题量</label>
              <input v-model.number="genForm.count" type="number" min="1" max="15" class="input" />
            </div>
          </div>

          <div class="check-strip">
            <span class="label-text">生成题型：</span>
            <label class="chk-pill">
              <input type="checkbox" value="single_choice" v-model="genForm.question_types" />
              <span>单选题</span>
            </label>
            <label class="chk-pill">
              <input type="checkbox" value="multiple_choice" v-model="genForm.question_types" />
              <span>多选题</span>
            </label>
            <label class="chk-pill">
              <input type="checkbox" value="true_false" v-model="genForm.question_types" />
              <span>判断题</span>
            </label>
          </div>

          <div v-if="genErrorTip" class="callout callout-danger" role="alert">
            <span class="callout-icon" aria-hidden="true">!</span>
            <div class="block-body" style="font-size: 13px;">{{ genErrorTip }}</div>
          </div>

          <div style="display: flex; justify-content: flex-end; gap: 8px;">
            <button type="button" class="btn" @click="showAiGenModal = false">取消</button>
            <button
              type="button"
              class="btn btn-primary btn-sm"
              :disabled="generating || !genForm.video_id"
              @click="generateAiQuestions"
            >
              {{ generating ? '生成中...' : '开始智能出题' }}
            </button>
          </div>
        </div>
      </div>
    </div>

    <!-- 弹窗 2：手动新增试题 -->
    <div v-if="showManualForm" class="modal-backdrop" @click.self="showManualForm = false">
      <div class="popover-surface modal-wide" role="dialog" aria-modal="true" aria-label="手动新增试题">
        <div class="section-header">
          <h3 class="section-title">手动新增试题</h3>
          <button type="button" class="btn btn-sm" @click="showManualForm = false">关闭</button>
        </div>

        <div class="form-col">
          <div class="gen-row">
            <select v-model="manualForm.video_id" class="select" style="min-width: 190px; flex: 1;">
              <option value="">不限定关联视频</option>
              <option v-for="v in courseVideos" :key="v.id" :value="v.id">{{ v.title }}</option>
            </select>
            <select v-model="manualForm.question_type" class="select" style="width: 110px;" @change="onManualTypeChange">
              <option value="single_choice">单选题</option>
              <option value="multiple_choice">多选题</option>
              <option value="true_false">判断题</option>
            </select>
            <select v-model="manualForm.difficulty" class="select" style="width: 100px;">
              <option value="easy">基础</option>
              <option value="medium">中等</option>
              <option value="hard">进阶</option>
            </select>
            <input v-model="manualForm.knowledge_point" class="input" style="flex: 1; min-width: 130px;" placeholder="考查要点" />
          </div>

          <textarea v-model="manualForm.stem" class="textarea" rows="2" placeholder="输入题干内容..."></textarea>

          <div class="opt-editor-grid">
            <div v-for="opt in manualForm.options" :key="opt.key" class="opt-edit-line">
              <button
                type="button"
                class="btn btn-sm ans-pill"
                :class="{ 'ans-active': manualForm.answer.includes(opt.key) }"
                title="点击设为标准答案"
                @click="toggleAnswerKey(manualForm, opt.key)"
              >
                {{ manualForm.answer.includes(opt.key) ? `✓ ${opt.key}` : opt.key }}
              </button>
              <input v-model="opt.text" class="input" :placeholder="`选项 ${opt.key} 文本...`" />
            </div>
          </div>

          <input v-model="manualForm.explanation" class="input" placeholder="答案解析说明..." />

          <div v-if="manualErrorTip" class="callout callout-danger" role="alert">
            <span class="callout-icon" aria-hidden="true">!</span>
            <span>{{ manualErrorTip }}</span>
          </div>

          <div style="display: flex; justify-content: space-between; align-items: center;">
            <span class="label-text">当前标准答案：{{ manualForm.answer.join(',') }}</span>
            <div style="display: flex; gap: 8px;">
              <button type="button" class="btn" @click="showManualForm = false">取消</button>
              <button type="button" class="btn btn-primary btn-sm" :disabled="creatingManual || !manualForm.stem.trim()" @click="createManualQuestion">
                {{ creatingManual ? '保存中...' : '保存并入库' }}
              </button>
            </div>
          </div>
        </div>
      </div>
    </div>
    <!-- 弹窗 3：上报 AI 试题质量问题 -->
    <div v-if="showQualityModal" class="modal-backdrop" @click.self="showQualityModal = false">
      <div class="popover-surface modal-wide" role="dialog" aria-modal="true" aria-label="上报 AI 试题质量问题">
        <div class="section-header">
          <h3 class="section-title">上报 AI 试题质量问题</h3>
          <button type="button" class="btn btn-sm" @click="showQualityModal = false">关闭</button>
        </div>

        <div class="form-col">
          <div class="muted-text" style="font-size: 13px;">
            题目：{{ qualityTargetQuestion?.stem }}
          </div>
          <textarea
            v-model="qualityReason"
            class="textarea"
            rows="3"
            placeholder="请描述题目瑕疵（如题干表述歧义、标准答案有误、选项重合度过高等）..."
          ></textarea>
          <div v-if="qualityErrorTip" class="callout callout-danger" role="alert">
            <span class="callout-icon" aria-hidden="true">!</span>
            <span>{{ qualityErrorTip }}</span>
          </div>
          <div style="display: flex; justify-content: flex-end; gap: 8px;">
            <button type="button" class="btn" @click="showQualityModal = false">取消</button>
            <button
              type="button"
              class="btn btn-primary btn-sm"
              :disabled="submittingQuality || !qualityReason.trim()"
              @click="submitQuestionQuality"
            >
              {{ submittingQuality ? '提交中...' : '提交至质量评测样本池' }}
            </button>
          </div>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.qb-top-bar {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: var(--spacing-12);
  flex-wrap: wrap;
  margin-bottom: var(--spacing-16);
}

.qb-create-actions {
  display: flex;
  gap: 8px;
  flex-wrap: wrap;
}

.video-filter-box {
  border: 1px solid var(--color-hairline);
  border-radius: var(--radius-cards);
  background-color: var(--surface-subtle);
  padding: 10px 12px;
  margin-bottom: 12px;
}

.video-filter-header {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.video-filter-title-row {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  min-width: 0;
}

.video-filter-body {
  margin-top: 10px;
}

.video-filter-list {
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.video-filter-item {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 10px;
  width: 100%;
  padding: 7px 10px;
  border: 1px solid var(--color-hairline);
  border-radius: var(--radius-md);
  background-color: var(--surface-white-page);
  color: var(--color-ink);
  text-align: left;
  cursor: pointer;
  transition: border-color 140ms ease, background-color 140ms ease;
}

.video-filter-item:hover {
  background-color: var(--surface-sidebar);
}

.video-filter-item.active {
  border-color: var(--brand-500);
  background-color: var(--brand-100);
}

.video-filter-item-left {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
  flex: 1;
}

.video-filter-idx {
  font-size: var(--text-xs);
  color: var(--color-ink-muted);
  flex-shrink: 0;
  min-width: 44px;
}

.video-filter-name {
  font-size: var(--text-sm);
  font-weight: var(--font-weight-medium);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.video-filter-item-right {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-shrink: 0;
}

.modal-wide {
  width: min(640px, 100%);
  max-height: 88vh;
  overflow-y: auto;
}

.q-list {
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.q-card {
  padding: 14px 16px;
}

.q-stem-read {
  margin-top: 8px;
  font-weight: var(--font-weight-medium);
  font-size: 15px;
  line-height: 1.55;
}

.q-edit-drawer {
  margin-top: 12px;
  padding-top: 12px;
  border-top: 1px dashed var(--color-hairline);
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.tool-stack,
.form-col {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-12);
}

.gen-row {
  display: flex;
  align-items: flex-end;
  gap: var(--spacing-8);
  flex-wrap: wrap;
}

.check-strip {
  display: flex;
  align-items: center;
  gap: var(--spacing-8);
  flex-wrap: wrap;
}

.chk-pill {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  font-size: 12.5px;
  padding: 2px 8px;
  border: 1px solid var(--color-hairline);
  border-radius: var(--radius-pills);
  background-color: var(--surface-white-page);
  cursor: pointer;
}

.field {
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.diff-select {
  width: 115px;
}

.cnt-input {
  width: 72px;
}

.filter-bar {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: var(--spacing-8);
  flex-wrap: wrap;
  margin-bottom: var(--spacing-12);
  padding-bottom: var(--spacing-8);
  border-bottom: 1px solid var(--color-hairline);
}

.status-pills {
  display: flex;
  gap: 4px;
  flex-wrap: wrap;
}

.is-filter-on {
  background-color: var(--color-hover-grey);
  font-weight: var(--font-weight-semibold);
}

.q-top {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: var(--spacing-8);
  flex-wrap: wrap;
}

.q-badges,
.btn-row {
  display: flex;
  align-items: center;
  gap: var(--spacing-4);
  flex-wrap: wrap;
}

.opt-editor-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: var(--spacing-8);
}

@media (max-width: 640px) {
  .opt-editor-grid {
    grid-template-columns: 1fr;
  }
}

.opt-edit-line {
  display: flex;
  align-items: center;
  gap: 6px;
}

.ans-pill {
  border: 1px solid var(--color-hairline);
  min-width: 42px;
  font-family: var(--font-mono);
}

.ans-active {
  background-color: var(--color-ink);
  color: #ffffff;
  border-color: var(--color-ink);
}

.opt-summary {
  font-size: 13px;
  color: var(--color-ink-secondary);
}
</style>
