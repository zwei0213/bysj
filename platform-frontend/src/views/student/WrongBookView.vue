<script setup>
import { ref, computed, onMounted, onUnmounted } from 'vue'
import { useRouter } from 'vue-router'
import { studentApi } from '../../api/modules/student'
import QuizRunnerModal from '../../components/QuizRunnerModal.vue'

const router = useRouter()
const records = ref([])
const courseOptions = ref([])
const loading = ref(true)
const startingQuiz = ref(false)
const errorTip = ref('')
const filterCourseId = ref('')
const filterTopic = ref('')
const hideMastered = ref(false)
const expandedIds = ref(new Set())
const savingNoteId = ref('')
const savedNoteId = ref('')
const activeQuiz = ref(null)
const activeQuizCourseId = ref('')
const quizDirty = ref(false)
let searchTimer = null
let savedNoteTimer = null

const unmasteredCount = computed(() => records.value.filter((r) => !r.is_mastered).length)

function toggleExpand(id) {
  const next = new Set(expandedIds.value)
  if (next.has(id)) next.delete(id)
  else next.add(id)
  expandedIds.value = next
}

function toggleExpandAll() {
  if (expandedIds.value.size === records.value.length) {
    expandedIds.value = new Set()
  } else {
    expandedIds.value = new Set(records.value.map((r) => r.id))
  }
}

function onKeywordInput() {
  if (searchTimer) clearTimeout(searchTimer)
  searchTimer = setTimeout(() => {
    loadWrongBook()
  }, 300)
}

const courseTitleMap = computed(() => {
  const map = {}
  for (const c of courseOptions.value) {
    map[c.id] = c.title
  }
  return map
})

const targetCourseId = computed(() => {
  return filterCourseId.value || records.value[0]?.course_id || ''
})

async function loadCourseList() {
  try {
    const [dash, catalog] = await Promise.all([
      studentApi.fetchDashboard().catch(() => null),
      studentApi.fetchCourses().catch(() => ({ items: [] })),
    ])
    const seen = new Map()
    for (const ec of dash?.enrolled_courses || []) {
      seen.set(ec.course_id, { id: ec.course_id, title: ec.title })
    }
    for (const c of catalog?.items || []) {
      if (!seen.has(c.id)) seen.set(c.id, { id: c.id, title: c.title })
    }
    courseOptions.value = Array.from(seen.values())
  } catch {
    courseOptions.value = []
  }
}

async function loadWrongBook() {
  loading.value = true
  errorTip.value = ''
  try {
    const res = await studentApi.fetchWrongQuestions({
      courseId: filterCourseId.value,
      knowledgePoint: filterTopic.value,
      includeMastered: !hideMastered.value,
    })
    records.value = res.items || []
    // 补充任何仅存在于错题记录中的课程选项
    for (const r of records.value) {
      if (r.course_id && !courseOptions.value.some((c) => c.id === r.course_id)) {
        courseOptions.value.push({ id: r.course_id, title: r.course_title || '在修课程' })
      }
    }
  } catch (err) {
    errorTip.value = err.message || '加载错题记录失败'
  } finally {
    loading.value = false
  }
}

async function toggleMastered(item) {
  errorTip.value = ''
  try {
    const res = await studentApi.patchWrongQuestion(item.id, {
      is_mastered: !item.is_mastered,
      review_note: item.review_note,
    })
    item.is_mastered = res.is_mastered
  } catch (err) {
    errorTip.value = err.message || '更新错题掌握状态失败'
  }
}

async function saveNote(item) {
  if (!item?.id || savingNoteId.value === item.id) return
  savingNoteId.value = item.id
  try {
    await studentApi.patchWrongQuestion(item.id, { review_note: item.review_note })
    savedNoteId.value = item.id
    if (savedNoteTimer) clearTimeout(savedNoteTimer)
    savedNoteTimer = setTimeout(() => {
      if (savedNoteId.value === item.id) savedNoteId.value = ''
      savedNoteTimer = null
    }, 1800)
  } catch (err) {
    errorTip.value = err.message || '保存复盘笔记失败'
  } finally {
    savingNoteId.value = ''
  }
}

async function removeWrongQuestion(item) {
  if (!item?.id) return
  errorTip.value = ''
  try {
    await studentApi.deleteWrongQuestion(item.id)
    records.value = records.value.filter((r) => r.id !== item.id)
  } catch (err) {
    errorTip.value = err.message || '删除错题记录失败'
  }
}

