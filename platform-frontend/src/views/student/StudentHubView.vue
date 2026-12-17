<script setup>
import { ref, computed, onMounted } from 'vue'
import { useRouter } from 'vue-router'
import { formatSeconds } from '../../api/client'
import { studentApi } from '../../api/modules/student'
import PaginationBar from '../../components/PaginationBar.vue'
import { usePagination } from '../../composables/usePagination'
import { formatQuizTitle, formatLocalDateTime } from '../../utils/labels'

const router = useRouter()
const dashboard = ref(null)
const loading = ref(true)
const errorMsg = ref('')
const hoveredCurveIdx = ref(-1)
const showScoreTable = ref(false)
const {
  page: enrolledPage,
  totalPages: enrolledTotalPages,
  totalItems: enrolledTotalItems,
  pagedItems: pagedEnrolledCourses,
  setPage: setEnrolledPage,
} = usePagination(() => dashboard.value?.enrolled_courses || [], 6)
const {
  page: curvePage,
  totalPages: curveTotalPages,
  totalItems: curveTotalItems,
  pagedItems: pagedQuizCurve,
  setPage: setCurvePage,
} = usePagination(() => dashboard.value?.quiz_score_curve || [], 8)

// 原生 SVG 测验成绩趋势图坐标计算 (640 x 180 画布)
const svgChart = computed(() => {
  const pts = dashboard.value?.quiz_score_curve || []
  const W = 640
  const H = 180
  const padL = 36
  const padR = 20
  const padT = 18
  const padB = 28
  const innerW = W - padL - padR
  const innerH = H - padT - padB

  const yTicks = [0, 25, 50, 75, 100].map((val) => ({
    val,
    y: Math.round((padT + innerH - (val / 100) * innerH) * 10) / 10,
  }))

  const nodes = pts.map((item, i) => {
    const score = Math.max(0, Math.min(100, Number(item.score || 0)))
    const ratioX = pts.length <= 1 ? 0.5 : i / (pts.length - 1)
    const x = Math.round((padL + ratioX * innerW) * 10) / 10
    const y = Math.round((padT + innerH - (score / 100) * innerH) * 10) / 10
    return {
      ...item,
      title: formatQuizTitle(item.title),
      idx: i,
      score,
      x,
      y,
      shortDate: item.submitted_at ? String(item.submitted_at).slice(5, 10) : `第${i + 1}次`,
    }
  })

  const polyline = nodes.map((n) => `${n.x},${n.y}`).join(' ')
  const areaPolygon =
    nodes.length >= 2
      ? `${nodes[0].x},${padT + innerH} ${polyline} ${nodes[nodes.length - 1].x},${padT + innerH}`
      : ''

  return { W, H, padL, padR, padT, padB, yTicks, nodes, polyline, areaPolygon }
})

const activeCurveNode = computed(() => {
  const nodes = svgChart.value.nodes
  if (!nodes.length) return null
  if (hoveredCurveIdx.value >= 0 && hoveredCurveIdx.value < nodes.length) {
    return nodes[hoveredCurveIdx.value]
  }
  return nodes[nodes.length - 1]
})

async function loadAll() {
  loading.value = true
  errorMsg.value = ''
  try {
    dashboard.value = await studentApi.fetchDashboard()
  } catch (err) {
    errorMsg.value = err.message || '加载今日学习数据失败'
  } finally {
    loading.value = false
  }
}

function openRecommendation(rec) {
  if (rec.item_type === 'document') {
    const docId = rec.document_id || String(rec.item_id || '').replace(/^doc_/, '')
    router.push({
      path: `/student/courses/${rec.course_id}`,
      query: {
        docId,
      },
    })
    return
  }
  router.push({
    path: `/student/courses/${rec.course_id}`,
    query: {
      videoId: rec.video_id || '',
      chapterId: rec.chapter_id || '',
      seek: rec.start_sec ?? 0,
    },
  })
}

onMounted(loadAll)
</script>

