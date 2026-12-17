<script setup>
import { ref, watch, onMounted, onUnmounted, nextTick } from 'vue'
import { formatSeconds } from '../api/client'
import { studentApi } from '../api/modules/student'
import { formatSourceType, formatRole } from '../utils/labels'
import { renderMarkdownWithMath } from '../utils/markdown'

const props = defineProps({
  courseId: { type: String, required: true },
  videoContext: { type: Object, default: null },
})

const emit = defineEmits(['jump-to-timestamp', 'open-document'])

const viewMode = ref('chat') // chat | bookmarks
const threads = ref([])
const activeThreadId = ref('')
const messages = ref([])
const bookmarkedMessages = ref([])
const loadingBookmarks = ref(false)

const questionInput = ref('')
const attachVideoCtx = ref(true)
const sending = ref(false)
const loadingThreads = ref(false)
const errorTip = ref('')
const inputEl = ref(null)
const streamListEl = ref(null)

function scrollStreamToBottom() {
  nextTick(() => {
    const el = streamListEl.value
    if (el) {
      el.scrollTop = el.scrollHeight
    }
  })
}

// 举报原因输入状态
const reportingMsgId = ref('')
const reportReason = ref('')

let streamController = null
let threadSelectSeq = 0
const markdownCache = new Map()

function abortActiveStream() {
  if (streamController) {
    streamController.abort()
    streamController = null
  }
}

function getRenderedMarkdown(id, content, fallback = '') {
  const text = content || fallback
  if (!text) return ''
  const key = `${id || ''}:${text}`
  if (markdownCache.has(key)) return markdownCache.get(key)
  const html = renderMarkdownWithMath(text)
  if (markdownCache.size > 200) {
    const firstKey = markdownCache.keys().next().value
    markdownCache.delete(firstKey)
  }
  markdownCache.set(key, html)
  return html
}

async function loadThreads() {
  loadingThreads.value = true
  try {
    const res = await studentApi.fetchTutorThreads(props.courseId)
    threads.value = res.items || []
    if (threads.value.length && !activeThreadId.value) {
      await selectThread(threads.value[0].id)
    }
  } catch (err) {
    errorTip.value = err.message || '加载历史问答会话失败'
  } finally {
    loadingThreads.value = false
  }
}

async function loadBookmarks() {
  loadingBookmarks.value = true
  try {
    const res = await studentApi.fetchBookmarkedMessages(props.courseId)
    bookmarkedMessages.value = res?.items || (Array.isArray(res) ? res : [])
  } catch {
    // 兼容降级：若接口暂未返回，从当前会话聚合已收藏消息
    bookmarkedMessages.value = messages.value.filter((m) => m.is_bookmarked)
  } finally {
    loadingBookmarks.value = false
  }
}

async function switchViewMode(mode) {
  viewMode.value = mode
  if (mode === 'bookmarks') {
    await loadBookmarks()
  }
}

async function selectThread(tid) {
  abortActiveStream()
  activeThreadId.value = tid
  viewMode.value = 'chat'
  errorTip.value = ''
  const seq = ++threadSelectSeq
  if (!tid) {
    messages.value = []
    return
  }
  try {
    const res = await studentApi.fetchThreadMessages(tid)
    if (seq !== threadSelectSeq) return
    messages.value = res.items || []
  } catch (err) {
    if (seq !== threadSelectSeq) return
    errorTip.value = err.message || '加载会话消息失败'
  }
}

const editingThreadTitle = ref('')
const showThreadRename = ref(false)
const savingThreadAction = ref(false)

function startNewThread() {
  abortActiveStream()
  threadSelectSeq += 1
  viewMode.value = 'chat'
  activeThreadId.value = ''
  messages.value = []
  errorTip.value = ''
  showThreadRename.value = false
}

function startRenameThread() {
  const cur = threads.value.find((t) => t.id === activeThreadId.value)
  if (!cur) return
  editingThreadTitle.value = cur.title || ''
  showThreadRename.value = true
}

async function saveRenameThread() {
  const title = editingThreadTitle.value.trim()
  if (!activeThreadId.value || !title || savingThreadAction.value) return
  savingThreadAction.value = true
  errorTip.value = ''
  try {
    await studentApi.renameTutorThread(activeThreadId.value, title)
    const target = threads.value.find((t) => t.id === activeThreadId.value)
    if (target) target.title = title
    showThreadRename.value = false
  } catch (err) {
    errorTip.value = err.message || '重命名会话失败'
  } finally {
    savingThreadAction.value = false
  }
}

