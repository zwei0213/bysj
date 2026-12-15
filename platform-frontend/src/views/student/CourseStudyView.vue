<script setup>
import { ref, computed, watch, onMounted, onUnmounted, nextTick } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { studentApi } from '../../api/modules/student'
import { formatStatus } from '../../utils/labels'
import VideoChapterPlayer from '../../components/VideoChapterPlayer.vue'
import AiTutorPanel from '../../components/AiTutorPanel.vue'
import QuizRunnerModal from '../../components/QuizRunnerModal.vue'

const route = useRoute()
const router = useRouter()
const courseId = computed(() => String(route.params.courseId || ''))

const course = ref(null)
const loading = ref(true)
const selectedVideoId = ref('')
const playback = ref(null)
const liveVideoCtx = ref(null)
const activeQuizSession = ref(null)

// 讲义展开与引用高亮状态
const expandedDocId = ref('')
const highlightedDocId = ref('')
const highlightedSnippet = ref('')
const activeStudyTab = ref('video') // video | docs | faqs
const tutorOpen = ref(true)

const playerSectionEl = ref(null)
const docSectionEl = ref(null)
const playerRef = ref(null)
const tutorRef = ref(null)
const tutorSectionEl = ref(null)
const errorBanner = ref('')
const needsEnrollment = ref(false)
const enrolling = ref(false)
const launchingQuiz = ref(false)

let selectVideoSeq = 0
let loadCourseSeq = 0
const pendingTimers = new Set()

function scheduleTimer(fn, ms) {
  const id = setTimeout(() => {
    pendingTimers.delete(id)
    fn()
  }, ms)
  pendingTimers.add(id)
  return id
}

function clearAllTimers() {
  for (const id of pendingTimers) {
    clearTimeout(id)
  }
  pendingTimers.clear()
}

function scrollSmooth(el) {
  if (!el) return
  const prefersReduced = window.matchMedia?.('(prefers-reduced-motion: reduce)').matches
  el.scrollIntoView({ behavior: prefersReduced ? 'auto' : 'smooth', block: 'start' })
}

async function loadCourse() {
  const cid = courseId.value
  if (!cid) return
  const seq = ++loadCourseSeq
  loading.value = true
  errorBanner.value = ''
  needsEnrollment.value = false
  try {
    const detail = await studentApi.fetchCourseDetail(cid)
    if (seq !== loadCourseSeq) return
    course.value = detail
    if (detail.can_learn === false) {
      needsEnrollment.value = true
      return
    }
    const queryChapterId = route.query.chapterId ? String(route.query.chapterId) : ''
    const initialVid = route.query.videoId ? String(route.query.videoId) : (course.value.videos?.[0]?.id || '')
    const initialSeek = Number(route.query.seek || 0)

    if (queryChapterId) {
      await jumpToChapterById(queryChapterId)
    } else if (initialVid) {
      await selectVideo(initialVid, initialSeek)
    }
  } catch (err) {
    if (seq !== loadCourseSeq) return
    errorBanner.value = err.message || '无法加载课程内容'
  } finally {
    if (seq === loadCourseSeq) {
      loading.value = false
    }
  }
}

/**
 * 提交测验后静默刷新课程进度与考试次数，避免重置加载状态导致测验弹窗被卸载丢失解析结果。
 */
async function refreshCourseMeta() {
  const cid = courseId.value
  if (!cid) return
  try {
    const detail = await studentApi.fetchCourseDetail(cid)
    if (courseId.value === cid) {
      course.value = detail
    }
  } catch {
    // 静默忽略，避免打断当前弹窗内的判分解析展示
  }
}

watch(courseId, (newId, oldId) => {
  if (!newId || newId === oldId) return
  clearAllTimers()
  selectVideoSeq += 1
  course.value = null
  needsEnrollment.value = false
  selectedVideoId.value = ''
  playback.value = null
  liveVideoCtx.value = null
  activeQuizSession.value = null
  expandedDocId.value = ''
  highlightedDocId.value = ''
  highlightedSnippet.value = ''
  activeStudyTab.value = 'video'
  loadCourse()
})

