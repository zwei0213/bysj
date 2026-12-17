<script setup>
import { ref, computed, watch, onMounted, onUnmounted } from 'vue'
import { teacherApi } from '../../../api/modules/teacher'

const props = defineProps({
  course: { type: Object, required: true },
})
const emit = defineEmits(['notify', 'error', 'refresh-courses', 'switch-outline'])

const AUTO_CHUNK_THRESHOLD_BYTES = 5 * 1024 * 1024
const LARGE_VIDEO_THRESHOLD_BYTES = 500 * 1024 * 1024
const EXTRA_LARGE_VIDEO_THRESHOLD_BYTES = 2 * 1024 * 1024 * 1024
const MAX_CHUNK_RETRIES = 6
const RETRY_DELAYS_MS = [800, 1600, 3000, 5000, 8000, 10000]

const videoQueue = ref([])
const selectedSubtitleFile = ref(null)
const batchKnowledgePointsStr = ref('')
const uploadingBatch = ref(false)
let isUnmounted = false
let batchAbortController = null

watch(
  () => props.course?.id,
  (newId, oldId) => {
    if (newId === oldId) return
    if (batchAbortController) {
      batchAbortController.abort()
      batchAbortController = null
    }
    videoQueue.value = []
    selectedSubtitleFile.value = null
  }
)

const batchOverallPct = computed(() => {
  if (!videoQueue.value.length) return 0
  const total = videoQueue.value.reduce((acc, item) => acc + (item.progress || 0), 0)
  return Math.round(total / videoQueue.value.length)
})

function onPickVideos(e) {
  const files = Array.from(e.target.files || [])
  const currentCourseId = props.course?.id || ''
  for (const f of files) {
    videoQueue.value.push({
      uid: `${f.name}_${f.size}_${f.lastModified}_${Math.random().toString(36).slice(2, 6)}`,
      courseId: currentCourseId,
      file: f,
      title: f.name.replace(/\.[^.]+$/, ''),
      progress: 0,
      status: 'pending',
      detailText: '',
    })
  }
  e.target.value = ''
}

function removeQueueItem(idx) {
  if (!uploadingBatch.value) videoQueue.value.splice(idx, 1)
}

function onPickSubtitle(e) {
  selectedSubtitleFile.value = e.target.files?.[0] || null
  e.target.value = ''
}

function getChunkSizeBytes(file) {
  if (file.size > EXTRA_LARGE_VIDEO_THRESHOLD_BYTES) return 16 * 1024 * 1024
  if (file.size > LARGE_VIDEO_THRESHOLD_BYTES) return 4 * 1024 * 1024
  return 2 * 1024 * 1024
}

function isRetryableUploadError(err) {
  if (!err) return true
  if (err.retryable) return true
  const st = Number(err.status || 0)
  if (!st) return true
  return st === 408 || st === 429 || st >= 500
}

function sleepMs(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms))
}

async function waitUntilOnline(maxWaitMs = 30000, shouldAbort = null) {
  if (typeof navigator === 'undefined' || navigator.onLine !== false) return
  const started = Date.now()
  while (navigator.onLine === false && Date.now() - started < maxWaitMs) {
    if (typeof shouldAbort === 'function' && shouldAbort()) return
    await sleepMs(1000)
  }
}

async function executeWithRetry(fn, { maxRetries = MAX_CHUNK_RETRIES, onRetry = null, shouldAbort = null } = {}) {
  let attempt = 0
  while (true) {
    if (typeof shouldAbort === 'function' && shouldAbort()) {
      const abortErr = new Error('上传已取消')
      abortErr.aborted = true
      throw abortErr
    }
    try {
      return await fn(attempt)
    } catch (err) {
      if (err?.aborted || (typeof shouldAbort === 'function' && shouldAbort())) {
        const abortErr = new Error('上传已取消')
        abortErr.aborted = true
        throw abortErr
      }
      attempt += 1
      if (attempt > maxRetries || !isRetryableUploadError(err)) {
        throw err
      }
      const delayMs = RETRY_DELAYS_MS[Math.min(attempt - 1, RETRY_DELAYS_MS.length - 1)]
      if (typeof onRetry === 'function') {
        await onRetry({ attempt, maxRetries, delayMs, err })
      }
      await waitUntilOnline(30000, shouldAbort)
      if (typeof shouldAbort === 'function' && shouldAbort()) {
        const abortErr = new Error('上传已取消')
        abortErr.aborted = true
        throw abortErr
      }
      await sleepMs(delayMs)
    }
  }
}