async function handleDeleteThread() {
  if (!activeThreadId.value || savingThreadAction.value) return
  if (typeof window !== 'undefined' && !window.confirm('确认删除当前问答会话及其历史记录吗？')) return
  savingThreadAction.value = true
  errorTip.value = ''
  try {
    const idToDelete = activeThreadId.value
    await studentApi.deleteTutorThread(idToDelete)
    threads.value = threads.value.filter((t) => t.id !== idToDelete)
    startNewThread()
  } catch (err) {
    errorTip.value = err.message || '删除会话失败'
  } finally {
    savingThreadAction.value = false
  }
}

const FOLLOWUP_SUGGESTIONS = ['用更通俗的方式讲一遍', '举个例子']

async function sendQuestion(overrideQuestion = '') {
  const isSuggested = typeof overrideQuestion === 'string' && overrideQuestion.length > 0
  const q = (isSuggested ? overrideQuestion : questionInput.value.trim())
  if (!q || sending.value) return
  viewMode.value = 'chat'
  sending.value = true
  errorTip.value = ''
  if (!isSuggested) {
    questionInput.value = ''
  }

  const body = {
    question: q,
    video_context: attachVideoCtx.value ? props.videoContext : null,
  }

  // 乐观插入学生提问与流式助教占位气泡
  const tempUserId = `tmp_u_${Date.now()}`
  const tempAsstId = `tmp_a_${Date.now()}`
  const streamingMsg = {
    id: tempAsstId,
    role: 'assistant',
    content: '',
    citations: [],
    confidence: 0,
    needs_teacher_review: false,
    is_bookmarked: false,
    is_blocked: false,
    feedback_vote: null,
    _streaming: true,
    _statusText: '正在检索课程知识库...',
  }
  messages.value.push(
    { id: tempUserId, role: 'user', content: q, created_at: new Date().toISOString() },
    streamingMsg
  )
  scrollStreamToBottom()

  const isNewThread = !activeThreadId.value
  const sendThreadSeq = threadSelectSeq
  abortActiveStream()
  const controller = new AbortController()
  streamController = controller
  let receivedAnyEvent = false

  try {
    const onEvent = (eventName, payload) => {
      receivedAnyEvent = true
      const target = messages.value.find((m) => m.id === tempAsstId)
      if (!target) return
      if (eventName === 'meta' && payload?.thread_id) {
        activeThreadId.value = payload.thread_id
      } else if (eventName === 'status' && payload?.message) {
        target._statusText = payload.message
      } else if (eventName === 'delta' && payload?.delta) {
        target._statusText = ''
        target.content += payload.delta
        scrollStreamToBottom()
      } else if (eventName === 'done' && payload?.assistant_message) {
        if (payload.thread_id) activeThreadId.value = payload.thread_id
        Object.assign(target, payload.assistant_message, { _streaming: false, _statusText: '' })
        scrollStreamToBottom()
      }
    }

    if (isNewThread) {
      await studentApi.createThreadAndAskStream(props.courseId, body, onEvent, { signal: controller.signal })
      await loadThreads()
    } else {
      await studentApi.appendThreadMessageStream(activeThreadId.value, body, onEvent, { signal: controller.signal })
    }

    const idx = messages.value.findIndex((m) => m.id === tempAsstId)
    if (idx !== -1 && messages.value[idx]._streaming && activeThreadId.value) {
      await selectThread(activeThreadId.value)
    }
  } catch (streamErr) {
    if (streamErr?.name === 'AbortError') {
      const target = messages.value.find((m) => m.id === tempAsstId)
      if (target && target.content) {
        target._streaming = false
        target._statusText = ''
      } else {
        messages.value = messages.value.filter((m) => m.id !== tempUserId && m.id !== tempAsstId)
        if (isNewThread && sendThreadSeq === threadSelectSeq) {
          if (activeThreadId.value) {
            loadThreads()
          }
          activeThreadId.value = ''
        }
      }
      return
    }
    messages.value = messages.value.filter((m) => m.id !== tempUserId && m.id !== tempAsstId)

    const isStructuredError = Boolean(
      streamErr?.isStreamEventError ||
      (streamErr?.code && streamErr.status !== 404 && streamErr.status !== 405 && streamErr.status !== 501)
    )
    const canFallbackToSync = !receivedAnyEvent && !isStructuredError

    if (!canFallbackToSync) {
      if (isNewThread) activeThreadId.value = ''
      if (!isSuggested && !questionInput.value.trim()) questionInput.value = q
      errorTip.value = streamErr.message || '智能助教响应失败，请稍后重试'
    } else {
      // 仅当 SSE 端点本身不受支持或在流开始前传输失败时降级至标准同步问答接口
      try {
        if (isNewThread) {
          activeThreadId.value = ''
          const res = await studentApi.createThreadAndAsk(props.courseId, body)
          activeThreadId.value = res.thread_id
          await loadThreads()
        } else if (activeThreadId.value) {
          await studentApi.appendThreadMessage(activeThreadId.value, body)
        }
        if (activeThreadId.value) {
          await selectThread(activeThreadId.value)
        }
      } catch (err) {
        if (isNewThread) activeThreadId.value = ''
        if (!isSuggested && !questionInput.value.trim()) questionInput.value = q
        errorTip.value = err.message || streamErr.message || '智能助教响应失败，请稍后重试'
      }
    }
  } finally {
    if (streamController === controller) {
      streamController = null
    }
    sending.value = false
  }
}