watch(
  () => route.query.chapterId,
  (newChId) => {
    if (newChId && course.value) {
      jumpToChapterById(String(newChId))
    }
  }
)

const mediaRefreshedVideos = new Set()

async function handleEnrollNow() {
  if (!courseId.value || enrolling.value) return
  enrolling.value = true
  errorBanner.value = ''
  try {
    await studentApi.enrollCourse(courseId.value)
    needsEnrollment.value = false
    await loadCourse()
  } catch (err) {
    errorBanner.value = err.message || '选修课程失败'
  } finally {
    enrolling.value = false
  }
}

async function selectVideo(videoId, initialSeek = 0) {
  const seq = ++selectVideoSeq
  errorBanner.value = ''
  try {
    const pb = await studentApi.fetchVideoPlayback(videoId)
    if (seq !== selectVideoSeq) return
    selectedVideoId.value = videoId
    playback.value = pb
    if (initialSeek > 0) {
      await nextTick()
      if (seq !== selectVideoSeq) return
      scheduleTimer(() => playerRef.value?.seekTo(initialSeek, false), 80)
    }
  } catch (err) {
    if (seq !== selectVideoSeq) return
    if (err?.code === 'COURSE_NOT_ENROLLED' || err?.status === 403) {
      needsEnrollment.value = true
      return
    }
    errorBanner.value = err.message || '加载视频播放信息失败'
  }
}

async function handleVideoMediaError(videoId) {
  if (!videoId || mediaRefreshedVideos.has(videoId)) return
  mediaRefreshedVideos.add(videoId)
  await selectVideo(videoId)
}

async function handleAskAtCurrent(ctx) {
  liveVideoCtx.value = ctx
  tutorOpen.value = true
  await nextTick()
  scrollSmooth(tutorSectionEl.value)
  tutorRef.value?.focusWithPrompt(`我在阅读「${ctx.chapter_title || '当前片段'}」时有个问题：`)
}

async function handleCitationJump(cit) {
  activeStudyTab.value = 'video'
  await nextTick()
  scrollSmooth(playerSectionEl.value)
  if (cit.video_id && cit.video_id !== selectedVideoId.value) {
    await selectVideo(cit.video_id, cit.timestamp_sec || 0)
  } else if (cit.timestamp_sec !== null && cit.timestamp_sec !== undefined) {
    playerRef.value?.seekTo(cit.timestamp_sec, true)
  }
}

function openSafeExternalOrMediaUrl(rawUrl) {
  const s = String(rawUrl || '').trim()
  if (!s) return
  if (s.startsWith('/media/')) {
    window.open(s, '_blank', 'noopener,noreferrer')
    return
  }
  try {
    const parsed = new URL(s, window.location.origin)
    if (parsed.protocol === 'http:' || parsed.protocol === 'https:') {
      window.open(parsed.href, '_blank', 'noopener,noreferrer')
    }
  } catch {
    // 忽略非法协议 URL
  }
}

/**
 * 处理点击 [课程讲义] 引用：自动切换讲义标签、展开讲义阅读区并高亮对应引用片段（或打开原件链接）。
 */
async function handleOpenDocument(cit) {
  const docs = course.value?.documents || []
  if (!docs.length) {
    if (cit.file_url) {
      openSafeExternalOrMediaUrl(cit.file_url)
    }
    return
  }

  const citDocId = cit.document_id || cit.doc_id || cit.source_id || ''
  const citTitle = (cit.title || '').trim()

  const target =
    docs.find((d) => citDocId && d.id === citDocId) ||
    docs.find((d) => citTitle && (d.title === citTitle || citTitle.includes(d.title) || d.title.includes(citTitle))) ||
    docs[0]

  if (target) {
    activeStudyTab.value = 'docs'
    expandedDocId.value = target.id
    highlightedDocId.value = target.id
    highlightedSnippet.value = (cit.snippet || '').trim()
    await nextTick()
    scrollSmooth(docSectionEl.value)
    if (!target.content_text && target.file_url) {
      openSafeExternalOrMediaUrl(target.file_url)
    }
  }
}

/**
 * 安全分段渲染讲义正文中的引用高亮片段（无 v-html XSS 风险）。
 */
