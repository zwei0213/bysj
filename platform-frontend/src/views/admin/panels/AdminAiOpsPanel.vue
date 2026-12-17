<script setup>
import { ref, computed, watch, onUnmounted } from 'vue'
import { adminApi } from '../../../api/modules/admin'
import { formatStatus, formatJobType, formatCapability, formatLocalDateTime, parseLocalDateBoundaryMs } from '../../../utils/labels'
import PaginationBar from '../../../components/PaginationBar.vue'
import { usePagination } from '../../../composables/usePagination'

const props = defineProps({
  aiJobs: { type: Array, required: true },
  aiIndexes: { type: Array, required: true },
  courses: { type: Array, default: () => [] },
  telemetry: { type: Object, default: null },
})
const emit = defineEmits(['notify', 'refresh'])

const localJobs = ref([])
const jobFilters = ref({
  status: '',
  courseId: '',
  startTime: '',
  endTime: '',
})
const queryingJobs = ref(false)

watch(
  () => props.aiJobs,
  (list) => {
    localJobs.value = [...(list || [])]
  },
  { immediate: true }
)

const courseTitleMap = computed(() => {
  const m = {}
  for (const c of props.courses || []) {
    m[c.id] = c.title
  }
  return m
})

const displayedJobs = computed(() => {
  const startMs = parseLocalDateBoundaryMs(jobFilters.value.startTime, false)
  const endMs = parseLocalDateBoundaryMs(jobFilters.value.endTime, true)
  const cid = jobFilters.value.courseId.trim().toLowerCase()

  return localJobs.value.filter((j) => {
    if (jobFilters.value.status && j.status !== jobFilters.value.status) return false
    if (cid) {
      const title = String(courseTitleMap.value[j.course_id] || '').toLowerCase()
      if (!String(j.course_id || '').toLowerCase().includes(cid) && !title.includes(cid)) return false
    }
    if (startMs || endMs) {
      const ts = Date.parse(j.created_at || j.updated_at || '')
      if (!Number.isNaN(ts)) {
        if (startMs && ts < startMs) return false
        if (endMs && ts > endMs) return false
      }
    }
    return true
  })
})

/**
 * 合并已建索引记录与全站课程列表，完整呈现 unindexed / indexing / ready / stale / failed 五种状态。
 */
const mergedIndexRows = computed(() => {
  const map = new Map()
  for (const ix of props.aiIndexes || []) {
    map.set(ix.course_id, {
      course_id: ix.course_id,
      course_title: ix.course_title || '',
      status: ix.status || 'ready',
      document_count: ix.document_count ?? 0,
      chunk_count: ix.chunk_count ?? 0,
    })
  }
  for (const c of props.courses || []) {
    if (map.has(c.id)) {
      const existing = map.get(c.id)
      if (!existing.course_title) existing.course_title = c.title
    } else {
      map.set(c.id, {
        course_id: c.id,
        course_title: c.title,
        status: 'unindexed',
        document_count: 0,
        chunk_count: 0,
      })
    }
  }
  return Array.from(map.values())
})

function indexStatusMeta(status) {
  const s = status || 'unindexed'
  if (s === 'ready') return { label: formatStatus('ready'), cls: '' }
  if (s === 'indexing' || s === 'building') return { label: formatStatus(s), cls: 'badge-link' }
  if (s === 'stale') return { label: formatStatus('stale'), cls: 'badge-danger' }
  if (s === 'unindexed') return { label: formatStatus('unindexed'), cls: 'badge-unindexed' }
  if (s === 'failed') return { label: formatStatus('failed'), cls: 'badge-danger' }
  return { label: formatStatus(s), cls: '' }
}

async function applyJobFilter() {
  queryingJobs.value = true
  try {
    const rawCourseKw = jobFilters.value.courseId.trim()
    const matchedCourse = (props.courses || []).find((c) => c.title === rawCourseKw || c.id === rawCourseKw)
    const looksLikeCourseId = /^crs_[A-Za-z0-9_-]+$/i.test(rawCourseKw)
    const res = await adminApi.fetchAiJobs({
      ...jobFilters.value,
      courseId: matchedCourse ? matchedCourse.id : (looksLikeCourseId ? rawCourseKw : ''),
    })
    localJobs.value = res.items || []
  } catch (err) {
    emit('notify', `查询任务队列失败：${err.message}`)
  } finally {
    queryingJobs.value = false
  }
}

function resetJobFilter() {
  jobFilters.value = { status: '', courseId: '', startTime: '', endTime: '' }
  applyJobFilter()
}

const refreshTimers = new Set()