function dedupeCitations(list) {
  if (!Array.isArray(list) || !list.length) return []
  const seen = new Set()
  const out = []
  for (const cit of list) {
    if (!cit || typeof cit !== 'object') continue
    const sourceType = String(cit.source_type || '')
    let key = ''
    if (sourceType === 'video_transcript') {
      const targetId = String(cit.video_id || cit.source_id || cit.title || '')
      const hasTs = cit.timestamp_sec !== null && cit.timestamp_sec !== undefined && cit.timestamp_sec !== ''
      const loc = hasTs
        ? `ts:${Math.floor(Number(cit.timestamp_sec))}`
        : `ch:${cit.chapter_id || cit.source_id || cit.title || ''}`
      key = `${sourceType}|${targetId}|${loc}`
    } else {
      key = `${sourceType}|${cit.source_id || cit.title || ''}`
    }
    if (seen.has(key)) continue
    seen.add(key)
    out.push(cit)
  }
  return out
}

function hasTimestampTarget(cit) {
  if (!cit || typeof cit !== 'object') return false
  const hasTs = cit.timestamp_sec !== null && cit.timestamp_sec !== undefined && cit.timestamp_sec !== ''
  if (!hasTs) return false
  return cit.source_type === 'video_transcript' || Boolean(cit.video_id)
}

function hasDocumentTarget(cit) {
  if (!cit || typeof cit !== 'object') return false
  if (cit.source_type === 'correction' || cit.source_type === 'teacher_qa') return false
  return Boolean(cit.document_id || cit.doc_id || cit.source_id || cit.file_url)
}

function isCitationNavigable(cit) {
  return hasTimestampTarget(cit) || hasDocumentTarget(cit)
}

function formatCitationBadge(cit) {
  const label = formatSourceType(cit.source_type)
  if (hasTimestampTarget(cit)) {
    return `[${label} ${formatSeconds(cit.timestamp_sec)}]`
  }
  return `[${label}]`
}

function handleCitationClick(cit) {
  if (hasTimestampTarget(cit)) {
    emit('jump-to-timestamp', cit)
  } else if (hasDocumentTarget(cit)) {
    emit('open-document', cit)
  }
}

async function handleFeedback(msg, payload) {
  if (!msg?.id || msg._streaming || String(msg.id).startsWith('tmp_')) return
  errorTip.value = ''
  try {
    const res = await studentApi.submitMessageFeedback(msg.id, payload)
    msg.feedback_vote = res.feedback_vote
    msg.is_bookmarked = res.is_bookmarked
    for (const m of messages.value) {
      if (m.id === msg.id) {
        m.feedback_vote = res.feedback_vote
        m.is_bookmarked = res.is_bookmarked
      }
    }
    for (const bm of bookmarkedMessages.value) {
      if (bm.id === msg.id) {
        bm.feedback_vote = res.feedback_vote
        bm.is_bookmarked = res.is_bookmarked
      }
    }
    if (viewMode.value === 'bookmarks' && payload.bookmarked === false) {
      bookmarkedMessages.value = bookmarkedMessages.value.filter((item) => item.id !== msg.id)
    }
  } catch (err) {
    errorTip.value = err.message || '提交反馈或收藏操作失败'
  }
}

function openReportInput(msg) {
  if (reportingMsgId.value === msg.id) {
    reportingMsgId.value = ''
    return
  }
  reportingMsgId.value = msg.id
  reportReason.value = ''
}

