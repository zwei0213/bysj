<script setup>
import { ref, watch, onMounted, onUnmounted } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { adminApi } from '../../api/modules/admin'
import AdminOverviewPanel from './panels/AdminOverviewPanel.vue'
import AdminAiOpsPanel from './panels/AdminAiOpsPanel.vue'
import AdminAiQualityPanel from './panels/AdminAiQualityPanel.vue'
import AdminAiSettingsPanel from './panels/AdminAiSettingsPanel.vue'
import AdminCourseGovPanel from './panels/AdminCourseGovPanel.vue'
import AdminOrgUsersPanel from './panels/AdminOrgUsersPanel.vue'
import AdminSystemOpsPanel from './panels/AdminSystemOpsPanel.vue'

const route = useRoute()
const router = useRouter()
const VALID_DOMAINS = new Set(['overview', 'org_users', 'courses', 'ai_ops', 'ai_quality', 'ai_settings', 'system_ops'])
const DOMAIN_TITLES = {
  overview: '数据总览与报表',
  org_users: '账号 · 组织 · 权限',
  courses: '课程与分类治理',
  ai_ops: '智能任务监控',
  ai_quality: '质检抽检与纠偏',
  ai_settings: '模型与安全设置',
  system_ops: '公告 · 工单 · 审计',
}

const initialDomain = String(route.query.domain || 'overview')
const activeDomain = ref(VALID_DOMAINS.has(initialDomain) ? initialDomain : 'overview')
const notice = ref('')
const loading = ref(true)
const tabLoading = ref(false)
const errorMsg = ref('')

const overview = ref(null)
const users = ref([])
const orgs = ref([])
const courses = ref([])
const aiJobs = ref([])
const aiIndexes = ref([])
const samples = ref([])
const runtimeConfig = ref({
  active_provider: 'openai',
  confidence_threshold: 0.28,
  rate_limit_per_minute: { student: 30, teacher: 60 },
  feature_flags: {},
  safety_filter: { blocked_keywords: [] },
})
const tickets = ref([])
const auditLogs = ref([])

const loadedTabs = ref(new Set())
let flashTimer = null

function flash(msg) {
  notice.value = msg
  if (flashTimer) clearTimeout(flashTimer)
  flashTimer = setTimeout(() => {
    if (notice.value === msg) notice.value = ''
    flashTimer = null
  }, 3200)
}

async function quickExport(format) {
  try {
    if (format === 'xlsx') {
      await adminApi.downloadCoursesXlsx()
      flash('电子表格运营报表已触发下载。')
    } else {
      await adminApi.downloadCoursesCsv()
      flash('纯文本运营报表已触发下载。')
    }
  } catch (err) {
    errorMsg.value = err.message || '导出报表失败'
  }
}

async function loadDomainData(domain, { force = false } = {}) {
  if (!force && loadedTabs.value.has(domain)) return
  const isInitialOverview = domain === 'overview' && !overview.value
  if (isInitialOverview) loading.value = true
  else tabLoading.value = true
  errorMsg.value = ''

  try {
    if (domain === 'overview') {
      const [ov, cs, og] = await Promise.all([
        adminApi.fetchOverview(),
        adminApi.fetchCourses(),
        adminApi.fetchOrganizations(),
      ])
      overview.value = ov
      courses.value = cs.items || []
      orgs.value = og.items || []
    } else if (domain === 'org_users') {
      const [us, og] = await Promise.all([
        adminApi.fetchUsers(),
        adminApi.fetchOrganizations(),
      ])
      users.value = us.items || []
      orgs.value = og.items || []
    } else if (domain === 'courses') {
      const cs = await adminApi.fetchCourses()
      courses.value = cs.items || []
    } else if (domain === 'ai_ops') {
      const [jb, ix, cs, ov] = await Promise.all([
        adminApi.fetchAiJobs(),
        adminApi.fetchAiIndexes(),
        loadedTabs.value.has('courses') && !force ? Promise.resolve({ items: courses.value }) : adminApi.fetchCourses(),
        loadedTabs.value.has('overview') && !force ? Promise.resolve(overview.value) : adminApi.fetchOverview(),
      ])
      aiJobs.value = jb.items || []
      aiIndexes.value = ix.items || []
      courses.value = cs.items || []
      overview.value = ov
    } else if (domain === 'ai_quality') {
      const [sp, cs] = await Promise.all([
        adminApi.fetchFeedbackSamples(),
        loadedTabs.value.has('courses') && !force ? Promise.resolve({ items: courses.value }) : adminApi.fetchCourses(),
      ])
      samples.value = sp.items || []
      courses.value = cs.items || []
    } else if (domain === 'ai_settings') {
      runtimeConfig.value = await adminApi.fetchAiRuntimeConfig()
    } else if (domain === 'system_ops') {
      const [tk, au] = await Promise.all([
        adminApi.fetchTickets(),
        adminApi.fetchAuditLogs(),
      ])
      tickets.value = tk.items || []
      auditLogs.value = au.items || []
    }
    loadedTabs.value.add(domain)
  } catch (err) {
    errorMsg.value = err.message || '加载治理中枢数据失败'
  } finally {
    loading.value = false
    tabLoading.value = false
  }
}

