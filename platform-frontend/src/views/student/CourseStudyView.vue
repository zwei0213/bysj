<script setup>
import { ref, computed, watch, onMounted, onUnmounted, nextTick } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { studentApi } from '../../api/modules/student'
import { formatStatus, formatLocalDateTime } from '../../utils/labels'
import VideoChapterPlayer from '../../components/VideoChapterPlayer.vue'
import AiTutorPanel from '../../components/AiTutorPanel.vue'
import PaginationBar from '../../components/PaginationBar.vue'
import QuizRunnerModal from '../../components/QuizRunnerModal.vue'
import { usePagination } from '../../composables/usePagination'

const route = useRoute()
const router = useRouter()
const courseId = computed(() => String(route.params.courseId || ''))

const course = ref(null)
const courseExams = ref([])
const savedQuizSessions = ref([])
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
const catalogOpen = ref(true)

const {
  page: videoPage,
  pageSize: videoPageSize,
  totalPages: videoTotalPages,
  totalItems: videoTotalItems,
  pagedItems: pagedVideos,
  setPage: setVideoPage,
} = usePagination(() => course.value?.videos || [], 8)

const currentVideoIndex = computed(() => {
  const vids = course.value?.videos || []
  if (!vids.length || !selectedVideoId.value) return -1
  return vids.findIndex((v) => v.id === selectedVideoId.value)
})

const currentVideo = computed(() => {
  const vids = course.value?.videos || []
  if (currentVideoIndex.value < 0) return null
  return vids[currentVideoIndex.value] || null
})

function formatVideoDuration(sec) {
  const total = Number(sec || 0)
  if (!Number.isFinite(total) || total <= 0) return ''
  const mins = Math.floor(total / 60)
  const rem = Math.floor(total % 60)
  return `${String(mins).padStart(2, '0')}:${String(rem).padStart(2, '0')}`
}

watch(selectedVideoId, (vid) => {
  if (!vid) return
  const vids = course.value?.videos || []
  const idx = vids.findIndex((v) => v.id === vid)
  if (idx >= 0) {
    setVideoPage(Math.floor(idx / videoPageSize) + 1)
  }
})

const {
  page: docPage,
  pageSize: docPageSize,
  totalPages: docTotalPages,
  totalItems: docTotalItems,
  pagedItems: pagedDocuments,
  setPage: setDocPage,
} = usePagination(() => course.value?.documents || [], 8)

const {
  page: faqPage,
  totalPages: faqTotalPages,
  totalItems: faqTotalItems,
  pagedItems: pagedFaqs,
  setPage: setFaqPage,
} = usePagination(() => course.value?.faqs || [], 6)

const {
  page: examPage,
  totalPages: examTotalPages,
  totalItems: examTotalItems,
  pagedItems: pagedExams,
  setPage: setExamPage,
} = usePagination(() => courseExams.value, 6)

const {
  page: savedQuizPage,
  totalPages: savedQuizTotalPages,
  totalItems: savedQuizTotalItems,
  pagedItems: pagedSavedQuizzes,
  setPage: setSavedQuizPage,
} = usePagination(() => savedQuizSessions.value, 6)

const savedCoursePractice = computed(() => {
  return (
    savedQuizSessions.value.find(
      (s) => s.session_type === 'chapter_practice' && !s.video_id && !s.chapter_id
    ) || null
  )
})