async function submitReport(msg) {
  await handleFeedback(msg, {
    vote: 'reported',
    reason: reportReason.value.trim() || '内容违规或严重失实举报',
  })
  reportingMsgId.value = ''
  reportReason.value = ''
}

async function focusWithPrompt(prefill = '') {
  viewMode.value = 'chat'
  attachVideoCtx.value = true
  if (prefill && (!questionInput.value.trim() || questionInput.value.startsWith('我在阅读「'))) {
    questionInput.value = prefill
  }
  await nextTick()
  inputEl.value?.focus()
}

onMounted(loadThreads)
onUnmounted(() => {
  abortActiveStream()
})
watch(() => props.courseId, () => {
  abortActiveStream()
  threadSelectSeq += 1
  activeThreadId.value = ''
  messages.value = []
  errorTip.value = ''
  loadThreads()
  if (viewMode.value === 'bookmarks') loadBookmarks()
})
defineExpose({ focusWithPrompt })
</script>

<template>
  <div class="tutor-doc">
    <div class="tutor-header">
      <div class="tutor-title-row">
        <div class="tutor-brand">
          <span class="tutor-avatar" aria-hidden="true">AI</span>
          <div>
            <h3 class="section-title" style="font-size: 15.5px;">课程智能助教</h3>
          </div>
        </div>
        <div class="mode-toggle">
          <button
            type="button"
            class="mode-btn"
            :class="{ 'is-active-mode': viewMode === 'chat' }"
            @click="switchViewMode('chat')"
          >
            对话
          </button>
          <button
            type="button"
            class="mode-btn"
            :class="{ 'is-active-mode': viewMode === 'bookmarks' }"
            @click="switchViewMode('bookmarks')"
          >
            收藏
          </button>
        </div>
      </div>

      <div v-if="viewMode === 'chat'" class="tutor-thread-bar">
        <template v-if="showThreadRename && activeThreadId">
          <input
            v-model="editingThreadTitle"
            class="input thread-select"
            placeholder="输入新的会话标题..."
            @keyup.enter="saveRenameThread"
            @keyup.esc="showThreadRename = false"
          />
          <button type="button" class="btn btn-primary btn-sm" :disabled="savingThreadAction" @click="saveRenameThread">
            保存
          </button>
          <button type="button" class="btn btn-sm" :disabled="savingThreadAction" @click="showThreadRename = false">
            取消
          </button>
        </template>
        <template v-else>
          <select
            v-if="threads.length"
            class="select thread-select"
            aria-label="切换历史问答会话"
            :value="activeThreadId"
            @change="selectThread($event.target.value)"
          >
            <option value="">新建提问页</option>
            <option v-for="t in threads" :key="t.id" :value="t.id">{{ t.title }}</option>
          </select>
          <span v-else class="label-text">新会话</span>
          <button
            v-if="activeThreadId"
            type="button"
            class="btn btn-sm"
            :disabled="savingThreadAction"
            title="重命名当前会话"
            @click="startRenameThread"
          >
            重命名
          </button>
          <button
            v-if="activeThreadId"
            type="button"
            class="btn btn-sm btn-danger"
            :disabled="savingThreadAction"
            title="删除当前会话"
            @click="handleDeleteThread"
          >
            删除
          </button>
          <button type="button" class="btn btn-outline btn-sm" @click="startNewThread">
            + 新对话
          </button>
        </template>
      </div>
    </div>

    <!-- 视图 A：已收藏回答夹 -->
    <div v-if="viewMode === 'bookmarks'" class="qa-stream">
      <p v-if="loadingBookmarks" class="muted-text">正在读取本课已收藏的优质解答...</p>
      <div v-else-if="!bookmarkedMessages.length" class="empty-state empty-state-compact" style="margin: auto 0;">
        <div class="empty-state-icon" aria-hidden="true">
          <svg viewBox="0 0 24 24"><path d="M19 21l-7-5-7 5V5a2 2 0 0 1 2-2h10a2 2 0 0 1 2 2z" stroke-linecap="round" stroke-linejoin="round"/></svg>
        </div>
        <div class="empty-state-title">暂无收藏回答</div>
        <p class="empty-state-desc">在对话中点击「收藏」，即可将优质解答与引用溯源归档到这里。</p>
      </div>
      <article v-else v-for="bm in bookmarkedMessages" :key="bm.id" class="qa-entry assistant">
        <div class="qa-meta">
          <span class="qa-author">已收藏解答 {{ bm.thread_title ? `· ${bm.thread_title}` : '' }}</span>
          <button type="button" class="btn btn-sm" @click="handleFeedback(bm, { bookmarked: false })">
            取消收藏
          </button>
        </div>
        <div v-if="bm.question" class="bm-question">原提问：{{ bm.question }}</div>
        <div v-if="bm.is_blocked || bm.status === 'blocked'" class="callout">
          <span class="callout-icon" aria-hidden="true">!</span>
          <span class="muted-text">该条回答因质量治理复核已被管理员屏蔽。</span>
        </div>
        <div v-else class="qa-body md-content" v-html="getRenderedMarkdown(bm.id, bm.content)"></div>

        <div v-if="bm.citations?.length && !bm.is_blocked" class="citations-block">
          <div class="label-text" style="margin-bottom: 6px;">引用来源</div>
          <div class="cit-list">
            <div
              v-for="(cit, cidx) in dedupeCitations(bm.citations)"
              :key="cidx"
              :class="['cit-card', { 'cit-card--static': !isCitationNavigable(cit) }]"
              :tabindex="isCitationNavigable(cit) ? 0 : undefined"
              @click="isCitationNavigable(cit) && handleCitationClick(cit)"
              @keydown.enter="isCitationNavigable(cit) && handleCitationClick(cit)"
            >
              <span :class="['cit-link', { 'cit-link--static': !isCitationNavigable(cit) }]">
                {{ formatCitationBadge(cit) }}
                {{ cit.title }}<template v-if="isCitationNavigable(cit)"> →</template>
              </span>
              <div class="cit-snippet">{{ cit.snippet }}</div>
            </div>
          </div>
        </div>
      </article>
    </div>

    <!-- 视图 B：当前对话流 -->
    <template v-else>
      <div v-if="errorTip" class="callout callout-danger" role="alert" style="margin: 0 0 10px;">
        <span class="callout-icon" aria-hidden="true">!</span>
        <span>{{ errorTip }}</span>
      </div>

      <div ref="streamListEl" class="qa-stream">
        <p v-if="loadingThreads" class="muted-text">正在加载历史问答记录...</p>

        <div v-else-if="!messages.length" class="empty-state empty-state-compact" style="margin: auto 0;">
          <div class="empty-state-icon" aria-hidden="true">
            <svg viewBox="0 0 24 24"><path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z" stroke-linecap="round" stroke-linejoin="round"/></svg>
          </div>
          <div class="empty-state-title">随时提问本课讲义与视频难点</div>
          <p class="empty-state-desc">支持结合当前播放进度自动检索课程知识库，并提供可点击跳转的溯源片段。</p>
        </div>

        <article v-for="m in messages" :key="m.id" class="qa-entry" :class="m.role">
          <div class="qa-meta">
            <span class="qa-author">
              <span v-if="m.role === 'assistant'" class="qa-dot" aria-hidden="true"></span>
              {{ formatRole(m.role) }}
            </span>
            <span
              v-if="m.role === 'assistant'"
              class="badge"
              :class="{
                'badge-danger': m.is_blocked || m.status === 'blocked',
                'badge-warning': !m.is_blocked && m.needs_teacher_review,
                'badge-link': !m.is_blocked && !m.needs_teacher_review,
              }"
            >
              <template v-if="m.is_blocked || m.status === 'blocked'">已屏蔽</template>
              <template v-else>
                {{ m.needs_teacher_review ? '已转交教师收件箱' : `置信度 ${Math.round((m.confidence ?? 0.85) * 100)}%` }}
              </template>
            </span>
          </div>

          <!-- 被管理员治理屏蔽的回答优雅降级提示 -->
          <div v-if="m.is_blocked || m.status === 'blocked'" class="callout" style="margin-top: 6px;">
            <span class="callout-icon" aria-hidden="true">!</span>
            <span class="muted-text">该条智能助教解答因质量或安全合规复核已被管理员屏蔽，如有疑问请重新提问或等待授课教师解答。</span>
          </div>

          <template v-else>
            <div v-if="m.role === 'assistant'" class="qa-body md-content">
              <div v-html="getRenderedMarkdown(m.id, m.content, m._streaming ? (m._statusText || '正在检索课程知识库...') : '')"></div>
              <span v-if="m._streaming" class="stream-cursor" aria-hidden="true">▍</span>
            </div>
            <div v-else class="qa-body">{{ m.content }}</div>

            <!-- 引用文献与视频锚点（支持视频秒数跳转 + 课程讲义自动展开定位） -->
            <div v-if="m.citations?.length" class="citations-block">
              <div class="label-text" style="margin-bottom: 6px;">引用来源</div>
              <div class="cit-list">
                <div
                  v-for="(cit, cidx) in dedupeCitations(m.citations)"
                  :key="cidx"
                  :class="['cit-card', { 'cit-card--static': !isCitationNavigable(cit) }]"
                  :tabindex="isCitationNavigable(cit) ? 0 : undefined"
                  @click="isCitationNavigable(cit) && handleCitationClick(cit)"
                  @keydown.enter="isCitationNavigable(cit) && handleCitationClick(cit)"
                >
                  <span :class="['cit-link', { 'cit-link--static': !isCitationNavigable(cit) }]">
                    {{ formatCitationBadge(cit) }}
                    {{ cit.title }}<template v-if="isCitationNavigable(cit)"> →</template>
                  </span>
                  <div class="cit-snippet">{{ cit.snippet }}</div>
                </div>
              </div>
            </div>

            <!-- 工具栏：细分 有帮助 / 答非所问 / 内容举报（流式生成期间隐藏，防止对临时 ID 提交反馈报错） -->
            <div v-if="m.role === 'assistant' && !m._streaming && !String(m.id || '').startsWith('tmp_')" class="qa-toolbar">
              <button type="button" class="btn btn-sm" @click="handleFeedback(m, { bookmarked: !m.is_bookmarked })">
                {{ m.is_bookmarked ? '★ 已收藏' : '☆ 收藏' }}
              </button>
              <button
                type="button"
                class="btn btn-sm"
                :class="{ 'is-active-vote': m.feedback_vote === 'up' }"
                @click="handleFeedback(m, { vote: 'up' })"
              >
                有帮助
              </button>
              <button
                type="button"
                class="btn btn-sm"
                :class="{ 'is-active-vote': m.feedback_vote === 'down' }"
                @click="handleFeedback(m, { vote: 'down', reason: '答非所问或引用不够准确' })"
              >
                答非所问
              </button>
              <button
                type="button"
                class="btn btn-sm btn-danger"
                :class="{ 'is-active-vote': m.feedback_vote === 'reported' }"
                @click="openReportInput(m)"
              >
                {{ m.feedback_vote === 'reported' ? '已举报' : '举报' }}
              </button>
            </div>

            <!-- 每轮回答后的追问与引导（仅原样发送指定文本） -->
            <div
              v-if="m.role === 'assistant' && !m._streaming && !String(m.id || '').startsWith('tmp_') && !m.needs_teacher_review"
              class="followup-bar"
            >
              <span class="followup-label">建议追问：</span>
              <button
                v-for="item in FOLLOWUP_SUGGESTIONS"
                :key="item"
                type="button"
                class="followup-chip"
                :disabled="sending"
                @click="sendQuestion(item)"
              >
                {{ item }}
              </button>
            </div>

            <!-- 内容举报填写原因行 -->
            <div v-if="reportingMsgId === m.id" class="report-box">
              <input
                v-model="reportReason"
                class="input"
                placeholder="填写举报原因（可留空直接提交）..."
                @keyup.enter="submitReport(m)"
              />
              <button type="button" class="btn btn-sm" @click="reportingMsgId = ''">取消</button>
              <button type="button" class="btn btn-primary btn-sm" @click="submitReport(m)">提交</button>
            </div>
          </template>
        </article>
      </div>

      <!-- 底部一体化提问撰写盒 -->
      <div class="ask-composer">
        <label v-if="videoContext" class="ctx-chip">
          <input type="checkbox" v-model="attachVideoCtx" />
          <span>
            附带视频锚点：<strong>{{ videoContext.chapter_title || '当前视频' }}</strong>
            ({{ formatSeconds(videoContext.timestamp_sec) }})
          </span>
        </label>

        <textarea
          ref="inputEl"
          v-model="questionInput"
          class="composer-textarea"
          rows="2"
          placeholder="输入课程疑问，按 Enter 发送，Shift+Enter 换行..."
          @keydown.enter.exact.prevent="sendQuestion()"
        ></textarea>

        <div class="ask-actions">
          <span class="label-text">{{ sending ? '流式生成中...' : '' }}</span>
          <div style="display: flex; gap: 8px; align-items: center;">
            <button v-if="sending" type="button" class="btn btn-outline btn-sm" @click="abortActiveStream">
              停止生成
            </button>
            <button type="button" class="btn btn-primary btn-sm" :disabled="sending || !questionInput.trim()" @click="sendQuestion()">
              {{ sending ? '生成中...' : '发送提问' }}
            </button>
          </div>
        </div>
      </div>
    </template>
  </div>