async function switchDomain(domain, syncUrl = true) {
  if (!VALID_DOMAINS.has(domain)) return
  activeDomain.value = domain
  if (syncUrl && route.query.domain !== domain) {
    router.replace({ path: '/admin', query: { ...route.query, domain } })
  }
  await loadDomainData(domain)
}

watch(
  () => route.query.domain,
  (val) => {
    const next = String(val || 'overview')
    if (VALID_DOMAINS.has(next) && activeDomain.value !== next) {
      switchDomain(next, false)
    }
  }
)

async function refreshActiveDomain() {
  loadedTabs.value.clear()
  await loadDomainData(activeDomain.value, { force: true })
}

onMounted(() => loadDomainData(activeDomain.value))
onUnmounted(() => {
  if (flashTimer) {
    clearTimeout(flashTimer)
    flashTimer = null
  }
})
</script>

<template>
  <article class="doc-page">
    <header class="doc-header">
      <div class="section-header" style="margin-bottom: 0;">
        <div>
          <div class="label-text">运营与智能治理中枢</div>
          <h1 class="doc-display" style="margin-top: 4px;">{{ DOMAIN_TITLES[activeDomain] || '运营与智能治理中枢' }}</h1>
        </div>
        <div v-if="activeDomain === 'overview'" style="display: flex; gap: 8px; flex-wrap: wrap;">
          <button type="button" class="btn btn-outline btn-sm" @click="quickExport('xlsx')">
            快速导出电子表格
          </button>
          <button type="button" class="btn btn-sm" @click="quickExport('csv')">
            快速导出纯文本
          </button>
        </div>
      </div>
    </header>

    <div v-if="errorMsg" class="callout callout-danger doc-section" role="alert">
      <span class="callout-icon" aria-hidden="true">!</span>
      <span>{{ errorMsg }}</span>
    </div>

    <div v-if="notice" class="callout" style="margin-bottom: 24px;" role="status">
      <span class="callout-icon" aria-hidden="true">✓</span>
      <span>{{ notice }}</span>
    </div>

    <div v-if="(loading && !overview) || (tabLoading && !loadedTabs.has(activeDomain))" style="display: flex; flex-direction: column; gap: 16px;">
      <div class="prop-grid">
        <div v-for="i in 4" :key="i" class="skeleton-box" style="height: 86px;"></div>
      </div>
      <div class="skeleton-box" style="height: 220px;"></div>
    </div>

    <template v-else>
      <AdminOverviewPanel
        v-if="activeDomain === 'overview' && overview"
        :overview="overview"
        :courses="courses"
        :orgs="orgs"
        @notify="flash"
      />

      <AdminAiOpsPanel
        v-else-if="activeDomain === 'ai_ops'"
        :ai-jobs="aiJobs"
        :ai-indexes="aiIndexes"
        :courses="courses"
        :telemetry="overview?.ai_usage_telemetry"
        @notify="flash"
        @refresh="refreshActiveDomain"
      />

      <AdminAiQualityPanel
        v-else-if="activeDomain === 'ai_quality'"
        :samples="samples"
        :courses="courses"
        @notify="flash"
        @refresh="refreshActiveDomain"
      />

      <AdminAiSettingsPanel
        v-else-if="activeDomain === 'ai_settings'"
        :initial-runtime-config="runtimeConfig"
        @notify="flash"
        @refresh="refreshActiveDomain"
      />

      <AdminCourseGovPanel
        v-else-if="activeDomain === 'courses'"
        :courses="courses"
        @notify="flash"
        @refresh="refreshActiveDomain"
      />

      <AdminOrgUsersPanel
        v-else-if="activeDomain === 'org_users'"
        :users="users"
        :orgs="orgs"
        @notify="flash"
        @refresh="refreshActiveDomain"
      />

      <AdminSystemOpsPanel
        v-else-if="activeDomain === 'system_ops'"
        :tickets="tickets"
        :audit-logs="auditLogs"
        @notify="flash"
        @refresh="refreshActiveDomain"
      />
    </template>
  </article>
</template>