function splitDocTextWithHighlight(doc) {
  const full = doc.content_text || ''
  if (highlightedDocId.value !== doc.id || !highlightedSnippet.value) {
    return [{ text: full, highlight: false }]
  }
  const needle = highlightedSnippet.value.slice(0, 60).trim()
  if (!needle) return [{ text: full, highlight: false }]

  const idx = full.indexOf(needle)
  if (idx === -1) {
    return [{ text: full, highlight: false }]
  }
  return [
    { text: full.slice(0, idx), highlight: false },
    { text: full.slice(idx, idx + needle.length), highlight: true },
    { text: full.slice(idx + needle.length), highlight: false },
  ]
}

async function launchQuiz(sessionType, extra = {}) {
  if (launchingQuiz.value) return
  launchingQuiz.value = true
  errorBanner.value = ''
  try {
    activeQuizSession.value = await studentApi.startQuizSession(courseId.value, {
      session_type: sessionType,
      video_id: extra.video_id || null,
      chapter_id: extra.chapter_id || null,
      count: 3,
    })
  } catch (err) {
    errorBanner.value = err.message || '当前课程暂无可用试题'
  } finally {
    launchingQuiz.value = false
  }
}

/**
 * 支持本视频及跨视频章节精确定位并跳转播放。
 */
async function jumpToChapterById(chapterId) {
  activeQuizSession.value = null
  if (!chapterId) return
  activeStudyTab.value = 'video'
  await nextTick()

  // 1. 先在当前已加载视频中查找
  const inCurrent = playback.value?.chapters?.find((c) => c.chapter_id === chapterId)
  if (inCurrent) {
    scrollSmooth(playerSectionEl.value)
    await nextTick()
    scheduleTimer(() => playerRef.value?.seekTo(inCurrent.start_sec, true), 60)
    return
  }

  // 2. 跨视频遍历定位包含该 chapterId 的讲次
  const seq = ++selectVideoSeq
  const vids = course.value?.videos || []
  for (const v of vids) {
    try {
      const pb = await studentApi.fetchVideoPlayback(v.id)
      if (seq !== selectVideoSeq) return
      const hit = pb?.chapters?.find((c) => c.chapter_id === chapterId)
      if (hit) {
        selectedVideoId.value = v.id
        playback.value = pb
        scrollSmooth(playerSectionEl.value)
        await nextTick()
        if (seq !== selectVideoSeq) return
        scheduleTimer(() => playerRef.value?.seekTo(hit.start_sec, true), 90)
        return
      }
    } catch {
      // 忽略未发布讲次继续查找
    }
  }

  // 兜底：若仍未匹配，至少加载首讲
  if (!selectedVideoId.value && vids.length) {
    await selectVideo(vids[0].id, 0)
  }
}

onMounted(loadCourse)
onUnmounted(() => {
  clearAllTimers()
  selectVideoSeq += 1
  loadCourseSeq += 1
})
</script>