</template>

<style scoped>
.tutor-doc {
  background-color: var(--surface-white-page);
  border: 1px solid var(--color-hairline);
  border-radius: var(--radius-cards);
  padding: 18px;
  display: flex;
  flex-direction: column;
  height: calc(100vh - 56px);
  max-height: 840px;
  min-height: 540px;
}

.tutor-header {
  display: flex;
  flex-direction: column;
  gap: 10px;
  padding-bottom: 14px;
  border-bottom: 1px solid var(--color-hairline);
  margin-bottom: 14px;
  flex-shrink: 0;
}

.tutor-title-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
}

.tutor-brand {
  display: flex;
  align-items: center;
  gap: 10px;
  min-width: 0;
}

.tutor-avatar {
  width: 30px;
  height: 30px;
  border-radius: var(--radius-md);
  background-color: var(--neutral-900);
  color: #ffffff;
  font-size: var(--text-xs);
  font-weight: var(--font-weight-semibold);
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
}

.mode-toggle {
  display: inline-flex;
  background-color: var(--surface-sidebar);
  box-shadow: var(--shadow-inset);
  border-radius: var(--radius-md);
  padding: 2px;
  gap: 2px;
  flex-shrink: 0;
}

.mode-btn {
  border: none;
  background: transparent;
  padding: 4px 10px;
  border-radius: var(--radius-sm);
  font-size: var(--text-label);
  font-weight: var(--font-weight-medium);
  color: var(--color-ink-muted);
  cursor: pointer;
  transition: background-color 150ms ease, color 150ms ease, box-shadow 150ms ease;
}