function applyUploadResult(item, uploadResult, defaultDetailText) {
  item.progress = 100
  item.status = 'done'
  if (uploadResult?.job_status === 'failed' || uploadResult?.outline_status === 'failed') {
    item.jobFailed = true
    item.jobError = uploadResult?.error_message || 'AI 章节切分任务触发失败'
    item.detailText = `视频已上传，但 AI 章节切分触发失败：${item.jobError}`
    return
  }
  item.jobFailed = false
  item.jobError = ''
  item.detailText = defaultDetailText
}

async function uploadSingleItem(item, kps, targetCourseId, signal = null) {
  const shouldAbort = () => isUnmounted || Boolean(signal?.aborted) || props.course?.id !== targetCourseId
  const file = item.file
  const useChunked = file.size > AUTO_CHUNK_THRESHOLD_BYTES
  item.status = 'uploading'
  item.progress = 0
  item.detailText = ''

  if (!useChunked) {
    const uploadResult = await executeWithRetry(
      async () => {
        const fd = new FormData()
        fd.append('video_file', file)
        if (selectedSubtitleFile.value && videoQueue.value.length === 1) {
          fd.append('subtitle_file', selectedSubtitleFile.value)
        }
        fd.append('title', item.title.trim())
        fd.append('knowledge_points', kps.join(','))
        item.detailText = '整包直传中...'
        return teacherApi.uploadVideoFile(targetCourseId, fd, (pct) => {
          item.progress = pct
        }, { signal })
      },
      {
        maxRetries: 3,
        shouldAbort,
        onRetry: ({ attempt, maxRetries, delayMs }) => {
          item.detailText = `传输中断，${(delayMs / 1000).toFixed(1)}s 后自动重传 (${attempt}/${maxRetries})...`
        },
      }
    )
    applyUploadResult(item, uploadResult, '上传完成，已触发章节切分')
    return
  }

  const chunkSizeBytes = getChunkSizeBytes(file)
  const totalChunks = Math.max(1, Math.ceil(file.size / chunkSizeBytes))
  const resumeCacheKey = `slp_chunk_${targetCourseId}_${file.name}_${file.size}_${file.lastModified}`
  const cachedUploadId = sessionStorage.getItem(resumeCacheKey) || undefined

  const initPayload = {
    upload_id: cachedUploadId,
    filename: file.name,
    file_size: file.size,
    total_size: file.size,
    chunk_size: chunkSizeBytes,
    total_chunks: totalChunks,
    title: item.title.trim(),
    knowledge_points: kps,
  }

  const initRes = await executeWithRetry(() => teacherApi.initVideoChunkUpload(targetCourseId, initPayload), {
    maxRetries: 3,
    shouldAbort,
    onRetry: ({ attempt, maxRetries }) => {
      item.detailText = `初始化断点会话波动，正在自动重试 (${attempt}/${maxRetries})...`
    },
  })

  let uploadId = initRes.upload_id || initRes.id
  if (uploadId) sessionStorage.setItem(resumeCacheKey, uploadId)
  let uploadedSet = new Set((initRes.uploaded_chunks || []).map((n) => Number(n)))
  let skippedCount = 0

  for (let idx = 0; idx < totalChunks; idx += 1) {
    if (shouldAbort()) {
      const abortErr = new Error('上传已取消')
      abortErr.aborted = true
      throw abortErr
    }
    if (uploadedSet.has(idx)) {
      skippedCount += 1
      item.progress = Math.round(((idx + 1) / totalChunks) * 95)
      item.detailText = `断点续传跳过已传分片 ${idx + 1}/${totalChunks}`
      continue
    }

    const start = idx * chunkSizeBytes
    const blob = file.slice(start, Math.min(file.size, start + chunkSizeBytes))
    let chunkAlreadySaved = false

    await executeWithRetry(
      async () => {
        if (chunkAlreadySaved || uploadedSet.has(idx)) return
        await teacherApi.uploadVideoChunk(targetCourseId, uploadId, idx, blob, (chunkPct) => {
          const ratio = (idx + chunkPct / 100) / totalChunks
          item.progress = Math.min(96, Math.round(ratio * 96))
          item.detailText = `分片 ${idx + 1}/${totalChunks} (${chunkPct}%)${skippedCount ? ` · 已续传跳过 ${skippedCount} 片` : ''}`
        }, { signal })
      },
      {
        maxRetries: MAX_CHUNK_RETRIES,
        shouldAbort,
        onRetry: async ({ attempt, maxRetries, delayMs }) => {
          item.detailText = `分片 ${idx + 1}/${totalChunks} 传输中断，${(delayMs / 1000).toFixed(1)}s 后自动重传 (${attempt}/${maxRetries})...`
          if (attempt >= 2) {
            try {
              const synced = await teacherApi.initVideoChunkUpload(targetCourseId, {
                ...initPayload,
                upload_id: uploadId,
              })
              const nextUploadId = synced.upload_id || synced.id
              if (nextUploadId && nextUploadId !== uploadId) {
                uploadId = nextUploadId
                sessionStorage.setItem(resumeCacheKey, uploadId)
              }
              uploadedSet = new Set((synced.uploaded_chunks || []).map((n) => Number(n)))
              if (uploadedSet.has(idx)) {
                chunkAlreadySaved = true
              }
            } catch {
              // 若状态同步失败则继续正常重传当前分片
            }
          }
        },
      }
    )
    uploadedSet.add(idx)
  }

  const completePayload = {
    title: item.title.trim(),
    knowledge_points: kps,
  }
  if (selectedSubtitleFile.value && videoQueue.value.length === 1) {
    completePayload.subtitle_filename = selectedSubtitleFile.value.name
    completePayload.subtitle_text = await selectedSubtitleFile.value.text()
  }

  const uploadResult = await executeWithRetry(
    async () => {
      item.detailText = '正在合并分片并启动智能语音转写...'
      return teacherApi.completeVideoChunkUpload(targetCourseId, uploadId, completePayload)
    },
    {
      maxRetries: 3,
      shouldAbort,
      onRetry: ({ attempt, maxRetries, delayMs }) => {
        item.detailText = `合并响应波动，${(delayMs / 1000).toFixed(1)}s 后自动确认合并 (${attempt}/${maxRetries})...`
      },
    }
  )
  sessionStorage.removeItem(resumeCacheKey)
  applyUploadResult(
    item,
    uploadResult,
    `分片合并完成（共 ${totalChunks} 片${skippedCount ? `，续传跳过 ${skippedCount} 片` : ''}）`
  )
}

