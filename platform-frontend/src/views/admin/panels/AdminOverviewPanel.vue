<script setup>
import { ref, computed, watch } from 'vue'
import { adminApi } from '../../../api/modules/admin'
import { formatStatus } from '../../../utils/labels'
import PaginationBar from '../../../components/PaginationBar.vue'
import { usePagination } from '../../../composables/usePagination'

const props = defineProps({
  overview: { type: Object, required: true },
  courses: { type: Array, default: () => [] },
  orgs: { type: Array, default: () => [] },
})
const emit = defineEmits(['notify'])

const sortMode = ref('popular') // popular | ai_active | dropout_risk
const exporting = ref(false)
const reportFilters = ref({
  startDate: '',
  endDate: '',
  courseId: '',
  classId: '',
})
const showDropoutList = ref(false)
const activeDropoutCourseId = ref('')
const loadingDropouts = ref(false)
const dropoutStudents = ref([])

async function toggleDropoutDetails(courseId = '') {
  if (showDropoutList.value && activeDropoutCourseId.value === courseId) {
    showDropoutList.value = false
    return
  }
  activeDropoutCourseId.value = courseId
  showDropoutList.value = true
  loadingDropouts.value = true
  try {
    const res = await adminApi.fetchDropoutWarnings({ courseId })
    dropoutStudents.value = res?.items || []
  } catch (err) {
    emit('notify', `加载弃学预警明细失败：${err.message}`)
  } finally {
    loadingDropouts.value = false
  }
}

const classFilterOptions = computed(() => {
  const opts = []
  const cid = reportFilters.value.courseId
  for (const cg of props.overview?.class_groups || []) {
    if (cid && cg.course_id !== cid) continue
    opts.push({
      id: cg.id,
      label: cg.course_title ? `${cg.course_title} · ${cg.name}` : cg.name,
    })
  }
  for (const o of props.orgs || []) {
    if (o.org_type === 'class') {
      opts.push({ id: o.id, label: `[组织] ${o.name}` })
    }
  }
  return opts
})

watch(
  () => reportFilters.value.courseId,
  () => {
    if (reportFilters.value.classId && !classFilterOptions.value.some((o) => o.id === reportFilters.value.classId)) {
      reportFilters.value.classId = ''
    }
  }
)

const sortedRankings = computed(() => {
  const list = [...(props.overview?.course_rankings || [])]
  if (sortMode.value === 'popular') {
    list.sort((a, b) => (b.enrolled_count || 0) - (a.enrolled_count || 0))
  } else if (sortMode.value === 'ai_active') {
    list.sort((a, b) => (b.ai_qa_count || 0) - (a.ai_qa_count || 0))
  } else if (sortMode.value === 'dropout_risk') {
    list.sort((a, b) => (b.dropout_risk_count || 0) - (a.dropout_risk_count || 0))
  }
  return list
})

async function handleExport(type) {
  if (exporting.value) return
  exporting.value = true
  try {
    if (type === 'xlsx') {
      await adminApi.downloadCoursesXlsx(reportFilters.value)
      emit('notify', '电子表格运营报表导出完成。')
    } else {
      await adminApi.downloadCoursesCsv(reportFilters.value)
      emit('notify', '纯文本运营报表导出完成。')
    }
  } catch (err) {
    emit('notify', `导出失败：${err.message}`)
  } finally {
    exporting.value = false
  }
}

const {
  page: rankPage,
  totalPages: rankTotalPages,
  totalItems: rankTotalItems,
  pagedItems: pagedRankings,
  setPage: setRankPage,
} = usePagination(() => sortedRankings.value, 8)
const {
  page: dropoutPage,
  totalPages: dropoutTotalPages,
  totalItems: dropoutTotalItems,
  pagedItems: pagedDropoutStudents,
  setPage: setDropoutPage,
} = usePagination(() => dropoutStudents.value, 8)
watch(sortMode, () => setRankPage(1))
</script>