.mode-btn.is-active-mode {
  background-color: var(--surface-white-page);
  color: var(--color-ink);
  font-weight: var(--font-weight-semibold);
  box-shadow: var(--shadow-xs);
}

.tutor-thread-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--spacing-8);
}

.thread-select {
  flex: 1;
  min-width: 0;
  min-height: 32px;
  padding: 4px 10px;
  font-size: var(--text-label);
}

.qa-stream {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  display: flex;
  flex-direction: column;
  gap: var(--spacing-12);
  padding: 4px 4px 12px 0;
  margin-bottom: var(--spacing-12);
}

.qa-entry {
  padding: var(--spacing-16);
  border: 1px solid var(--color-hairline);
  border-radius: var(--radius-lg);
  background-color: var(--surface-white-page);
}

.qa-entry.user {
  align-self: flex-end;
  max-width: 90%;
  background-color: var(--surface-sidebar);
  border-color: var(--color-hairline);
  border-radius: var(--radius-lg);
  padding: var(--spacing-12) var(--spacing-16);
}

.qa-meta {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: var(--spacing-8);
  margin-bottom: var(--spacing-8);
}

.qa-author {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: var(--text-xs);
  font-weight: var(--font-weight-semibold);
  color: var(--color-ink-muted);
}

.qa-dot {
  width: 7px;
  height: 7px;
  border-radius: var(--radius-pills);
  background-color: var(--brand-600);
}