<template>
  <article class="doc-page">
    <header class="doc-header">
      <div class="section-header" style="margin-bottom: 0;">
        <div>
          <h1 class="doc-display">今日学习</h1>
          <p class="doc-subtitle" style="margin-top: 6px;">聚焦当前在修课程与优先复习建议；选修新课程请前往「选课中心」。</p>
        </div>
        <div style="display: flex; gap: 8px; flex-wrap: wrap;">
          <button
            v-if="dashboard?.unmastered_wrong_count"
            type="button"
            class="btn btn-outline btn-sm"
            @click="router.push('/student/wrong-book')"
          >
            错题本（{{ dashboard.unmastered_wrong_count }} 道待掌握）
          </button>
          <button
            type="button"
            class="btn btn-sm"
            :class="dashboard?.enrolled_courses?.length ? 'btn-outline' : 'btn-primary'"
            @click="router.push('/student/catalog')"
          >
            前往选课中心 →
          </button>
        </div>
      </div>
    </header>

    <div v-if="errorMsg" class="callout callout-danger doc-section" role="alert">
      <span class="callout-icon" aria-hidden="true">!</span>
      <span>{{ errorMsg }}</span>
    </div>

    <div v-if="loading" class="hub-skeleton-wrap doc-section">
      <div class="prop-grid">
        <div v-for="i in 4" :key="i" class="skeleton-box" style="height: 86px;"></div>
      </div>
      <div class="skeleton-box" style="height: 220px;"></div>
    </div>

    <template v-else-if="dashboard">
      <!-- 1. 核心学情指标条 -->
      <section class="doc-section">
        <div class="prop-grid">
          <div class="prop-cell">
            <div class="label-text">专注学习时长</div>
            <div class="prop-val">{{ dashboard.study_minutes }} <small>分钟</small></div>
          </div>
          <div class="prop-cell">
            <div class="label-text">连续学习</div>
            <div class="prop-val">{{ dashboard.streak_days }} <small>天</small></div>
          </div>
          <div class="prop-cell">
            <div class="label-text">在修课程</div>
            <div class="prop-val">{{ dashboard.enrolled_courses?.length || 0 }} <small>门</small></div>
          </div>
          <div class="prop-cell">
            <div class="label-text">待巩固薄弱点</div>
            <div class="prop-val">{{ dashboard.weak_knowledge_points?.length || 0 }} <small>个</small></div>
          </div>
        </div>

        <div v-if="dashboard.weak_knowledge_points?.length" class="weak-strip">
          <span class="label-text">重点关注知识点：</span>
          <span v-for="wp in dashboard.weak_knowledge_points" :key="wp" class="badge badge-warning">{{ wp }}</span>
        </div>
      </section>

      <!-- 2. 正在修读的课程（第一落点） -->
      <section class="doc-section">
        <div class="section-header">
          <h2 class="section-title">继续学习</h2>
          <button type="button" class="btn btn-link btn-sm" @click="router.push('/student/catalog')">
            浏览全部课程 →
          </button>
        </div>

        <div v-if="dashboard.enrolled_courses?.length">
          <div class="enrolled-grid">
            <div v-for="(ec, idx) in pagedEnrolledCourses" :key="ec.course_id" class="card enrolled-card">
              <div class="enrolled-head">
                <div>
                  <div class="enrolled-title">{{ ec.title }}</div>
                  <span v-if="ec.category" class="badge badge-link" style="margin-top: 8px;">{{ ec.category }}</span>
                </div>
                <button
                  type="button"
                  class="btn btn-sm"
                  :class="idx === 0 && enrolledPage === 1 ? 'btn-primary' : 'btn-outline'"
                  @click="router.push(`/student/courses/${ec.course_id}`)"
                >
                  继续学习 →
                </button>
              </div>
              <div class="enrolled-progress-row">
                <div class="ink-meter" style="flex: 1;">
                  <div class="ink-meter-fill" :style="{ width: `${Math.min(100, Math.max(0, Number(ec.progress_pct || 0)))}%` }"></div>
                </div>
                <span class="pct-text">{{ Math.round(Number(ec.progress_pct || 0)) }}%</span>
              </div>
            </div>
          </div>
          <PaginationBar
            :page="enrolledPage"
            :total-pages="enrolledTotalPages"
            :total-items="enrolledTotalItems"
            unit-label="门"
            @update:page="setEnrolledPage"
          />
        </div>

        <div v-else class="empty-state">
          <div class="empty-state-icon" aria-hidden="true">
            <svg viewBox="0 0 24 24"><path d="M4 19.5A2.5 2.5 0 0 1 6.5 17H20M6.5 2H20v20H6.5A2.5 2.5 0 0 1 4 19.5v-15A2.5 2.5 0 0 1 6.5 2z" stroke-linecap="round" stroke-linejoin="round"/></svg>
          </div>
          <div class="empty-state-title">尚未加入任何课程</div>
          <p class="empty-state-desc">前往选课中心挑选感兴趣的课程，即可解锁视频章节提纲、AI 溯源助教与个性化练习。</p>
          <div class="empty-state-actions">
            <button type="button" class="btn btn-primary" @click="router.push('/student/catalog')">
              前往选课中心挑选第一门课 →
            </button>
          </div>
        </div>
      </section>

      <!-- 3. 个性化学习推荐块列表 -->
      <section v-if="dashboard.recommendations?.length" class="doc-section">
        <div class="section-header">
          <h2 class="section-title">个性化复习建议</h2>
        </div>

        <div class="block-list">
          <div
            v-for="rec in dashboard.recommendations"
            :key="rec.item_id"
            class="block-row rec-row"
            tabindex="0"
            @click="openRecommendation(rec)"
            @keydown.enter="openRecommendation(rec)"
          >
            <span class="block-handle" aria-hidden="true">⋮⋮</span>
            <div class="block-body">
              <div class="rec-head">
                <span class="rec-title">{{ rec.title }}</span>
                <span class="badge badge-link">{{ rec.priority_tag }} · {{ Math.round(rec.score * 100) }}%</span>
              </div>
              <div class="muted-text" style="font-size: 13px; margin-top: 3px;">{{ rec.reason }}</div>
              <span class="jump-link" style="display: inline-block; margin-top: 6px;">
                {{ rec.item_type === 'document' ? '前往阅读课程讲义 →' : `跳转至 ${formatSeconds(rec.start_sec)} 开始阅读 →` }}
              </span>
            </div>
          </div>
        </div>
      </section>

      <!-- 4. 测验成绩趋势折线图（明细表默认折叠） -->
      <section v-if="dashboard.quiz_score_curve?.length" class="doc-section">
        <div class="section-header">
          <div style="display: flex; align-items: center; gap: 12px; flex-wrap: wrap;">
            <h2 class="section-title">测验成绩趋势</h2>
            <div v-if="activeCurveNode" class="curve-tooltip">
              <span class="badge badge-link">{{ activeCurveNode.score }} 分</span>
              <span class="curve-tip-title">{{ activeCurveNode.title }}</span>
              <span class="label-text">{{ activeCurveNode.shortDate }}</span>
            </div>
          </div>
          <button type="button" class="btn btn-sm btn-outline" @click="showScoreTable = !showScoreTable">
            {{ showScoreTable ? '收起明细表' : `查看明细 (${dashboard.quiz_score_curve.length})` }}
          </button>
        </div>

        <div class="card surface-white chart-card">
          <svg
            :viewBox="`0 0 ${svgChart.W} ${svgChart.H}`"
            class="score-svg"
            role="img"
            aria-label="近期测验成绩折线趋势图"
          >
            <defs>
              <linearGradient id="scoreAreaGrad" x1="0" y1="0" x2="0" y2="1">
                <stop offset="0%" stop-color="var(--brand-600)" stop-opacity="0.16" />
                <stop offset="100%" stop-color="var(--brand-600)" stop-opacity="0.01" />
              </linearGradient>
            </defs>

            <g v-for="tk in svgChart.yTicks" :key="tk.val">
              <line
                :x1="svgChart.padL"
                :x2="svgChart.W - svgChart.padR"
                :y1="tk.y"
                :y2="tk.y"
                stroke="var(--color-hairline)"
                stroke-dasharray="3 3"
              />
              <text
                :x="svgChart.padL - 8"
                :y="tk.y + 4"
                text-anchor="end"
                class="svg-axis-text"
              >
                {{ tk.val }}
              </text>
            </g>

            <polygon
              v-if="svgChart.areaPolygon"
              :points="svgChart.areaPolygon"
              fill="url(#scoreAreaGrad)"
            />

            <polyline
              v-if="svgChart.nodes.length > 1"
              :points="svgChart.polyline"
              fill="none"
              stroke="var(--color-ink)"
              stroke-width="2.2"
              stroke-linecap="round"
              stroke-linejoin="round"
            />

            <g
              v-for="pt in svgChart.nodes"
              :key="pt.session_id"
              class="svg-point-group"
              tabindex="0"
              @mouseenter="hoveredCurveIdx = pt.idx"
              @focus="hoveredCurveIdx = pt.idx"
              @mouseleave="hoveredCurveIdx = -1"
            >
              <circle
                :cx="pt.x"
                :cy="pt.y"
                :r="hoveredCurveIdx === pt.idx ? 6 : 4.5"
                :fill="hoveredCurveIdx === pt.idx ? 'var(--brand-600)' : 'var(--surface-white-page)'"
                stroke="var(--color-ink)"
                stroke-width="2"
              >
                <title>{{ pt.title }}：{{ pt.score }} 分{{ pt.submitted_at ? `（${formatLocalDateTime(pt.submitted_at)}）` : '' }}</title>
              </circle>
              <text
                :x="pt.x"
                :y="pt.y - 10"
                text-anchor="middle"
                class="svg-val-text"
              >
                {{ pt.score }}
              </text>
              <text
                :x="pt.x"
                :y="svgChart.H - 8"
                text-anchor="middle"
                class="svg-axis-text"
              >
                {{ pt.shortDate }}
              </text>
            </g>
          </svg>
        </div>

        <template v-if="showScoreTable">
          <div class="table-scroll" style="margin-top: 12px;">
            <table class="data-table">
              <thead>
                <tr>
                  <th>测验场次</th>
                  <th>交卷时间</th>
                  <th class="num-col">得分</th>
                  <th>掌握度示意</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="s in pagedQuizCurve" :key="s.session_id">
                  <td>{{ formatQuizTitle(s.title) }}</td>
                  <td class="label-text">{{ s.submitted_at ? formatLocalDateTime(s.submitted_at) : '—' }}</td>
                  <td class="num-col"><strong>{{ s.score }}</strong> 分</td>
                  <td style="width: 160px;">
                    <div class="ink-meter">
                      <div class="ink-meter-fill" :style="{ width: `${Math.max(4, s.score)}%` }"></div>
                    </div>
                  </td>
                </tr>
              </tbody>
            </table>
          </div>
          <PaginationBar
            :page="curvePage"
            :total-pages="curveTotalPages"
            :total-items="curveTotalItems"
            unit-label="场"
            @update:page="setCurvePage"
          />
        </template>
      </section>
    </template>
  </article>