function scheduleJobFilterRefresh() {
  const timerId = setTimeout(() => {
    refreshTimers.delete(timerId)
    applyJobFilter()
  }, 2500)
  refreshTimers.add(timerId)
}

onUnmounted(() => {
  for (const timerId of refreshTimers) {
    clearTimeout(timerId)
  }
  refreshTimers.clear()
})

async function handleRetry(jobId) {
  try {
    await adminApi.retryAiJob(jobId)
    emit('notify', `异步任务（编号：${jobId}）已进入后台重试队列，稍后可点击「刷新队列」查看进度。`)
    emit('refresh')
    scheduleJobFilterRefresh()
  } catch (err) {
    emit('notify', `任务重试失败：${err.message}`)
  }
}

async function handleRebuild(courseId) {
  try {
    await adminApi.rebuildAiIndex(courseId)
    emit('notify', `课程「${courseTitleMap.value[courseId] || courseId}」知识库索引已在后台异步重建中，稍后刷新查看进度。`)
    emit('refresh')
    scheduleJobFilterRefresh()
  } catch (err) {
    emit('notify', `重建知识库索引失败：${err.message}`)
  }
}

const {
  page: jobPage,
  totalPages: jobTotalPages,
  totalItems: jobTotalItems,
  pagedItems: pagedJobs,
  setPage: setJobPage,
} = usePagination(() => displayedJobs.value, 8)
const {
  page: indexPage,
  totalPages: indexTotalPages,
  totalItems: indexTotalItems,
  pagedItems: pagedIndexes,
  setPage: setIndexPage,
} = usePagination(() => mergedIndexRows.value, 8)
watch(() => [jobFilters.value.status, jobFilters.value.courseId, jobFilters.value.startTime, jobFilters.value.endTime], () => setJobPage(1))
</script>