<template>
  <div>
    <!-- 1. 核心运行指标 -->
    <section class="doc-section">
      <div class="section-header">
        <h2 class="section-title">核心运行指标</h2>
      </div>

      <div class="prop-grid">
        <div class="prop-cell">
          <div class="label-text">活跃用户 / 注册总数</div>
          <div class="prop-val">
            {{ overview.platform_metrics.active_users }}
            <small>/ {{ overview.platform_metrics.total_registered_users ?? overview.platform_metrics.total_users ?? overview.platform_metrics.active_users }} 人</small>
          </div>
        </div>
        <div class="prop-cell">
          <div class="label-text">视频观看总时长</div>
          <div class="prop-val">
            {{ overview.platform_metrics.watch_hours ?? 0 }} <small>小时</small>
          </div>
        </div>
        <div class="prop-cell">
          <div class="label-text">累计智能提问 / 题库量</div>
          <div class="prop-val">
            {{ overview.platform_metrics.ai_qa_count }} <small>/ {{ overview.platform_metrics.generated_questions }} 题</small>
          </div>
        </div>
        <div class="prop-cell">
          <div class="label-text">测验完成率 / 待审课</div>
          <div class="prop-val">
            {{ overview.platform_metrics.quiz_completion_rate_pct }}%
            <small>· 待审 {{ overview.platform_metrics.pending_course_reviews }} 门</small>
          </div>
        </div>
      </div>

      <div class="sub-metrics">
        <span class="badge">智能助教服务：{{ formatStatus(overview.ai_service_health?.status || 'healthy') }}</span>
        <span class="badge">待处理工单：{{ overview.platform_metrics.open_tickets ?? 0 }} 单</span>
        <span class="badge">待复核样本：{{ overview.platform_metrics.pending_quality_samples ?? 0 }} 条</span>
      </div>
    </section>

    <!-- 2. 多维条件过滤运营报表导出 -->
    <section class="doc-section">
      <div class="section-header">
        <h2 class="section-title">条件筛选运营报表导出</h2>
      </div>

      <div class="card export-card">
        <div class="export-filters">
          <div class="field">
            <label class="label-text">起始日期</label>
            <input v-model="reportFilters.startDate" type="date" class="input" />
          </div>
          <div class="field">
            <label class="label-text">截止日期</label>
            <input v-model="reportFilters.endDate" type="date" class="input" />
          </div>
          <div class="field">
            <label class="label-text">限定课程</label>
            <select v-model="reportFilters.courseId" class="select">
              <option value="">全部课程</option>
              <option v-for="c in courses" :key="c.id" :value="c.id">{{ c.title }}</option>
            </select>
          </div>
          <div class="field">
            <label class="label-text">限定班级</label>
            <select v-model="reportFilters.classId" class="select">
              <option value="">全部班级</option>
              <option v-for="cl in classFilterOptions" :key="cl.id" :value="cl.id">{{ cl.label }}</option>
            </select>
          </div>
        </div>

        <div class="export-actions">
          <button type="button" class="btn btn-primary btn-sm" :disabled="exporting" @click="handleExport('xlsx')">
            导出电子表格
          </button>
          <button type="button" class="btn btn-outline btn-sm" :disabled="exporting" @click="handleExport('csv')">
            导出纯文本报表
          </button>
          <button
            type="button"
            class="btn btn-sm"
            @click="reportFilters = { startDate: '', endDate: '', courseId: '', classId: '' }"
          >
            清空筛选
          </button>
        </div>
      </div>
    </section>

    <!-- 3. 课程排行看板 -->
    <section class="doc-section">
      <div class="section-header">
        <h2 class="section-title">课程活跃度与弃学预警排行</h2>
        <div class="sort-pills">
          <button
            type="button"
            class="btn btn-sm"
            :class="{ 'is-sort-active': sortMode === 'popular' }"
            @click="sortMode = 'popular'"
          >
            最受欢迎（选课数）
          </button>
          <button
            type="button"
            class="btn btn-sm"
            :class="{ 'is-sort-active': sortMode === 'ai_active' }"
            @click="sortMode = 'ai_active'"
          >
            智能提问最活跃
          </button>
          <button
            type="button"
            class="btn btn-sm"
            :class="{ 'is-sort-active': sortMode === 'dropout_risk' }"
            @click="sortMode = 'dropout_risk'"
          >
            弃学预警
          </button>
        </div>
      </div>

      <template v-if="sortedRankings.length">
        <div class="table-scroll">
          <table class="data-table">
            <thead>
              <tr>
                <th>课程名称</th>
                <th>状态</th>
                <th class="num-col">选课人数</th>
                <th class="num-col">智能提问</th>
                <th class="num-col">弃学预警</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="r in pagedRankings" :key="r.course_id">
                <td><strong>{{ r.title }}</strong></td>
                <td><span class="badge">{{ formatStatus(r.status) }}</span></td>
                <td class="num-col"><strong>{{ r.enrolled_count }}</strong></td>
                <td class="num-col">{{ r.ai_qa_count }}</td>
                <td class="num-col">
                  <button
                    type="button"
                    class="btn btn-sm"
                    :disabled="!r.dropout_risk_count"
                    @click="toggleDropoutDetails(r.course_id)"
                  >
                    <span class="badge" :class="{ 'badge-danger': r.dropout_risk_count > 0 }">
                      {{ r.dropout_risk_count }} 人
                    </span>
                  </button>
                </td>
              </tr>
            </tbody>
            </table>
          </div>
          <PaginationBar
            :page="rankPage"
            :total-pages="rankTotalPages"
            :total-items="rankTotalItems"
            unit-label="门"
            @update:page="setRankPage"
          />
        </template>
        <div v-else class="empty-state empty-state-compact">
          <div class="empty-state-title">当前暂无课程运行记录</div>
          <p class="empty-state-desc">课程上架并产生选课与学习行为后，将在此自动生成排行与预警统计。</p>
        </div>

      <div style="margin-top: 12px;">
        <button type="button" class="btn btn-outline btn-sm" @click="toggleDropoutDetails('')">
          {{ showDropoutList ? '收起全校弃学预警名单' : '查看全校低进度弃学预警学生明细（进度 < 20%）' }}
        </button>
      </div>

      <div v-if="showDropoutList" class="card" style="margin-top: 12px;">
        <p v-if="loadingDropouts" class="muted-text">正在检索低进度学生名单...</p>
        <template v-else-if="dropoutStudents.length">
          <div class="table-scroll">
            <table class="data-table">
            <thead>
              <tr>
                <th>学生姓名 / 账号</th>
                <th>所属课程</th>
                <th>教学班级</th>
                <th class="num-col">学习进度</th>
                <th>最近学习日期</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="stu in pagedDropoutStudents" :key="stu.enrollment_id">
                <td><strong>{{ stu.display_name }}</strong> <span class="label-text">({{ stu.username }})</span></td>
                <td>{{ stu.course_title }}</td>
                <td>{{ stu.class_name }}</td>
                <td class="num-col"><span class="badge badge-danger">{{ Math.round(stu.progress_pct || 0) }}%</span></td>
                <td>{{ stu.last_study_date || '暂无学习记录' }}</td>
              </tr>
            </tbody>
            </table>
          </div>
          <PaginationBar
            :page="dropoutPage"
            :total-pages="dropoutTotalPages"
            :total-items="dropoutTotalItems"
            unit-label="人"
            @update:page="setDropoutPage"
          />
        </template>
        <div v-else class="empty-state empty-state-compact">
          <div class="empty-state-title">暂无低进度弃学预警学生</div>
          <p class="empty-state-desc">当前所有在修学员进度均保持在 20% 及以上。</p>
        </div>
      </div>
    </section>
  </div>
</template>

<style scoped>
.prop-val {
  margin-top: var(--spacing-8);
  display: flex;
  align-items: baseline; /* Mixed font sizes baseline-aligned (§4.4) */
  gap: var(--spacing-4);
  flex-wrap: wrap;
  font-size: var(--text-xl);
  font-weight: var(--font-weight-semibold);
  line-height: 1.2;
}

.prop-val small {
  font-size: var(--text-label);
  font-weight: var(--font-weight-regular);
  color: var(--color-ink-muted);
}

.sub-metrics {
  display: flex;
  gap: var(--spacing-8);
  flex-wrap: wrap;
  margin-top: var(--spacing-16);
}

.export-card {
  background-color: var(--surface-white-page);
  display: flex;
  flex-direction: column;
  gap: var(--spacing-16);
}

.export-filters {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: var(--spacing-16);
}

@media (max-width: 680px) {
  .export-filters {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}

.field {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-4);
}

.export-actions,
.sort-pills {
  display: flex;
  align-items: center;
  gap: var(--spacing-8);
  flex-wrap: wrap;
}

.is-sort-active {
  background-color: var(--brand-100);
  color: var(--brand-700);
  font-weight: var(--font-weight-semibold);
}
</style>