/**
 * 模式 1：原错题重做 (session_type: 'wrong_retry', wrong_record_ids: [...])
 */
async function startOriginalWrongRetry() {
  const cid = targetCourseId.value
  if (!cid || startingQuiz.value) return
  startingQuiz.value = true
  errorTip.value = ''
  try {
    const courseRecords = records.value.filter((r) => r.course_id === cid)
    const unmastered = courseRecords.filter((r) => !r.is_mastered)
    const picked = (unmastered.length ? unmastered : courseRecords).slice(0, 10)
    const wrongIds = picked.map((r) => r.id)

    activeQuizCourseId.value = cid
    activeQuiz.value = await studentApi.startQuizSession(cid, {
      session_type: 'wrong_retry',
      wrong_record_ids: wrongIds,
      count: Math.max(1, wrongIds.length),
    })
  } catch (err) {
    errorTip.value = err.message || '发起原错题重做失败'
  } finally {
    startingQuiz.value = false
  }
}

/**
 * 模式 2：AI 举一反三变式测验 (session_type: 'personalized')
 */
async function startVariantPractice() {
  const cid = targetCourseId.value
  if (!cid || startingQuiz.value) return
  startingQuiz.value = true
  errorTip.value = ''
  try {
    activeQuizCourseId.value = cid
    activeQuiz.value = await studentApi.startQuizSession(cid, {
      session_type: 'personalized',
      count: 3,
    })
  } catch (err) {
    errorTip.value = err.message || '发起智能变式测验失败'
  } finally {
    startingQuiz.value = false
  }
}

function jumpToChapter(courseId, chapterId) {
  const cid = courseId || activeQuizCourseId.value || targetCourseId.value
  if (!cid || !chapterId) return
  activeQuiz.value = null
  router.push({
    path: `/student/courses/${cid}`,
    query: { chapterId },
  })
}

const hasActiveFilters = computed(() => Boolean(filterCourseId.value || filterTopic.value.trim() || hideMastered.value))

async function resetWrongFilters() {
  filterCourseId.value = ''
  filterTopic.value = ''
  hideMastered.value = false
  await loadWrongBook()
}

onMounted(async () => {
  await Promise.all([loadCourseList(), loadWrongBook()])
})

onUnmounted(() => {
  if (searchTimer) {
    clearTimeout(searchTimer)
    searchTimer = null
  }
  if (savedNoteTimer) {
    clearTimeout(savedNoteTimer)
    savedNoteTimer = null
  }
})
</script>