.bm-question {
  font-size: var(--text-label);
  color: var(--color-ink-secondary);
  margin-bottom: var(--spacing-8);
  padding-left: var(--spacing-8);
  border-left: 2px solid var(--brand-600);
}

.qa-body {
  white-space: pre-wrap;
  line-height: var(--leading-body);
  font-size: var(--text-sm);
  color: var(--color-ink);
}

.md-content {
  white-space: normal;
  word-break: break-word;
}

.md-content :deep(p) {
  margin: 0 0 8px;
}

.md-content :deep(p:last-child) {
  margin-bottom: 0;
}

.md-content :deep(ul),
.md-content :deep(ol) {
  margin: 6px 0 8px;
  padding-left: 20px;
}

.md-content :deep(blockquote) {
  margin: 8px 0;
  padding: 6px 12px;
  border-left: 3px solid var(--color-ink);
  background: var(--surface-sidebar);
  color: var(--color-ink-secondary);
}

.md-content :deep(pre) {
  margin: var(--spacing-8) 0;
  padding: var(--spacing-12) var(--spacing-16);
  overflow-x: auto;
  border-radius: var(--radius-md);
  background: var(--neutral-900);
  color: var(--neutral-100);
  font-size: var(--text-label);
}

.md-content :deep(code) {
  font-family: var(--font-mono);
  font-size: 0.9em;
  background: var(--surface-sidebar);
  padding: 1px 5px;
  border-radius: 4px;
}