const playerSectionEl = ref(null)
const docSectionEl = ref(null)
const playerRef = ref(null)
const tutorRef = ref(null)
const tutorSectionEl = ref(null)
const errorBanner = ref('')
const errorBannerEl = ref(null)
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
    const [exRes, qzRes] = await Promise.all([
      studentApi.fetchCourseExams(cid).catch(() => ({ items: [] })),
      studentApi.fetchQuizSessions(cid).catch(() => ({ items: [] })),
    ])
    if (seq !== loadCourseSeq) return
    courseExams.value = exRes?.items || []
    savedQuizSessions.value = qzRes?.items || []

    // 先结束骨架屏并等待播放器组件挂载，再执行视频定位与章节跳转
    loading.value = false
    await nextTick()
    if (seq !== loadCourseSeq) return

    const queryDocId = route.query.docId ? String(route.query.docId) : ''
    const queryChapterId = route.query.chapterId ? String(route.query.chapterId) : ''
    const initialVid = route.query.videoId ? String(route.query.videoId) : (course.value.videos?.[0]?.id || '')
    const rawSeek = Number(route.query.seek || 0)
    const initialSeek = Number.isFinite(rawSeek) && rawSeek > 0 ? rawSeek : 0

    if (queryDocId) {
      if (initialVid) {
        await selectVideo(initialVid, 0)
        if (seq !== loadCourseSeq || needsEnrollment.value || errorBanner.value) return
      }
      await handleOpenDocument({ source_type: 'document', document_id: queryDocId })
    } else if (queryChapterId) {
      if (route.query.videoId && initialVid) {
        await selectVideo(initialVid, 0)
        if (seq !== loadCourseSeq || needsEnrollment.value || errorBanner.value) return
      }
      await jumpToChapterById(queryChapterId, initialSeek > 0 ? initialSeek : null)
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
    const [detail, exRes, qzRes] = await Promise.all([
      studentApi.fetchCourseDetail(cid),
      studentApi.fetchCourseExams(cid).catch(() => ({ items: courseExams.value })),
      studentApi.fetchQuizSessions(cid).catch(() => ({ items: savedQuizSessions.value })),
    ])
    if (courseId.value === cid) {
      course.value = detail
      courseExams.value = exRes?.items || []
      savedQuizSessions.value = qzRes?.items || []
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
  courseExams.value = []
  savedQuizSessions.value = []
  needsEnrollment.value = false
  selectedVideoId.value = ''
  playback.value = null
  liveVideoCtx.value = null
  activeQuizSession.value = null
  expandedDocId.value = ''
  highlightedDocId.value = ''
  highlightedSnippet.value = ''
  activeStudyTab.value = 'video'
  catalogOpen.value = true
  setVideoPage(1)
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

watch(
  () => route.query.docId,
  (newDocId) => {
    if (newDocId && course.value) {
      handleOpenDocument({ source_type: 'document', document_id: String(newDocId) })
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
    if (err?.code === 'COURSE_NOT_ENROLLED') {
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
  if (!cit || cit.source_type === 'correction' || cit.source_type === 'teacher_qa') {
    return
  }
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
    docs.find((d) => citTitle && (d.title === citTitle || citTitle.includes(d.title) || d.title.includes(citTitle)))

  if (target) {
    activeStudyTab.value = 'docs'
    const targetIdx = docs.findIndex((d) => d.id === target.id)
    if (targetIdx >= 0) setDocPage(Math.floor(targetIdx / docPageSize) + 1)
    expandedDocId.value = target.id
    highlightedDocId.value = target.id
    highlightedSnippet.value = (cit.snippet || '').trim()
    await nextTick()
    scrollSmooth(docSectionEl.value)
    if (!target.content_text && target.file_url) {
      openSafeExternalOrMediaUrl(target.file_url)
    }
  } else if (cit.file_url) {
    openSafeExternalOrMediaUrl(cit.file_url)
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
    const sess = await studentApi.startQuizSession(courseId.value, {
      session_type: sessionType,
      exam_id: extra.exam_id || null,
      video_id: extra.video_id || null,
      chapter_id: extra.chapter_id || null,
      count: extra.count || 3,
      force_new: Boolean(extra.force_new),
    })
    activeQuizSession.value = sess
    await refreshCourseMeta()
  } catch (err) {
    errorBanner.value = err.message || '当前课程暂无可用试题'
    await nextTick()
    scrollSmooth(errorBannerEl.value)
  } finally {
    launchingQuiz.value = false
  }
}

async function openSavedQuizSession(sessionId) {
  if (!sessionId || launchingQuiz.value) return
  launchingQuiz.value = true
  errorBanner.value = ''
  try {
    activeQuizSession.value = await studentApi.fetchQuizSession(sessionId)
  } catch (err) {
    errorBanner.value = err.message || '加载已保存测试失败'
    await nextTick()
    scrollSmooth(errorBannerEl.value)
  } finally {
    launchingQuiz.value = false
  }
}

function formatExamWindow(exam) {
  if (!exam.start_at && !exam.end_at) return '发布后长期开放'
  const s = exam.start_at ? formatLocalDateTime(exam.start_at) : '立即开放'
  const e = exam.end_at ? formatLocalDateTime(exam.end_at) : '不限截止'
  return `${s} ~ ${e}`
}

/**
 * 支持本视频及跨视频章节精确定位并跳转播放。
 */
async function jumpToChapterById(chapterId, overrideSeek = null) {
  activeQuizSession.value = null
  if (!chapterId) return
  activeStudyTab.value = 'video'
  await nextTick()

  const seekTarget = typeof overrideSeek === 'number' && Number.isFinite(overrideSeek) && overrideSeek >= 0
    ? overrideSeek
    : null

  // 1. 先在当前已加载视频中查找
  const inCurrent = playback.value?.chapters?.find((c) => c.chapter_id === chapterId)
  if (inCurrent) {
    scrollSmooth(playerSectionEl.value)
    await nextTick()
    scheduleTimer(() => playerRef.value?.seekTo(seekTarget ?? inCurrent.start_sec, true), 60)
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
        scheduleTimer(() => playerRef.value?.seekTo(seekTarget ?? hit.start_sec, true), 90)
        return
      }
    } catch {
      // 忽略未发布讲次继续查找
    }
  }

  // 兜底：若仍未匹配，至少加载首讲或定位到指定 seek
  if (!selectedVideoId.value && vids.length) {
    await selectVideo(vids[0].id, seekTarget ?? 0)
  } else if (seekTarget !== null && playback.value) {
    scrollSmooth(playerSectionEl.value)
    await nextTick()
    scheduleTimer(() => playerRef.value?.seekTo(seekTarget, true), 90)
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

    <div v-if="errorBanner" ref="errorBannerEl" class="callout callout-danger doc-section" role="alert">
      <span class="callout-icon" aria-hidden="true">!</span>
      <span>{{ errorBanner }}</span>
    </div>

    <div v-if="launchingQuiz" class="callout doc-section" role="status" aria-live="polite">
      <span class="callout-icon" aria-hidden="true">…</span>
      <span>正在结合课程资料与您的薄弱点智能生成测验试卷，请稍候（约需数秒至数十秒）...</span>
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
            <button type="button" class="btn btn-primary" :disabled="launchingQuiz" @click="launchQuiz('personalized')">
              {{ launchingQuiz ? '正在生成测验...' : '发起个性化薄弱点测验' }}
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
              type="button"
              class="tab-pill"
              :class="{ active: activeStudyTab === 'exams' }"
              @click="activeStudyTab = 'exams'"
            >
              课程测验{{ (courseExams.length + savedQuizSessions.length) ? ` (${courseExams.length + savedQuizSessions.length})` : '' }}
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
              <h2 class="section-title">
                {{ currentVideo ? `正在学习：${currentVideo.title}` : '授课视频与章节提纲' }}
              </h2>
              <span v-if="course.videos?.length" class="badge">
                {{ currentVideoIndex >= 0 ? `第 ${currentVideoIndex + 1} / ${course.videos.length} 讲` : `共 ${course.videos.length} 讲` }}
              </span>
            </div>

            <!-- 播放器上方：可折叠、可分页的课程目录 -->
            <div v-if="course.videos?.length" class="video-catalog-box">
              <div class="video-catalog-header">
                <div class="video-catalog-title-row">
                  <h3 class="video-catalog-title">课程目录</h3>
                  <span class="label-text">共 {{ course.videos.length }} 讲</span>
                </div>
                <button
                  type="button"
                  class="btn btn-outline btn-sm"
                  :aria-expanded="catalogOpen"
                  @click="catalogOpen = !catalogOpen"
                >
                  {{ catalogOpen ? '收起目录 ▲' : '展开目录 ▼' }}
                </button>
              </div>

              <div v-show="catalogOpen" class="video-catalog-body">
                <div class="video-catalog-list">
                  <button
                    v-for="(v, idx) in pagedVideos"
                    :key="v.id"
                    type="button"
                    class="video-catalog-item"
                    :class="{ active: selectedVideoId === v.id }"
                    @click="selectVideo(v.id)"
                  >
                    <div class="video-catalog-item-left">
                      <span class="video-catalog-idx">第 {{ (videoPage - 1) * videoPageSize + idx + 1 }} 讲</span>
                      <span class="video-catalog-name">{{ v.title }}</span>
                    </div>
                    <div class="video-catalog-item-right">
                      <span v-if="formatVideoDuration(v.duration_sec)" class="label-text video-catalog-dur">
                        {{ formatVideoDuration(v.duration_sec) }}
                      </span>
                      <span v-if="selectedVideoId === v.id" class="badge badge-link">播放中</span>
                    </div>
                  </button>
                </div>

                <PaginationBar
                  :page="videoPage"
                  :total-pages="videoTotalPages"
                  :total-items="videoTotalItems"
                  unit-label="讲"
                  @update:page="setVideoPage"
                />
              </div>
            </div>

            <VideoChapterPlayer
              v-if="playback"
              ref="playerRef"
              :playback="playback"
              :course-id="courseId"
              :launching-quiz="launchingQuiz"
              :saved-practice-sessions="savedQuizSessions"
              @context-change="liveVideoCtx = $event"
              @ask-at-current="handleAskAtCurrent"
              @start-chapter-quiz="(ch) => launchQuiz('chapter_practice', { video_id: selectedVideoId, chapter_id: ch?.chapter_id || null, force_new: Boolean(ch?.force_new) })"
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
                v-for="doc in pagedDocuments"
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
              <PaginationBar
                :page="docPage"
                :total-pages="docTotalPages"
                :total-items="docTotalItems"
                unit-label="份"
                @update:page="setDocPage"
              />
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
              <div v-for="fq in pagedFaqs" :key="fq.id" class="block-row">
                <span class="block-handle" aria-hidden="true">⋮⋮</span>
                <div class="block-body">
                  <div>
                    <strong>问：{{ fq.question }}</strong>
                    <span v-if="fq.is_pinned" class="badge badge-link" style="margin-left: 6px;">置顶</span>
                  </div>
                  <div class="muted-text" style="margin-top: 4px;">答：{{ fq.answer }}</div>
                </div>
              </div>
              <PaginationBar
                :page="faqPage"
                :total-pages="faqTotalPages"
                :total-items="faqTotalItems"
                unit-label="条"
                @update:page="setFaqPage"
              />
            </div>
          </section>

          <!-- 4. 课程随堂测试（只生成一次后保存，可重复查看）与教师组卷测验 -->
          <section v-show="activeStudyTab === 'exams'" class="card study-section-card">
            <div class="section-header" style="flex-wrap: wrap; gap: 10px;">
              <h2 class="section-title">课程随堂测试与测验</h2>
              <div style="display: flex; gap: 8px; flex-wrap: wrap;">
                <button
                  v-if="!savedCoursePractice"
                  type="button"
                  class="btn btn-primary btn-sm"
                  :disabled="launchingQuiz"
                  @click="launchQuiz('chapter_practice', { video_id: null, chapter_id: null })"
                >
                  {{ launchingQuiz ? '正在生成测验...' : '生成课程测试' }}
                </button>
                <button
                  v-else
                  type="button"
                  class="btn btn-outline btn-sm"
                  :disabled="launchingQuiz"
                  @click="launchQuiz('chapter_practice', { video_id: null, chapter_id: null, force_new: true })"
                >
                  {{ launchingQuiz ? '正在生成测验...' : '重新生成课程测试' }}
                </button>
              </div>
            </div>

            <div class="doc-section">
              <div class="section-header" style="margin-bottom: 10px;">
                <h3 class="section-title" style="font-size: 15px;">已保存的随堂测试（可重复查看）</h3>
                <span class="badge">共 {{ savedQuizSessions.length }} 份</span>
              </div>

              <div v-if="savedQuizSessions.length" class="block-list">
                <div v-for="sq in pagedSavedQuizzes" :key="sq.session_id" class="block-row exam-stu-row">
                  <div class="block-body">
                    <div class="doc-head">
                      <strong>{{ sq.title }}</strong>
                      <div class="doc-right">
                        <span class="badge">共 {{ sq.question_count }} 题</span>
                        <span
                          class="badge"
                          :class="sq.status === 'submitted' ? 'badge-success' : 'badge-warning'"
                        >
                          {{ sq.status === 'submitted' ? `已交卷 · ${sq.score ?? 0} 分` : '进行中（未交卷）' }}
                        </span>
                      </div>
                    </div>
                    <div class="label-text" style="margin-top: 4px;">
                      生成时间：{{ formatLocalDateTime(sq.created_at) }}
                      <span v-if="sq.submitted_at"> · 交卷时间：{{ formatLocalDateTime(sq.submitted_at) }}</span>
                    </div>
                  </div>
                  <div style="flex-shrink: 0;">
                    <button
                      type="button"
                      class="btn btn-sm"
                      :class="sq.status === 'submitted' ? 'btn-outline' : 'btn-primary'"
                      :disabled="launchingQuiz"
                      @click="openSavedQuizSession(sq.session_id)"
                    >
                      {{ sq.status === 'submitted' ? '查看测试' : '继续作答' }}
                    </button>
                  </div>
                </div>
                <PaginationBar
                  :page="savedQuizPage"
                  :total-pages="savedQuizTotalPages"
                  :total-items="savedQuizTotalItems"
                  unit-label="份"
                  @update:page="setSavedQuizPage"
                />
              </div>
              <p v-else class="muted-text" style="margin: 4px 0 0;">
                暂无已保存的测试记录，可点击右上角「生成课程测试」或在视频下方点击「本节随堂测验」生成并保存。
              </p>
            </div>

            <div class="doc-section" style="margin-top: 22px; padding-top: 18px; border-top: 1px solid var(--color-hairline);">
              <div class="section-header" style="margin-bottom: 10px;">
                <h3 class="section-title" style="font-size: 15px;">教师发布的课程测验与考试</h3>
                <span class="badge">共 {{ courseExams.length }} 场</span>
              </div>

              <div v-if="courseExams.length" class="block-list">
                <div v-for="ex in pagedExams" :key="ex.id" class="block-row exam-stu-row">
                  <div class="block-body">
                    <div class="doc-head">
                      <strong>{{ ex.title }}</strong>
                      <div class="doc-right">
                        <span class="badge">{{ ex.question_count }} 题</span>
                        <span class="badge">{{ ex.duration_minutes ? `限时 ${ex.duration_minutes} 分钟` : '不限时' }}</span>
                        <span v-if="ex.best_score !== null && ex.best_score !== undefined" class="badge badge-success">
                          最高 {{ ex.best_score }} 分
                        </span>
                      </div>
                    </div>
                    <div v-if="ex.description" class="muted-text" style="font-size: 13px; margin-top: 4px;">
                      {{ ex.description }}
                    </div>
                    <div class="label-text" style="margin-top: 6px; display: flex; gap: 14px; flex-wrap: wrap;">
                      <span>开放时间：{{ formatExamWindow(ex) }}</span>
                      <span>
                        次数：已作答 {{ ex.my_attempts }} 次{{ ex.max_attempts > 0 ? ` / 限 ${ex.max_attempts} 次` : '（不限次）' }}
                      </span>
                      <span v-if="ex.target_classes?.length">
                        适用班级：{{ ex.target_classes.map((c) => c.name).join('、') }}
                      </span>
                    </div>
                  </div>
                  <div style="flex-shrink: 0;">
                    <button
                      type="button"
                      class="btn btn-sm"
                      :class="ex.can_start ? 'btn-primary' : 'btn-outline'"
                      :disabled="!ex.can_start || launchingQuiz"
                      @click="launchQuiz('teacher_exam', { exam_id: ex.id })"
                    >
                      <template v-if="launchingQuiz">准备试卷中...</template>
                      <template v-else-if="!ex.can_start">{{ ex.availability_reason || '暂不可作答' }}</template>
                      <template v-else-if="ex.in_progress_session_id">继续作答</template>
                      <template v-else-if="ex.my_attempts > 0">再次作答</template>
                      <template v-else>开始测验</template>
                    </button>
                  </div>
                </div>
                <PaginationBar
                  :page="examPage"
                  :total-pages="examTotalPages"
                  :total-items="examTotalItems"
                  unit-label="场"
                  @update:page="setExamPage"
                />
              </div>
              <p v-else class="muted-text" style="margin: 4px 0 0;">
                授课教师暂未发布统一测验，上方可随时生成并保存个人随堂测试。
              </p>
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

.video-catalog-box {
  margin-bottom: 16px;
  padding-bottom: 16px;
  border-bottom: 1px solid var(--color-hairline);
}

.video-catalog-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--spacing-12);
  flex-wrap: wrap;
}

.video-catalog-title-row {
  display: flex;
  align-items: baseline;
  gap: var(--spacing-8);
}

.video-catalog-title {
  margin: 0;
  font-size: 16px;
  font-weight: var(--font-weight-semibold);
  color: var(--color-ink);
}

.video-catalog-body {
  margin-top: 12px;
}

.video-catalog-list {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(260px, 1fr));
  gap: 10px;
}

.video-catalog-item {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  width: 100%;
  padding: 10px 12px;
  border: 1px solid var(--color-hairline);
  border-radius: var(--radius-cards);
  background-color: var(--surface-sidebar);
  color: var(--color-ink);
  text-align: left;
  cursor: pointer;
  transition: border-color 150ms ease, background-color 150ms ease;
}

.video-catalog-item:hover {
  border-color: var(--color-border-strong);
  background-color: var(--color-hover-grey);
}

.video-catalog-item.active {
  background-color: var(--brand-100);
  border-color: var(--brand-300);
}

.video-catalog-item-left {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
  flex: 1;
}

.video-catalog-idx {
  flex-shrink: 0;
  font-family: var(--font-mono);
  font-size: var(--text-label);
  color: var(--color-ink-secondary);
}

.video-catalog-name {
  font-size: var(--text-sm);
  font-weight: var(--font-weight-medium);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.video-catalog-item-right {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-shrink: 0;
}

.video-catalog-dur {
  font-family: var(--font-mono);
  font-variant-numeric: tabular-nums;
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