<template>
  <article class="doc-page doc-page-wide">
    <div class="study-breadcrumb">
      <button type="button" class="btn btn-outline btn-sm" @click="router.push('/student')">
        ← 返回学习中心
      </button>
    </div>

    <div v-if="errorBanner" class="callout callout-danger doc-section" role="alert">
      <span class="callout-icon" aria-hidden="true">!</span>
      <span>{{ errorBanner }}</span>
    </div>

    <div v-if="loading" class="study-skeleton-wrap">
      <div class="skeleton-box" style="height: 132px;"></div>
      <div class="study-workspace-grid">
        <div class="study-main-col">
          <div class="skeleton-box" style="height: 420px;"></div>
          <div class="skeleton-box" style="height: 140px;"></div>
        </div>
        <div class="skeleton-box" style="height: 580px;"></div>
      </div>
    </div>

    <template v-else-if="course">
      <!-- 精简课程文档页眉 -->
      <header class="study-hero-card">
        <div class="study-hero-top">
          <div class="study-hero-info">
            <div class="meta-line">
              <span class="badge badge-link">{{ course.category }}</span>
              <span class="badge badge-success">修读进度 {{ course.progress_pct }}%</span>
              <span class="label-text">授课教师：{{ course.teacher_name }}</span>
            </div>
            <h1 class="doc-display" style="margin-top: 10px;">{{ course.title }}</h1>
            <p v-if="course.subtitle || course.description" class="doc-subtitle">
              {{ course.subtitle || course.description }}
            </p>
            <div class="hero-progress-wrap">
              <div class="hero-progress-bar">
                <div
                  class="hero-progress-fill"
                  :style="{ width: `${Math.min(100, Math.max(0, Number(course.progress_pct || 0)))}%` }"
                ></div>
              </div>
              <span class="hero-progress-pct">{{ Math.round(Number(course.progress_pct || 0)) }}%</span>
            </div>
          </div>

          <div v-if="!needsEnrollment" class="header-actions">
            <button
              type="button"
              class="btn btn-outline btn-sm"
              @click="tutorOpen = !tutorOpen"
            >
              {{ tutorOpen ? '收起 AI 助教（专注模式）' : '呼出 AI 助教' }}
            </button>
            <button type="button" class="btn btn-primary" @click="launchQuiz('personalized')">
              发起个性化薄弱点测验
            </button>
          </div>
          <div v-else class="header-actions">
            <button type="button" class="btn btn-primary" :disabled="enrolling" @click="handleEnrollNow">
              {{ enrolling ? '正在加入课程...' : '立即选修并开始学习 →' }}
            </button>
          </div>
        </div>
      </header>

      <section v-if="needsEnrollment" class="card empty-state">
        <div class="empty-state-title">您尚未选修《{{ course.title }}》</div>
        <p class="empty-state-desc">选修加入课程后，即可解锁授课视频播放、章节导航、AI 溯源助教与随堂测验。</p>
        <div class="empty-state-actions">
          <button type="button" class="btn btn-primary" :disabled="enrolling" @click="handleEnrollNow">
            {{ enrolling ? '正在加入课程...' : '立即选修并解锁学习 →' }}
          </button>
          <button type="button" class="btn btn-outline" @click="router.push('/student/catalog')">
            返回选课中心
          </button>
        </div>
      </section>

      <!-- 专注学习工作台：左侧用子标签切分学习材料，右侧 AI 助教可随时折叠 -->
      <div v-else class="study-workspace-grid" :class="{ 'tutor-collapsed': !tutorOpen }">
        <div class="study-main-col">
          <div class="tabs-bar study-tabs">
            <button
              type="button"
              class="tab-pill"
              :class="{ active: activeStudyTab === 'video' }"
              @click="activeStudyTab = 'video'"
            >
              授课视频与章节 ({{ course.videos?.length || 0 }})
            </button>
            <button
              type="button"
              class="tab-pill"
              :class="{ active: activeStudyTab === 'docs' }"
              @click="activeStudyTab = 'docs'"
            >
              课程讲义 ({{ course.documents?.length || 0 }})
            </button>
            <button
              v-if="course.faqs?.length"
              type="button"
              class="tab-pill"
              :class="{ active: activeStudyTab === 'faqs' }"
              @click="activeStudyTab = 'faqs'"
            >
              精选问答 ({{ course.faqs.length }})
            </button>
          </div>

          <!-- 1. 视频讲次与章节阅读 -->
          <section v-show="activeStudyTab === 'video'" ref="playerSectionEl" class="card study-section-card">
            <div class="section-header">
              <h2 class="section-title">授课视频与章节提纲</h2>
              <span v-if="course.videos?.length" class="badge">共 {{ course.videos.length }} 讲</span>
            </div>

            <div v-if="course.videos?.length" class="tabs-bar">
              <button
                v-for="v in course.videos"
                :key="v.id"
                type="button"
                class="tab-pill"
                :class="{ active: selectedVideoId === v.id }"
                @click="selectVideo(v.id)"
              >
                {{ v.title }}
              </button>
            </div>

            <VideoChapterPlayer
              v-if="playback"
              ref="playerRef"
              :playback="playback"
              :course-id="courseId"
              @context-change="liveVideoCtx = $event"
              @ask-at-current="handleAskAtCurrent"
              @start-chapter-quiz="(ch) => launchQuiz('chapter_practice', { video_id: selectedVideoId, chapter_id: ch.chapter_id })"
              @media-error="handleVideoMediaError"
            />

            <div v-else class="empty-state empty-state-compact">
              <div class="empty-state-icon" aria-hidden="true">
                <svg viewBox="0 0 24 24"><rect x="2" y="4" width="20" height="16" rx="2"/><path d="m10 9 5 3-5 3V9Z" stroke-linecap="round" stroke-linejoin="round"/></svg>
              </div>
              <div class="empty-state-title">暂无已发布授课视频</div>
              <p class="empty-state-desc">授课教师完成视频章节校准并发布后，将自动出现在此处。</p>
            </div>
          </section>

          <!-- 2. 课程配套讲义文档块列表 -->
          <section v-show="activeStudyTab === 'docs'" ref="docSectionEl" class="card study-section-card">
            <div class="section-header">
              <h2 class="section-title">课程配套讲义</h2>
            </div>

            <div v-if="course.documents?.length" class="block-list">
              <div
                v-for="doc in course.documents"
                :key="doc.id"
                class="doc-item-wrap"
                :class="{ 'doc-highlighted': highlightedDocId === doc.id }"
              >
                <div
                  class="block-row doc-row"
                  tabindex="0"
                  @click="expandedDocId = expandedDocId === doc.id ? '' : doc.id"
                  @keydown.enter="expandedDocId = expandedDocId === doc.id ? '' : doc.id"
                >
                  <span class="block-handle" aria-hidden="true">⋮⋮</span>
                  <div class="block-body doc-head">
                    <span class="doc-title-text">
                      {{ expandedDocId === doc.id ? '▾' : '▸' }} {{ doc.title }}
                      <span v-if="highlightedDocId === doc.id" class="badge badge-link" style="margin-left: 6px;">智能助教引用定位</span>
                    </span>
                    <div class="doc-right">
                      <a
                        v-if="doc.file_url"
                        :href="doc.file_url"
                        target="_blank"
                        rel="noopener"
                        class="doc-download"
                        @click.stop
                      >
                        下载/预览原件
                      </a>
                      <span class="badge">{{ formatStatus(doc.index_status) }}</span>
                    </div>
                  </div>
                </div>

                <div v-if="expandedDocId === doc.id" class="doc-drawer">
                  <div v-if="highlightedDocId === doc.id && highlightedSnippet" class="callout callout-accent-blue" style="margin-bottom: 10px;">
                    <span class="callout-icon" aria-hidden="true">❝</span>
                    <div>
                      <div class="label-text">智能助教引用摘录</div>
                      <div style="font-size: 13px;">{{ highlightedSnippet }}</div>
                    </div>
                  </div>
                  <pre class="doc-preview"><template v-for="(seg, sidx) in splitDocTextWithHighlight(doc)" :key="sidx"><mark v-if="seg.highlight" class="cit-mark">{{ seg.text }}</mark><template v-else>{{ seg.text }}</template></template></pre>
                </div>
              </div>
            </div>
            <div v-else class="empty-state empty-state-compact">
              <div class="empty-state-icon" aria-hidden="true">
                <svg viewBox="0 0 24 24"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><path d="M14 2v6h6M8 13h8M8 17h5" stroke-linecap="round" stroke-linejoin="round"/></svg>
              </div>
              <div class="empty-state-title">暂无配套课程讲义</div>
              <p class="empty-state-desc">教师上传讲义资料并建库后，可直接在此阅读与引用定位。</p>
            </div>
          </section>

          <!-- 3. 教师置顶精选问答 -->
          <section v-if="course.faqs?.length" v-show="activeStudyTab === 'faqs'" class="card study-section-card">
            <div class="section-header">
              <h2 class="section-title">教师精选问答</h2>
            </div>
            <div class="block-list">
              <div v-for="fq in course.faqs" :key="fq.id" class="block-row">
                <span class="block-handle" aria-hidden="true">⋮⋮</span>
                <div class="block-body">
                  <div>
                    <strong>问：{{ fq.question }}</strong>
                    <span v-if="fq.is_pinned" class="badge badge-link" style="margin-left: 6px;">置顶</span>
                  </div>
                  <div class="muted-text" style="margin-top: 4px;">答：{{ fq.answer }}</div>
                </div>
              </div>
            </div>
          </section>
        </div>

        <!-- 右侧吸顶：可折叠的课程专属文献溯源 AI 助教 -->
        <aside v-show="tutorOpen" ref="tutorSectionEl" class="study-tutor-aside">
          <AiTutorPanel
            ref="tutorRef"
            :course-id="courseId"
            :video-context="liveVideoCtx"
            @jump-to-timestamp="handleCitationJump"
            @open-document="handleOpenDocument"
          />
        </aside>
      </div>
    </template>

    <QuizRunnerModal
      v-if="activeQuizSession"
      :session="activeQuizSession"
      @close="activeQuizSession = null"
      @submitted="refreshCourseMeta"
      @jump-chapter="jumpToChapterById"
    />
  </article>