</template>

<style scoped>
.hub-skeleton-wrap {
  display: flex;
  flex-direction: column;
  gap: 24px;
}

.prop-val {
  margin-top: var(--spacing-8);
  display: flex;
  align-items: baseline; /* Baseline alignment for mixed sizes (§4.4) */
  gap: var(--spacing-4);
  font-size: var(--text-xl);
  font-weight: var(--font-weight-semibold);
  line-height: 1.2;
  color: var(--color-ink);
  font-variant-numeric: tabular-nums;
}

.prop-val small {
  font-size: var(--text-label);
  font-weight: var(--font-weight-regular);
  color: var(--color-ink-muted);
}

.weak-strip {
  display: flex;
  align-items: center;
  gap: var(--spacing-8);
  flex-wrap: wrap;
  margin-top: var(--spacing-16);
}

.enrolled-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(310px, 1fr));
  gap: var(--spacing-16);
}

.enrolled-card {
  background-color: var(--surface-white-page);
  display: flex;
  flex-direction: column;
  gap: var(--spacing-16);
  padding: var(--spacing-20);
}

.enrolled-card:hover {
  border-color: var(--color-border-strong);
  box-shadow: var(--shadow-card-hover);
}

.enrolled-head {
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  gap: var(--spacing-12);
}

.enrolled-title {
  font-weight: var(--font-weight-semibold);
  font-size: var(--text-body-lg);
  color: var(--color-ink);
}