<template>
  <article class="doc-page">
    <header class="doc-header wb-header">
      <div class="wb-title-row">
        <div>
          <h1 class="doc-display">错题本</h1>
          <p class="doc-subtitle" style="margin-top: 6px;">
            <template v-if="loading">正在同步错题记录...</template>
            <template v-else-if="records.length">
              当前筛选共 <strong>{{ records.length }}</strong> 道错题，其中 <strong>{{ unmasteredCount }}</strong> 道待复习巩固
            </template>
            <template v-else>暂无符合条件的错题记录，继续保持！</template>
          </p>
        </div>

        <div v-if="records.length" class="practice-actions">
          <button
            type="button"
            class="btn btn-outline btn-sm"
            :disabled="startingQuiz"
            title="从当前课程的错题中抽取原题重做"
            @click="startOriginalWrongRetry"
          >
            原错题重做
          </button>
          <button
            type="button"
            class="btn btn-primary btn-sm"
            :disabled="startingQuiz"
            title="根据薄弱知识点智能生成举一反三变式题"
            @click="startVariantPractice"
          >
            {{ startingQuiz ? '准备试卷中...' : '开始智能变式测验' }}
          </button>
        </div>
      </div>

      <div v-if="records.length || hasActiveFilters" class="toolbar-line">
        <select v-model="filterCourseId" class="select course-filter-select" aria-label="按课程筛选" @change="loadWrongBook">
          <option value="">全部课程</option>
          <option v-for="c in courseOptions" :key="c.id" :value="c.id">{{ c.title }}</option>
        </select>

        <input
          v-model="filterTopic"
          class="input filter-input"
          placeholder="搜索知识点关键词..."
          aria-label="按知识点关键词筛选"
          @input="onKeywordInput"
          @keyup.enter="loadWrongBook"
        />

        <label class="chk-label">
          <input type="checkbox" v-model="hideMastered" @change="loadWrongBook" />
          <span>仅看未掌握</span>
        </label>

        <button
          v-if="records.length"
          type="button"
          class="btn btn-sm btn-link"
          style="margin-left: auto;"
          @click="toggleExpandAll"
        >
          {{ expandedIds.size === records.length ? '全部收起' : '全部展开解析' }}
        </button>
      </div>
    </header>

    <div v-if="errorTip" class="callout callout-danger doc-section" role="alert">
      <span class="callout-icon" aria-hidden="true">!</span>
      <span>{{ errorTip }}</span>
    </div>

    <p v-if="loading" class="muted-text">正在读取错题归档...</p>

    <section v-else class="doc-section">
      <div v-if="records.length" class="wrong-stack">
        <div
          v-for="item in records"
          :key="item.id"
          class="card wrong-card"
          :class="{ 'is-mastered': item.is_mastered }"
        >
          <div class="wrong-head">
            <div class="meta-tags">
              <span v-if="!filterCourseId && courseTitleMap[item.course_id]" class="badge">{{ courseTitleMap[item.course_id] }}</span>
              <span class="badge badge-link">{{ item.knowledge_point }}</span>
              <span class="badge badge-danger">误答 {{ item.wrong_count }} 次</span>
              <span class="badge" :class="item.is_mastered ? 'badge-success' : 'badge-warning'">
                {{ item.is_mastered ? '已掌握' : '待复习' }}
              </span>
            </div>

            <div class="wrong-card-actions">
              <button type="button" class="btn btn-sm btn-outline" @click="toggleMastered(item)">
                {{ item.is_mastered ? '标为待复习' : '标为已掌握' }}
              </button>
              <button type="button" class="btn btn-sm" @click="toggleExpand(item.id)">
                {{ expandedIds.has(item.id) ? '收起解析 ▴' : '查看解析与笔记 ▾' }}
              </button>
            </div>
          </div>

          <div
            class="stem-text stem-clickable"
            role="button"
            tabindex="0"
            @click="toggleExpand(item.id)"
            @keydown.enter="toggleExpand(item.id)"
          >
            {{ item.question?.stem }}
          </div>

          <div v-if="item.review_note && !expandedIds.has(item.id)" class="note-preview-chip">
            笔记：{{ item.review_note }}
          </div>

          <!-- 展开详情态：选项、答案解析、复盘笔记与关联/删除操作 -->
          <div v-if="expandedIds.has(item.id)" class="wrong-detail-drawer">
            <div v-if="item.question?.options?.length" class="opt-list">
              <div v-for="opt in item.question.options" :key="opt.key" class="opt-line">
                <strong>{{ opt.key }}.</strong>
                <span>{{ opt.text }}</span>
              </div>
            </div>

            <div class="callout" style="margin-top: 10px;">
              <span class="callout-icon" aria-hidden="true">
                <svg class="icon-16" viewBox="0 0 16 16"><circle cx="8" cy="8" r="6"/><path d="M8 7v4M8 5h.01" stroke-linecap="round"/></svg>
              </span>
              <div>
                <div>
                  上次作答：<code>{{ (item.last_wrong_answer || []).join(',') || '未选' }}</code>
                  · 标准答案：<strong>{{ (item.question?.answer || []).join(',') }}</strong>
                </div>
                <div class="muted-text" style="margin-top: 4px;">解析：{{ item.question?.explanation || '暂无解析' }}</div>
              </div>
            </div>

            <div class="note-row">
              <input
                v-model="item.review_note"
                class="input note-input"
                placeholder="补充错因复盘笔记（回车或失焦自动保存）..."
                @blur="saveNote(item)"
                @keyup.enter="saveNote(item)"
              />
              <span v-if="savingNoteId === item.id" class="label-text">保存中...</span>
              <span v-else-if="savedNoteId === item.id" class="label-text" style="color: var(--color-success);">✓ 已保存</span>
            </div>

            <div class="detail-footer-actions">
              <button
                v-if="item.question?.chapter_id"
                type="button"
                class="btn btn-sm btn-link"
                @click="jumpToChapter(item.course_id, item.question.chapter_id)"
              >
                回看关联视频章节 →
              </button>
              <button
                type="button"
                class="btn btn-sm btn-danger"
                style="margin-left: auto;"
                @click="removeWrongQuestion(item)"
              >
                移出错题本
              </button>
            </div>
          </div>
        </div>
      </div>

      <div v-else class="empty-state">
        <div class="empty-state-icon" aria-hidden="true">
          <svg viewBox="0 0 24 24"><path d="M9 12l2 2 4-4M12 22c5.523 0 10-4.477 10-10S17.523 2 12 2 2 6.477 2 12s4.477 10 10 10z" stroke-linecap="round" stroke-linejoin="round"/></svg>
        </div>
        <div class="empty-state-title">
          {{ hasActiveFilters ? '没有匹配当前筛选条件的错题' : '错题本目前为空' }}
        </div>
        <p class="empty-state-desc">
          {{ hasActiveFilters ? '尝试清空关键词或切换课程筛选，查看全部归档错题。' : '随堂测验与自测中答错的题目会自动归档到这里，支持随时重做与智能举一反三。' }}
        </p>
        <div class="empty-state-actions">
          <button v-if="hasActiveFilters" type="button" class="btn btn-outline" @click="resetWrongFilters">
            清空筛选条件
          </button>
          <button v-else type="button" class="btn btn-primary" @click="router.push('/student')">
            返回今日学习 →
          </button>
        </div>
      </div>
    </section>

    <QuizRunnerModal
      v-if="activeQuiz"
      :session="activeQuiz"
      @close="activeQuiz = null; if (quizDirty) { quizDirty = false; loadWrongBook() }"
      @submitted="quizDirty = true"
      @jump-chapter="(chapterId) => jumpToChapter(activeQuizCourseId, chapterId)"
    />
  </article>
