<script setup>
import { ref, computed, watch, onMounted, onUnmounted } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { commonApi } from '../../api/modules/common'
import { teacherApi } from '../../api/modules/teacher'
import { formatStatus } from '../../utils/labels'
import OutlineCalibrationPanel from './panels/OutlineCalibrationPanel.vue'
import CourseResourcesPanel from './panels/CourseResourcesPanel.vue'
import QuestionBankPanel from './panels/QuestionBankPanel.vue'
import TeacherOpsAnalyticsPanel from './panels/TeacherOpsAnalyticsPanel.vue'

const route = useRoute()
const router = useRouter()
const VALID_TABS = new Set(['outline', 'resources', 'questions', 'operations'])
const activeTab = ref(VALID_TABS.has(String(route.query.tab || '')) ? String(route.query.tab) : 'outline')
const courses = ref([])
const loading = ref(true)
const selectedCourseId = ref('')
const statusMsg = ref('')
const categoryOptions = ref([])
const showCreateCourseModal = ref(false)
const createCourseErrorTip = ref('')
const creatingCourse = ref(false)
const newCourse = ref({ title: '', subtitle: '', category: '', description: '', submit_for_review: true })

const TAB_TITLES = {
  outline: '提纲校准与版本',
  resources: '课程与资料管理',
  questions: '题库审阅与管理',
  operations: '答疑与学情分析',
}

const currentCourse = computed(() => courses.value.find((c) => c.id === selectedCourseId.value) || null)

function switchTab(tab) {
  if (!VALID_TABS.has(tab)) return
  activeTab.value = tab
  if (route.query.tab !== tab) {
    router.replace({ path: '/teacher', query: { ...route.query, tab } })
  }
}

watch(
  () => route.query.tab,
  (val) => {
    const next = String(val || 'outline')
    if (VALID_TABS.has(next) && activeTab.value !== next) {
      activeTab.value = next
    }
  }
)

let toastTimer = null

function toast(msg) {
  statusMsg.value = msg
  if (toastTimer) clearTimeout(toastTimer)
  toastTimer = setTimeout(() => {
    if (statusMsg.value === msg) statusMsg.value = ''
    toastTimer = null
  }, 3400)
}

async function loadCourses() {
  loading.value = true
  try {
    const res = await teacherApi.fetchCourses()
    courses.value = res.items || []
    if (selectedCourseId.value && !courses.value.some((c) => c.id === selectedCourseId.value)) {
      selectedCourseId.value = courses.value[0]?.id || ''
    } else if (!selectedCourseId.value && courses.value.length) {
      selectedCourseId.value = courses.value[0].id
    }
    if (!courses.value.length) {
      switchTab('resources')
    }
  } catch (err) {
    toast(`加载授课课程列表失败：${err.message || '请稍后重试'}`)
  } finally {
    loading.value = false
  }
}

async function loadCategories() {
  try {
    const res = await commonApi.fetchCategories()
    const items = res?.items || (Array.isArray(res) ? res : [])
    const names = items.map((c) => (typeof c === 'string' ? c : (c.name || c.title))).filter(Boolean)
    if (names.length) categoryOptions.value = Array.from(new Set([...names, ...categoryOptions.value]))
  } catch {
    // 保留默认分类
  }
}

function openCreateCourseModal() {
  createCourseErrorTip.value = ''
  showCreateCourseModal.value = true
}

async function createCourse(submitForReview = true) {
  if (newCourse.value.title.trim().length < 2 || creatingCourse.value) return
  creatingCourse.value = true
  createCourseErrorTip.value = ''
  try {
    const res = await teacherApi.createCourse({ ...newCourse.value, submit_for_review: submitForReview })
    newCourse.value = { title: '', subtitle: '', category: '', description: '', submit_for_review: true }
    showCreateCourseModal.value = false
    toast(submitForReview ? `课程《${res.title}》已创建并提交审核。` : `课程《${res.title}》已存为草稿。`)
    await loadCourses()
    if (res?.id) selectedCourseId.value = res.id
    if (activeTab.value !== 'resources') switchTab('resources')
  } catch (err) {
    createCourseErrorTip.value = err.message || '课程创建失败'
  } finally {
    creatingCourse.value = false
  }
}

onMounted(() => {
  loadCourses()
  loadCategories()
})
onUnmounted(() => {
  if (toastTimer) {
    clearTimeout(toastTimer)
    toastTimer = null
  }
})
</script>