</template>

<style scoped>
.study-breadcrumb {
  margin-bottom: var(--spacing-16);
}

.study-skeleton-wrap {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-24);
}

.study-hero-card {
  margin-bottom: var(--spacing-24);
  padding-bottom: 22px;
  border-bottom: 1px solid var(--color-hairline);
}

.study-hero-top {
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  gap: var(--spacing-24);
  flex-wrap: wrap;
}

.study-hero-info {
  flex: 1;
  min-width: 280px;
}

.meta-line {
  display: flex;
  align-items: center;
  gap: var(--spacing-8);
  flex-wrap: wrap;
}

.hero-progress-wrap {
  display: flex;
  align-items: center;
  gap: 10px;
  margin-top: 14px;
  max-width: 360px;
}

.hero-progress-bar {
  flex: 1;
  height: 6px;
  border-radius: var(--radius-pills);
  background-color: var(--color-hover-grey);
  overflow: hidden;
}

.hero-progress-fill {
  height: 100%;
  border-radius: var(--radius-pills);
  background-color: var(--brand-600);
  transition: width 240ms ease;
}

.hero-progress-pct {
  font-family: var(--font-mono);
  font-size: var(--text-label);
  font-weight: var(--font-weight-semibold);
  color: var(--color-ink);
  font-variant-numeric: tabular-nums;
}