</template>

<style scoped>
.wb-title-row {
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  gap: var(--spacing-16);
  flex-wrap: wrap;
}

.toolbar-line {
  display: flex;
  align-items: center;
  gap: var(--spacing-12);
  flex-wrap: wrap;
  margin-top: var(--spacing-16);
}

.course-filter-select {
  width: auto;
  min-width: 180px;
}

.filter-input {
  width: 220px;
}

.chk-label {
  display: inline-flex;
  align-items: center;
  gap: var(--spacing-8);
  font-size: var(--text-sm);
  color: var(--color-ink-secondary);
  cursor: pointer;
}

.practice-actions {
  display: flex;
  gap: var(--spacing-8);
  flex-wrap: wrap;
  align-items: center;
}

.wrong-stack {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-16);
}

.wrong-card {
  padding: var(--spacing-20);
}

.wrong-card.is-mastered {
  background-color: var(--surface-subtle);
  opacity: 0.85;
}

.wrong-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: var(--spacing-12);
  flex-wrap: wrap;
}

.wrong-card-actions {
  display: flex;
  align-items: center;
  gap: var(--spacing-8);
}

.meta-tags {
  display: flex;
  align-items: center;
  gap: var(--spacing-8);
  flex-wrap: wrap;
}

.stem-text {
  font-weight: var(--font-weight-medium);
  font-size: var(--text-body-lg);
  margin-top: var(--spacing-12);
  line-height: 1.55;
  max-width: 68ch;
}

.stem-clickable {
  cursor: pointer;
}

.stem-clickable:hover {
  color: var(--color-brand);
}

.note-preview-chip {
  margin-top: var(--spacing-8);
  font-size: var(--text-label);
  color: var(--color-ink-secondary);
  background: var(--surface-sidebar);
  padding: 4px 10px;
  border-radius: var(--radius-md);
  display: inline-block;
}

.wrong-detail-drawer {
  margin-top: var(--spacing-16);
  padding-top: var(--spacing-16);
  border-top: 1px dashed var(--color-hairline);
}

.opt-list {
  display: flex;
  flex-direction: column;
  gap: 4px;
  color: var(--color-ink-secondary);
}

.opt-line {
  display: flex;
  gap: var(--spacing-8);
  padding: 2px 0;
}

.note-row {
  display: flex;
  align-items: center;
  gap: var(--spacing-8);
  margin-top: 12px;
}

.note-input {
  flex: 1;
}

.detail-footer-actions {
  display: flex;
  align-items: center;
  gap: var(--spacing-8);
  margin-top: 10px;
}
</style>