.md-content :deep(pre code) {
  background: transparent;
  color: inherit;
  padding: 0;
}

.md-content :deep(.katex-display) {
  margin: 8px 0;
  overflow-x: auto;
}

.stream-cursor {
  display: inline-block;
  margin-left: 2px;
  animation: blink-cursor 0.9s steps(1) infinite;
  color: var(--color-brand);
}

@keyframes blink-cursor {
  50% {
    opacity: 0;
  }
}

.citations-block {
  margin-top: 12px;
  padding-top: 10px;
  border-top: 1px solid var(--color-hairline);
}

.cit-list {
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.cit-card {
  padding: 9px 11px;
  border-radius: 6px;
  border: 1px solid var(--color-hairline);
  background-color: var(--surface-subtle);
  cursor: pointer;
  transition: border-color 140ms ease, background-color 140ms ease;
}

.cit-card:hover {
  border-color: var(--color-border-strong);
  background-color: var(--surface-sidebar);
}

.cit-card--static {
  cursor: default;
}

.cit-card--static:hover {
  border-color: var(--color-hairline);
  background-color: var(--surface-subtle);
}

.cit-link {
  color: var(--color-brand);
  font-weight: var(--font-weight-medium);
  font-size: var(--text-label);
}

.cit-link--static {
  color: var(--color-ink);
}

.cit-snippet {
  font-size: var(--text-xs);
  color: var(--color-ink-muted);
  margin-top: var(--spacing-4);
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
  overflow: hidden;
}

.qa-toolbar {
  display: flex;
  flex-wrap: wrap;
  gap: var(--spacing-4);
  margin-top: var(--spacing-12);
  padding-top: var(--spacing-8);
  border-top: 1px solid var(--color-hairline);
}

.followup-bar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
  margin-top: 8px;
}

.followup-label {
  font-size: var(--text-xs);
  color: var(--color-ink-muted);
}

.followup-chip {
  border: 1px solid var(--color-border-strong);
  background-color: var(--surface-subtle);
  color: var(--color-ink-secondary);
  border-radius: var(--radius-pills);
  padding: 3px 10px;
  font-size: var(--text-xs);
  line-height: 1.5;
  cursor: pointer;
  transition: background-color 140ms ease, border-color 140ms ease, color 140ms ease;
}

.followup-chip:hover:not(:disabled) {
  background-color: var(--surface-sidebar);
  border-color: var(--brand-500);
  color: var(--color-ink);
}

.followup-chip:disabled {
  opacity: 0.55;
  cursor: not-allowed;
}

.report-box {
  display: flex;
  align-items: center;
  gap: var(--spacing-8);
  margin-top: var(--spacing-8);
  padding: var(--spacing-8);
  background-color: var(--surface-sidebar);
  border: 1px solid var(--color-hairline);
  border-radius: var(--radius-md);
}

.is-active-vote {
  background-color: var(--color-active-grey);
  color: var(--color-ink);
  font-weight: var(--font-weight-semibold);
}

.ask-composer {
  flex-shrink: 0;
  display: flex;
  flex-direction: column;
  gap: var(--spacing-8);
  border: 1px solid var(--color-border-strong);
  border-radius: var(--radius-lg);
  background-color: var(--surface-white-page);
  box-shadow: var(--shadow-inset);
  padding: var(--spacing-12);
  transition: border-color 150ms ease, box-shadow 150ms ease;
}

.ask-composer:focus-within {
  border-color: var(--brand-500);
  box-shadow: var(--shadow-inset), 0 0 0 3px rgba(35, 131, 226, 0.16);
}

.ctx-chip {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 4px 10px;
  border-radius: var(--radius-sm);
  background-color: var(--brand-100);
  color: var(--brand-700);
  font-size: var(--text-xs);
  cursor: pointer;
  width: fit-content;
  max-width: 100%;
}

.composer-textarea {
  width: 100%;
  border: none;
  outline: none;
  resize: none;
  background: transparent;
  font-size: var(--text-sm);
  line-height: 1.55;
  color: var(--color-ink);
  padding: 0;
}

.composer-textarea::placeholder {
  color: var(--color-ink-subtle);
}

.ask-actions {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 8px;
  padding-top: 8px;
  border-top: 1px solid var(--color-hairline);
}

@media (max-width: 1120px) {
  .tutor-doc {
    height: auto;
    max-height: none;
    min-height: 460px;
  }

  .qa-stream {
    max-height: 520px;
  }
}
</style>