.enrolled-progress-row {
  display: flex;
  align-items: center;
  gap: var(--spacing-12);
}

.pct-text {
  font-family: var(--font-mono);
  font-size: var(--text-label);
  font-weight: var(--font-weight-semibold);
  color: var(--color-ink);
  min-width: 38px;
  text-align: right;
  font-variant-numeric: tabular-nums;
}

.chart-card {
  padding: var(--spacing-16) var(--spacing-20);
}

.score-svg {
  width: 100%;
  height: auto;
  display: block;
}

.svg-axis-text {
  font-size: var(--text-xs);
  fill: var(--color-ink-muted);
  font-family: var(--font-mono);
}

.svg-val-text {
  font-size: var(--text-xs);
  font-weight: var(--font-weight-semibold);
  fill: var(--color-ink);
  font-family: var(--font-mono);
}

.svg-point-group {
  cursor: pointer;
}

.curve-tooltip {
  display: inline-flex;
  align-items: baseline; /* Mixed font sizes baseline-aligned (§4.4) */
  gap: var(--spacing-8);
  flex-wrap: wrap;
}

.curve-tip-title {
  font-size: var(--text-sm);
  font-weight: var(--font-weight-medium);
}

.rec-row {
  cursor: pointer;
}

.rec-head {
  display: flex;
  justify-content: space-between;
  align-items: baseline;
  gap: var(--spacing-8);
  flex-wrap: wrap;
}

.rec-title {
  font-size: var(--text-body-lg);
  font-weight: var(--font-weight-semibold);
}

.jump-link {
  font-size: var(--text-label);
  color: var(--color-link-blue);
  font-weight: var(--font-weight-medium);
}

.ink-meter {
  height: 6px;
  background-color: var(--color-hover-grey);
  border-radius: var(--radius-pills);
  overflow: hidden;
}

.ink-meter-fill {
  height: 100%;
  border-radius: var(--radius-pills);
  background-color: var(--brand-600);
  transition: width 220ms ease;
}
</style>