<template>
  <div>
    <!-- 1. 智能异步任务监控队列 -->
    <section class="doc-section">
      <div class="section-header">
        <h2 class="section-title">智能异步任务监控队列</h2>
        <button type="button" class="btn btn-sm btn-outline" @click="applyJobFilter">刷新队列</button>
      </div>

      <div class="card filter-grid">
        <div class="field">
          <label class="label-text">任务状态</label>
          <select v-model="jobFilters.status" class="select" @change="applyJobFilter">
            <option value="">全部状态</option>
            <option value="queued">排队等待中</option>
            <option value="running">正在执行</option>
            <option value="succeeded">执行成功</option>
            <option value="failed">执行失败</option>
            <option value="cancelled">已取消</option>
            <option value="dead_letter">死信告警</option>
          </select>
        </div>
        <div class="field">
          <label class="label-text">课程筛选</label>
          <input
            v-model="jobFilters.courseId"
            list="ops-course-list"
            class="input"
            placeholder="输入课程名称或编号..."
            @keyup.enter="applyJobFilter"
          />
          <datalist id="ops-course-list">
            <option v-for="c in courses" :key="c.id" :value="c.id">{{ c.title }}</option>
          </datalist>
        </div>
        <div class="field">
          <label class="label-text">起始日期</label>
          <input v-model="jobFilters.startTime" type="date" class="input" />
        </div>
        <div class="field">
          <label class="label-text">截止日期</label>
          <input v-model="jobFilters.endTime" type="date" class="input" />
        </div>
        <div class="filter-btns">
          <button type="button" class="btn btn-primary btn-sm" :disabled="queryingJobs" @click="applyJobFilter">
            查询
          </button>
          <button type="button" class="btn btn-sm" @click="resetJobFilter">重置</button>
        </div>
      </div>

      <template v-if="displayedJobs.length">
        <div class="table-scroll" style="margin-top: 12px;">
          <table class="data-table">
            <thead>
              <tr>
                <th>任务编号 / 创建时间</th>
                <th>任务类型 / 关联课程</th>
                <th>执行状态</th>
                <th class="num-col">执行耗时 / 重试</th>
                <th>操作</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="j in pagedJobs" :key="j.job_id">
                <td>
                  <code>{{ j.job_id }}</code>
                  <div v-if="j.created_at" class="label-text">{{ formatLocalDateTime(j.created_at) }}</div>
                </td>
                <td>
                  <div>{{ formatJobType(j.job_type) }}</div>
                  <div class="label-text">{{ courseTitleMap[j.course_id] || (j.course_id === 'global' ? '全站全局' : j.course_id) }}</div>
                </td>
                <td>
                  <span class="badge" :class="{ 'badge-danger': j.status === 'failed' || j.status === 'dead_letter', 'badge-warning': j.status === 'cancelled', 'badge-link': j.status === 'running', 'badge-success': j.status === 'succeeded' }">
                    {{ formatStatus(j.status) }}
                  </span>
                  <div v-if="j.error_message" class="err-msg">{{ j.error_message }}</div>
                </td>
                <td class="num-col">{{ j.duration_ms || 0 }} 毫秒 · {{ j.retry_count ?? 0 }} 次</td>
                <td>
                  <button
                    v-if="j.status === 'failed' || j.status === 'cancelled' || j.status === 'dead_letter'"
                    type="button"
                    class="btn btn-outline btn-sm"
                    @click="handleRetry(j.job_id)"
                  >
                    一键重试
                  </button>
                  <span v-else class="label-text">正常</span>
                </td>
              </tr>
            </tbody>
            </table>
          </div>
          <PaginationBar
            :page="jobPage"
            :total-pages="jobTotalPages"
            :total-items="jobTotalItems"
            unit-label="条"
            @update:page="setJobPage"
          />
        </template>
        <div v-else class="empty-state empty-state-compact" style="margin-top: 12px;">
          <div class="empty-state-title">未查询到异步任务记录</div>
          <p class="empty-state-desc">调整状态、课程或时间范围，或点击「重置」查看全部任务队列。</p>
        </div>
    </section>

    <!-- 2. 课程知识库索引健康度 -->
    <section class="doc-section">
      <div class="section-header">
        <h2 class="section-title">课程知识库索引健康度</h2>
      </div>

      <template v-if="mergedIndexRows.length">
        <div class="table-scroll">
          <table class="data-table">
            <thead>
              <tr>
                <th>课程名称</th>
                <th>索引健康状态</th>
                <th class="num-col">文档数 / 切片数</th>
                <th>操作</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="ix in pagedIndexes" :key="ix.course_id">
                <td>
                  <div v-if="ix.course_title"><strong>{{ ix.course_title }}</strong></div>
                  <code v-else>{{ ix.course_id }}</code>
                </td>
                <td>
                  <span class="badge" :class="indexStatusMeta(ix.status).cls">
                    {{ indexStatusMeta(ix.status).label }}
                  </span>
                </td>
                <td class="num-col">{{ ix.document_count }} 篇 / {{ ix.chunk_count }} 块</td>
                <td>
                  <button type="button" class="btn btn-sm btn-outline" @click="handleRebuild(ix.course_id)">
                    {{ ix.status === 'unindexed' ? '初始化索引' : '重建索引' }}
                  </button>
                </td>
              </tr>
            </tbody>
            </table>
          </div>
          <PaginationBar
            :page="indexPage"
            :total-pages="indexTotalPages"
            :total-items="indexTotalItems"
            unit-label="门"
            @update:page="setIndexPage"
          />
        </template>
        <div v-else class="empty-state empty-state-compact">
          <div class="empty-state-title">暂无课程与检索索引记录</div>
        </div>
      </section>

      <!-- 3. 模型算力遥测统计 -->
      <section class="doc-section" v-if="telemetry">
        <div class="section-header">
          <h2 class="section-title">模型调用耗时与用量拆解</h2>
        </div>

        <div v-if="telemetry.by_capability?.length" class="table-scroll">
          <table class="data-table">
            <thead>
              <tr>
                <th>能力模块</th>
                <th class="num-col">调用次数</th>
                <th class="num-col">平均耗时</th>
                <th class="num-col">累计词元消耗</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="cap in telemetry.by_capability" :key="cap.capability">
                <td>{{ formatCapability(cap.capability) }}</td>
                <td class="num-col">{{ cap.call_count }} 次</td>
                <td class="num-col">{{ cap.avg_latency_ms }} 毫秒</td>
                <td class="num-col">{{ cap.total_tokens }}</td>
              </tr>
            </tbody>
          </table>
        </div>
        <div v-else class="empty-state empty-state-compact">
          <div class="empty-state-title">暂无模型调用遥测记录</div>
        </div>
      </section>
  </div>
</template>

<style scoped>
.filter-grid {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr)) auto;
  gap: var(--spacing-16);
  align-items: end;
  background-color: var(--surface-white-page);
}

@media (max-width: 720px) {
  .filter-grid {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}

.field {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-4);
}

.filter-btns {
  display: flex;
  gap: var(--spacing-8);
}

.badge-unindexed {
  background-color: transparent;
  border: 1px dashed var(--color-ink-subtle);
  color: var(--color-ink-muted);
}

.err-msg {
  margin-top: 2px;
  font-size: var(--text-label);
  color: var(--color-marker-red);
}
</style>