function handleOnlineResume() {
  const curId = props.course?.id
  if (!uploadingBatch.value && curId && videoQueue.value.some((i) => i.status === 'failed' && (!i.courseId || i.courseId === curId))) {
    emit('notify', '检测到网络已恢复，正在自动续传中断的视频...')
    handleVideoBatchSubmit()
  }
}

onMounted(() => {
  if (typeof window !== 'undefined') {
    window.addEventListener('online', handleOnlineResume)
  }
})

onUnmounted(() => {
  isUnmounted = true
  if (batchAbortController) {
    batchAbortController.abort()
    batchAbortController = null
  }
  if (typeof window !== 'undefined') {
    window.removeEventListener('online', handleOnlineResume)
  }
})

async function handleVideoBatchSubmit() {
  const targetCourseId = props.course?.id
  if (!targetCourseId) {
    emit('error', '当前未选定有效课程，无法上传视频')
    return
  }

  const pendingItems = videoQueue.value.filter((i) => i.status !== 'done' && (!i.courseId || i.courseId === targetCourseId))
  if (!pendingItems.length) {
    emit('error', '请先选择一个或多个要上传的视频/音频文件')
    return
  }

  emit('error', '')
  uploadingBatch.value = true
  batchAbortController = new AbortController()
  const signal = batchAbortController.signal
  const kps = batchKnowledgePointsStr.value
    .split(/[,，]/)
    .map((s) => s.trim())
    .filter(Boolean)

  let okCount = 0
  const aiFailedItems = []
  try {
    for (const item of pendingItems) {
      if (isUnmounted || signal.aborted || props.course?.id !== targetCourseId) break
      try {
        await uploadSingleItem(item, kps, targetCourseId, signal)
        okCount += 1
        if (item.jobFailed) {
          aiFailedItems.push({ title: item.title, error: item.jobError || 'AI 章节切分触发失败' })
        }
      } catch (err) {
        if (err?.aborted) {
          item.status = 'pending'
          item.detailText = '已中止上传'
          break
        }
        item.status = 'failed'
        item.detailText = `中断（可再次点击继续断点续传）：${err.message}`
        emit('error', `视频《${item.title}》上传中断：${err.message}`)
      }
    }
    if (!isUnmounted && !signal.aborted && props.course?.id === targetCourseId && okCount > 0) {
      selectedSubtitleFile.value = null
      videoQueue.value = videoQueue.value.filter((i) => i.status !== 'done')
      if (aiFailedItems.length === okCount) {
        const detail = aiFailedItems.map((x) => `《${x.title}》(${x.error})`).join('；')
        emit('error', `视频已上传，但智能章节切分任务触发失败：${detail}。请检查 AI 服务状态后在课程大纲区重试。`)
      } else if (aiFailedItems.length > 0) {
        const aiOkCount = okCount - aiFailedItems.length
        const detail = aiFailedItems.map((x) => `《${x.title}》(${x.error})`).join('；')
        emit('notify', `成功上传 ${okCount} 个授课视频，其中 ${aiOkCount} 个已启动后台智能章节切分任务。`)
        emit('error', `以下视频的智能章节切分触发失败：${detail}。`)
      } else {
        emit('notify', `成功上传 ${okCount} 个授课视频并启动后台智能章节切分任务。`)
      }
      emit('refresh-courses')
      if (!videoQueue.value.length) emit('switch-outline')
    }
  } finally {
    if (batchAbortController?.signal === signal) {
      batchAbortController = null
    }
    uploadingBatch.value = false
  }
}
</script>