<template>
  <article class="doc-page">
    <header class="doc-header">
      <div class="studio-header-row">
        <div>
          <div class="label-text">教师教学工作台</div>
          <h1 class="doc-display" style="margin-top: 4px;">{{ TAB_TITLES[activeTab] || '教师教学工作台' }}</h1>
        </div>

        <div class="studio-header-actions">
          <div class="course-picker-bar" v-if="courses.length">
            <label class="label-text" for="studio-course-select">当前课程</label>
            <select id="studio-course-select" v-model="selectedCourseId" class="select course-select">
              <option v-for="c in courses" :key="c.id" :value="c.id">
                {{ c.title }}（{{ formatStatus(c.status) }}）
              </option>
            </select>
          </div>
          <button
            type="button"
            class="btn btn-primary btn-sm"
            @click="openCreateCourseModal"
          >
            + 开设新课程
          </button>
        </div>
      </div>
    </header>

    <div v-if="statusMsg" class="callout" style="margin-bottom: 24px;" role="status">
      <span class="callout-icon" aria-hidden="true">✓</span>
      <span>{{ statusMsg }}</span>
    </div>

    <div class="tabs-bar">
      <button type="button" class="tab-pill" :class="{ active: activeTab === 'outline' }" @click="switchTab('outline')">
        提纲校准
      </button>
      <button type="button" class="tab-pill" :class="{ active: activeTab === 'resources' }" @click="switchTab('resources')">
        课程与资料
      </button>
      <button type="button" class="tab-pill" :class="{ active: activeTab === 'questions' }" @click="switchTab('questions')">
        题库与测验
      </button>
      <button type="button" class="tab-pill" :class="{ active: activeTab === 'operations' }" @click="switchTab('operations')">
        答疑与学情
        <span v-if="currentCourse?.pending_unanswered_count > 0" class="badge badge-danger" style="margin-left: 4px;">
          {{ currentCourse.pending_unanswered_count }}
        </span>
      </button>
    </div>

    <p v-if="loading" class="muted-text">正在读取授课课程列表...</p>

    <template v-else>
      <OutlineCalibrationPanel
        v-if="activeTab === 'outline' && currentCourse"
        :course="currentCourse"
        @notify="toast"
        @refresh-courses="loadCourses"
      />

      <div v-else-if="activeTab === 'outline' && !currentCourse" class="empty-state">
        <div class="empty-state-icon" aria-hidden="true">
          <svg viewBox="0 0 24 24"><path d="M12 5v14M5 12h14" stroke-linecap="round" stroke-linejoin="round"/></svg>
        </div>
        <div class="empty-state-title">尚未创建任何课程</div>
        <p class="empty-state-desc">前往「课程与资料」创建您的第一门课程并上传授课视频，即可开启智能提纲校准。</p>
        <div class="empty-state-actions">
          <button type="button" class="btn btn-primary" @click="openCreateCourseModal">
            + 开设第一门课程
          </button>
        </div>
      </div>

      <CourseResourcesPanel
        v-else-if="activeTab === 'resources'"
        :course="currentCourse"
        @notify="toast"
        @refresh-courses="loadCourses"
        @switch-outline="switchTab('outline')"
        @open-create-course="openCreateCourseModal"
      />

      <QuestionBankPanel
        v-else-if="activeTab === 'questions' && selectedCourseId"
        :course-id="selectedCourseId"
        :course="currentCourse"
        @notify="toast"
      />

      <TeacherOpsAnalyticsPanel
        v-else-if="activeTab === 'operations' && selectedCourseId"
        :course-id="selectedCourseId"
        @notify="toast"
      />

      <div v-else class="empty-state">
        <div class="empty-state-title">请先创建或选择一门课程</div>
        <p class="empty-state-desc">在「课程与资料」中建立课程后，即可使用题库管理与学情分析功能。</p>
        <div class="empty-state-actions">
          <button type="button" class="btn btn-primary" @click="openCreateCourseModal">
            + 开设新课程
          </button>
        </div>
      </div>
    </template>

    <!-- 全局弹窗：开设新课程 -->
    <div v-if="showCreateCourseModal" class="modal-backdrop" @click.self="showCreateCourseModal = false">
      <div class="popover-surface modal-wide" role="dialog" aria-modal="true" aria-label="开设新课程">
        <div class="section-header">
          <h3 class="section-title">开设新课程</h3>
          <button type="button" class="btn btn-sm" @click="showCreateCourseModal = false">关闭</button>
        </div>

        <div class="form-col">
          <input v-model="newCourse.title" class="input" placeholder="新课程名称" />
          <input v-model="newCourse.subtitle" class="input" placeholder="副标题或适用年级专业" />
          <input v-model="newCourse.category" list="studio-cat-list" class="input" placeholder="学科分类" />
          <datalist id="studio-cat-list">
            <option v-for="c in categoryOptions" :key="c" :value="c" />
          </datalist>
          <textarea v-model="newCourse.description" class="textarea" rows="3" placeholder="课程简介与教学目标..."></textarea>
          <div v-if="createCourseErrorTip" class="callout callout-danger" role="alert">
            <span class="callout-icon" aria-hidden="true">!</span>
            <span>{{ createCourseErrorTip }}</span>
          </div>
          <div style="display: flex; gap: 8px; flex-wrap: wrap; justify-content: flex-end;">
            <button type="button" class="btn btn-outline" :disabled="creatingCourse || newCourse.title.trim().length < 2" @click="createCourse(false)">
              创建并存为草稿
            </button>
            <button type="button" class="btn btn-primary" :disabled="creatingCourse || newCourse.title.trim().length < 2" @click="createCourse(true)">
              {{ creatingCourse ? '提交中...' : '创建课程并提交审核' }}
            </button>
          </div>
        </div>
      </div>
    </div>
  </article>
</template>

<style scoped>
.studio-header-row {
  display: flex;
  justify-content: space-between;
  align-items: flex-end;
  gap: var(--spacing-16);
  flex-wrap: wrap;
}

.studio-header-actions {
  display: flex;
  align-items: center;
  gap: var(--spacing-12);
  flex-wrap: wrap;
}

.course-picker-bar {
  display: flex;
  align-items: center;
  gap: var(--spacing-8);
  flex-wrap: wrap;
}

.course-select {
  width: auto;
  min-width: 240px;
  max-width: 100%;
}

.modal-wide {
  width: min(640px, 100%);
  max-height: 88vh;
  overflow-y: auto;
}

.form-col {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-12);
}
</style>