.header-actions {
  display: flex;
  gap: var(--spacing-8);
  flex-wrap: wrap;
  flex-shrink: 0;
}

.study-workspace-grid {
  display: grid;
  grid-template-columns: minmax(0, 1.55fr) minmax(370px, 1fr);
  gap: 24px;
  align-items: start;
}

.study-workspace-grid.tutor-collapsed {
  grid-template-columns: minmax(0, 1fr);
}

.study-tabs {
  margin-bottom: 4px;
}

.study-main-col {
  display: flex;
  flex-direction: column;
  gap: 20px;
  min-width: 0;
}

.study-section-card {
  padding: 20px 22px;
}

.study-tutor-aside {
  position: sticky;
  top: 20px;
  min-width: 0;
}

.doc-item-wrap {
  border-radius: var(--radius-cards);
}

.doc-highlighted .doc-row {
  background-color: var(--brand-100);
  border-color: var(--brand-300);
}

.doc-row {
  cursor: pointer;
}

.doc-title-text {
  font-weight: var(--font-weight-medium);
}

.doc-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: var(--spacing-8);
  flex-wrap: wrap;
}

.doc-right {
  display: flex;
  align-items: center;
  gap: var(--spacing-8);
}

.doc-download {
  font-size: var(--text-label);
  color: var(--color-link-blue);
  font-weight: var(--font-weight-medium);
}

.doc-drawer {
  margin: 8px 0 6px;
}

.doc-preview {
  margin: 0;
  padding: 14px 16px;
  background-color: var(--surface-sidebar);
  border: 1px solid var(--color-hairline);
  border-radius: var(--radius-cards);
  white-space: pre-wrap;
  font-size: 14px;
  line-height: var(--leading-body);
  overflow-x: auto;
}

.cit-mark {
  background-color: var(--color-warning-soft);
  color: var(--color-ink);
  padding: 1px 4px;
  border-radius: 3px;
}

@media (max-width: 1120px) {
  .study-workspace-grid {
    grid-template-columns: 1fr;
  }

  .study-tutor-aside {
    position: static;
  }
}
</style>