<template>
  <section class="doc-section">
    <div class="section-header">
      <h2 class="section-title">上传授课视频</h2>
    </div>

    <div class="card form-col">
      <div class="file-row">
        <label class="label-text">选择授课视频或音频（支持高清视频与音频文件，可多选）</label>
        <input type="file" multiple accept="video/*,audio/*,.mp4,.webm,.mov,.mkv,.mp3,.wav" @change="onPickVideos" />
      </div>

      <div class="file-row">
        <label class="label-text">可选预设核心知识点（逗号分隔，引导 AI 章节化聚焦）</label>
        <input v-model="batchKnowledgePointsStr" class="input" placeholder="输入核心知识点，多个用逗号分隔（选填）" />
      </div>

      <div class="file-row">
        <label class="label-text">可选外挂字幕（.srt / .vtt，单视频上传时绑定）</label>
        <input type="file" accept=".srt,.vtt" @change="onPickSubtitle" />
      </div>

      <div v-if="videoQueue.length" class="queue-box">
        <div class="section-header" style="margin-bottom: 8px;">
          <span class="label-text">待上传视频队列 ({{ videoQueue.length }} 个文件)</span>
          <span v-if="uploadingBatch" class="badge badge-link">队列总进度 {{ batchOverallPct }}%</span>
        </div>

        <div v-for="(item, idx) in videoQueue" :key="item.uid" class="queue-item">
          <div class="queue-item-head">
            <input v-model="item.title" class="inline-input queue-title-input" :disabled="uploadingBatch" />
            <div class="queue-badges">
              <button v-if="!uploadingBatch" type="button" class="btn btn-sm btn-danger" @click="removeQueueItem(idx)">
                移除
              </button>
            </div>
          </div>
          <div class="progress-line" style="margin-top: 6px;">
            <div class="ink-progress">
              <div class="ink-progress-fill" :style="{ width: `${item.progress}%` }"></div>
            </div>
            <span class="label-text">{{ item.progress }}%</span>
          </div>
          <div v-if="item.detailText" class="label-text" style="margin-top: 2px;">{{ item.detailText }}</div>
        </div>
      </div>

      <div>
        <button type="button" class="btn btn-primary" :disabled="uploadingBatch || !videoQueue.length" @click="handleVideoBatchSubmit">
          {{ uploadingBatch ? `正在批量上传 (${batchOverallPct}%)...` : `启动队列上传并触发章节切分 (${videoQueue.length})` }}
        </button>
      </div>
    </div>
  </section>
</template>

<style scoped>
.form-col { display: flex; flex-direction: column; gap: var(--spacing-12); }
.file-row { display: flex; flex-direction: column; gap: var(--spacing-4); padding: var(--spacing-8) var(--spacing-12); border: 1px solid var(--color-hairline); border-radius: var(--radius-cards); background-color: var(--surface-white-page); }
.queue-box { padding: var(--spacing-12); border: 1px solid var(--color-hairline); border-radius: var(--radius-cards); background-color: var(--surface-white-page); display: flex; flex-direction: column; gap: var(--spacing-8); }
.queue-item { padding: var(--spacing-8); border: 1px solid var(--color-hairline); border-radius: var(--radius-cards); background-color: var(--color-paper); }
.queue-item-head { display: flex; justify-content: space-between; align-items: center; gap: var(--spacing-8); flex-wrap: wrap; }
.queue-title-input { flex: 1; min-width: 160px; font-weight: var(--font-weight-medium); border-bottom: 1px solid var(--color-hairline); }
.queue-badges { display: flex; align-items: center; gap: var(--spacing-4); }
.progress-line { display: flex; align-items: center; gap: var(--spacing-12); }
.ink-progress { flex: 1; height: 6px; background-color: var(--color-hover-grey); border-radius: var(--radius-cards); overflow: hidden; }
.ink-progress-fill { height: 100%; background-color: var(--color-ink); transition: width 150ms ease; }
</style>
