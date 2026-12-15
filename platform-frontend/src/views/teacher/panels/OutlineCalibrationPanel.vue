<script setup>
import { ref, computed, watch, onUnmounted } from 'vue'
import { formatSeconds } from '../../../api/client'
import { teacherApi } from '../../../api/modules/teacher'
import { formatStatus, formatSourceType } from '../../../utils/labels'

const props = defineProps({
  course: { type: Object, required: true },
})
const emit = defineEmits(['notify', 'refresh-courses'])

const selectedVideoId = ref('')
const videoMeta = ref(null)
const outlineVersions = ref([])
const editableChapters = ref([])
const changeNote = ref('教师人工微调章节标题、提要与跳转时间戳')
const syncingJob = ref(false)
const retryingJob = ref(false)
const jobProgress = ref(0)
const savingVersion = ref(false)
const regeneratingIdx = ref(-1)
const dragIndex = ref(null)
const failedErrorMsg = ref('')
const regenErrorMsg = ref('')
const actionErrorMsg = ref('')
const showQualityBox = ref(false)
const qualityReason = ref('')
const submittingQuality = ref(false)

let pollTimer = null
let isUnmounted = false
let selectSeq = 0
let pollErrorCount = 0
let localChapterSeed = 0

const isProcessing = computed(() => videoMeta.value?.outline_status === 'processing')

function clearPoll() {
  if (pollTimer) {
    clearInterval(pollTimer)
    pollTimer = null
  }
}

onUnmounted(() => {
  isUnmounted = true
  selectSeq += 1
  clearPoll()
})

function decorateChapters(rawChapters) {
  return JSON.parse(JSON.stringify(rawChapters || [])).map((ch) => ({
    ...ch,
    _localKey: ch.chapter_id || `loc_${++localChapterSeed}`,
    knowledge_points: Array.isArray(ch.knowledge_points) ? ch.knowledge_points : [],
    _kpStr: (ch.knowledge_points || []).join(', '),
    _instruction: '',
  }))
}

function syncKpArray(ch) {
  ch.knowledge_points = String(ch._kpStr || '')
    .split(/[,，]/)
    .map((s) => s.trim())
    .filter(Boolean)
}

async function selectVideo(vid) {
  const seq = ++selectSeq
  selectedVideoId.value = vid
  clearPoll()
  pollErrorCount = 0
  jobProgress.value = 0
  failedErrorMsg.value = ''
  regenErrorMsg.value = ''
  actionErrorMsg.value = ''
  if (!vid) {
    videoMeta.value = null
    outlineVersions.value = []
    editableChapters.value = []
    return
  }
  try {
    const res = await teacherApi.fetchOutlineVersions(vid)
    if (isUnmounted || seq !== selectSeq) return
    videoMeta.value = res.video || null
    outlineVersions.value = res.versions || []
    editableChapters.value = outlineVersions.value.length
      ? decorateChapters(outlineVersions.value[0].chapters || [])
      : []

    if (videoMeta.value?.outline_status === 'processing') {
      await pollVideoJob()
      if (!isUnmounted && seq === selectSeq && videoMeta.value?.outline_status === 'processing') {
        clearPoll()
        pollTimer = setInterval(() => pollVideoJob(), 3000)
      }
    } else if (videoMeta.value?.outline_status === 'failed') {
      try {
        const syncRes = await teacherApi.syncVideoJob(vid)
        if (isUnmounted || seq !== selectSeq) return
        failedErrorMsg.value = syncRes?.error_message || '智能章节化任务执行失败，请检查模型 API 配置或视频音轨/字幕后重试。'
      } catch {
        if (isUnmounted || seq !== selectSeq) return
        failedErrorMsg.value = '智能章节化任务执行失败，请检查模型 API 配置。'
      }
    }
  } catch (err) {
    if (isUnmounted || seq !== selectSeq) return
    actionErrorMsg.value = err.message || '加载视频提纲版本失败'
  }
}

async function handleRetryVideoJob() {
  const targetVid = selectedVideoId.value
  if (!targetVid || retryingJob.value) return
  retryingJob.value = true
  failedErrorMsg.value = ''
  actionErrorMsg.value = ''
  try {
    await teacherApi.retryVideoJob(targetVid)
    emit('notify', '已重新提交视频智能章节化任务，正在后台处理...')
    emit('refresh-courses')
    await selectVideo(targetVid)
  } catch (err) {
    actionErrorMsg.value = err.message || '重新提交章节化任务失败'
  } finally {
    retryingJob.value = false
  }
}

async function pollVideoJob() {
  const targetVid = selectedVideoId.value
  const seq = selectSeq
  if (!targetVid || syncingJob.value || isUnmounted) return
  syncingJob.value = true
  try {
    const syncRes = await teacherApi.syncVideoJob(targetVid)
    if (isUnmounted || seq !== selectSeq || selectedVideoId.value !== targetVid) return
    pollErrorCount = 0
    jobProgress.value = Math.max(0, Math.min(100, Number(syncRes?.progress ?? 0)))
    if (syncRes.outline_status !== 'processing') {
      clearPoll()
      emit('refresh-courses')
      await selectVideo(targetVid)
      if (isUnmounted) return
      if (syncRes.outline_status === 'draft_review') {
        emit('notify', '视频语音转写与章节初稿已生成，请校准后发布。')
      } else if (syncRes.outline_status === 'failed') {
        const msg = syncRes.error_message || '可在管理端重试'
        failedErrorMsg.value = msg
        emit('notify', `智能处理任务失败：${msg}`)
      }
    }
  } catch (err) {
    if (!isUnmounted && seq === selectSeq) {
      pollErrorCount += 1
      actionErrorMsg.value = err.message || '同步视频处理进度失败'
      if (pollErrorCount >= 5) {
        clearPoll()
        actionErrorMsg.value = `${actionErrorMsg.value}（多次同步失败，已暂停自动轮询，请点击手动重试）`
      }
    }
  } finally {
    syncingJob.value = false
  }
}

watch(
  () => props.course,
  (crs) => {
    const vids = crs?.videos || []
    if (selectedVideoId.value && vids.some((v) => v.id === selectedVideoId.value)) {
      return
    }
    const preferred =
      vids.find((v) => v.outline_status === 'processing') ||
      vids.find((v) => v.outline_status !== 'published') ||
      vids[0]
    selectVideo(preferred?.id || '')
  },
  { immediate: true }
)

function loadVersionIntoEditor(ver) {
  editableChapters.value = decorateChapters(ver.chapters || [])
}

function onDragStart(idx) {
  dragIndex.value = idx
}

function onDropChapter(targetIdx) {
  if (dragIndex.value === null || dragIndex.value === targetIdx) return
  const moved = editableChapters.value.splice(dragIndex.value, 1)[0]
  editableChapters.value.splice(targetIdx, 0, moved)
  editableChapters.value.forEach((c, i) => {
    c.order_index = i + 1
  })
  dragIndex.value = null
}

function addEmptyChapter() {
  const last = editableChapters.value[editableChapters.value.length - 1]
  const startSec = last ? Number(last.end_sec || 0) : 0
  const maxDur = Number(videoMeta.value?.duration_sec || startSec + 120)
  const endSec = Math.max(startSec + 60, maxDur)
  editableChapters.value.push({
    chapter_id: '',
    _localKey: `loc_${++localChapterSeed}`,
    order_index: editableChapters.value.length + 1,
    title: `新增第 ${editableChapters.value.length + 1} 节`,
    summary: '',
    start_sec: startSec,
    end_sec: endSec,
    knowledge_points: [],
    _kpStr: '',
    _instruction: '',
  })
}

function deleteChapter(idx) {
  editableChapters.value.splice(idx, 1)
  editableChapters.value.forEach((c, i) => {
    c.order_index = i + 1
  })
}

function splitChapter(idx) {
  const ch = editableChapters.value[idx]
  syncKpArray(ch)
  const start = Number(ch.start_sec || 0)
  const end = Number(ch.end_sec || start)
  if (end - start < 2) {
    actionErrorMsg.value = '当前章节时长不足 2 秒，无法继续拆分'
    return
  }
  actionErrorMsg.value = ''
  const mid = Math.floor((start + end) / 2)
  editableChapters.value.splice(idx + 1, 0, {
    chapter_id: '',
    _localKey: `loc_${++localChapterSeed}`,
    order_index: idx + 2,
    title: `${ch.title}（续）`,
    summary: ch.summary,
    start_sec: mid,
    end_sec: ch.end_sec,
    knowledge_points: [...(ch.knowledge_points || [])],
    _kpStr: (ch.knowledge_points || []).join(', '),
    _instruction: '',
  })
  ch.end_sec = mid
  editableChapters.value.forEach((c, i) => {
    c.order_index = i + 1
  })
}

function mergeWithNext(idx) {
  if (idx >= editableChapters.value.length - 1) return
  const cur = editableChapters.value[idx]
  const nxt = editableChapters.value[idx + 1]
  syncKpArray(cur)
  syncKpArray(nxt)
  cur.title = `${cur.title} 与 ${nxt.title}`
  cur.summary = `${cur.summary} ${nxt.summary}`.trim()
  cur.end_sec = nxt.end_sec
  cur.knowledge_points = Array.from(new Set([...(cur.knowledge_points || []), ...(nxt.knowledge_points || [])]))
  cur._kpStr = cur.knowledge_points.join(', ')
  editableChapters.value.splice(idx + 1, 1)
  editableChapters.value.forEach((c, i) => {
    c.order_index = i + 1
  })
}

async function regenerateSingleChapter(idx) {
  const ch = editableChapters.value[idx]
  if (!selectedVideoId.value || regeneratingIdx.value !== -1) return
  regeneratingIdx.value = idx
  regenErrorMsg.value = ''
  try {
    const res = await teacherApi.regenerateChapter(selectedVideoId.value, {
      start_sec: Number(ch.start_sec || 0),
      end_sec: Number(ch.end_sec || 60),
      current_title: ch.title || '',
      instruction: (ch._instruction || '').trim(),
    })
    const generated = res?.chapter || res || {}
    if (generated.title) ch.title = generated.title
    if (generated.summary !== undefined) ch.summary = generated.summary
    if (Array.isArray(generated.knowledge_points)) {
      ch.knowledge_points = generated.knowledge_points
      ch._kpStr = generated.knowledge_points.join(', ')
    }
    emit('notify', `第 ${idx + 1} 节已按最新时间段智能重新生成提要，确认无误后请保存版本。`)
  } catch (err) {
    regenErrorMsg.value = `第 ${idx + 1} 节智能重生成失败：${err.message}`
    emit('notify', regenErrorMsg.value)
  } finally {
    regeneratingIdx.value = -1
  }
}

async function saveCalibratedVersion() {
  if (!selectedVideoId.value || !editableChapters.value.length || savingVersion.value) return
  savingVersion.value = true
  actionErrorMsg.value = ''
  try {
    const normalized = editableChapters.value.map((ch, idx) => {
      syncKpArray(ch)
      return {
        chapter_id: ch.chapter_id || '',
        order_index: idx + 1,
        title: ch.title,
        summary: ch.summary,
        start_sec: Number(ch.start_sec || 0),
        end_sec: Number(ch.end_sec || 60),
        knowledge_points: ch.knowledge_points,
      }
    })
    const ver = await teacherApi.saveOutlineVersion(selectedVideoId.value, {
      chapters: normalized,
      change_note: changeNote.value,
    })
    emit('notify', `已保存人工校准快照（第 ${ver.version_no} 版）`)
    await selectVideo(selectedVideoId.value)
  } catch (err) {
    actionErrorMsg.value = err.message || '保存人工校准版本失败'
  } finally {
    savingVersion.value = false
  }
}

async function publishVersion(versionId) {
  actionErrorMsg.value = ''
  try {
    const res = await teacherApi.publishOutlineVersion(selectedVideoId.value, versionId)
    emit('notify', `提纲第 ${res.version_no} 版已正式发布，学生端现可阅读与跳转。`)
    emit('refresh-courses')
    await selectVideo(selectedVideoId.value)
  } catch (err) {
    actionErrorMsg.value = err.message || '发布提纲版本失败'
  }
}

async function submitOutlineQualityFeedback() {
  if (!selectedVideoId.value || submittingQuality.value) return
  const reason = qualityReason.value.trim()
  if (!reason) {
    actionErrorMsg.value = '请简要填写提纲质量问题说明'
    return
  }
  submittingQuality.value = true
  actionErrorMsg.value = ''
  try {
    const summaryText = editableChapters.value
      .slice(0, 6)
      .map((c, idx) => `${idx + 1}. ${c.title} (${c.start_sec}-${c.end_sec}s)`)
      .join('\n')
    await teacherApi.submitQualityFeedback(props.course.id, {
      sample_type: 'outline',
      input_text: `视频：${videoMeta.value?.title || selectedVideoId.value}`,
      model_output: summaryText || '空提纲',
      reason,
    })
    qualityReason.value = ''
    showQualityBox.value = false
    emit('notify', '已上报 AI 提纲质量问题至评测样本池。')
  } catch (err) {
    actionErrorMsg.value = err.message || '上报质量问题失败'
  } finally {
    submittingQuality.value = false
  }
}

function statusLabel(status) {
  return formatStatus(status)
}

const deletingVideoId = ref('')

async function handleDeleteVideo(v) {
  if (!v?.id || deletingVideoId.value) return
  if (typeof window !== 'undefined' && !window.confirm(`确认删除授课视频《${v.title}》吗？删除后将清理对应章节提纲与检索索引。`)) {
    return
  }
  deletingVideoId.value = v.id
  try {
    await teacherApi.deleteVideo(v.id)
    if (selectedVideoId.value === v.id) {
      selectVideo('')
    }
    emit('notify', `视频《${v.title}》已删除。`)
    emit('refresh-courses')
  } catch (err) {
    emit('notify', `删除视频失败：${err.message}`)
  } finally {
    deletingVideoId.value = ''
  }
}

function formatChangeNote(note) {
  return String(note || '')
    .replace(/ai_pipeline/gi, '智能流水线')
    .replace(/local_asr_mock|local/gi, '本地语音引擎')
    .replace(/\bAI\b/g, '智能')
}
</script>

<template>
  <div>
    <!-- 1. 授课视频讲次列表 -->
    <section class="doc-section">
      <div class="section-header">
        <h2 class="section-title">选择授课视频</h2>
        <span class="label-text">共 {{ course.videos?.length || 0 }} 讲</span>
      </div>

      <div v-if="course.videos?.length" class="block-list">
        <div
          v-for="v in course.videos"
          :key="v.id"
          class="block-row vid-row"
          :class="{ 'is-selected': selectedVideoId === v.id }"
          tabindex="0"
          @click="selectVideo(v.id)"
          @keydown.enter="selectVideo(v.id)"
        >
          <span class="block-handle" aria-hidden="true">⋮⋮</span>
          <div class="block-body vid-line">
            <div>
              <span class="vid-title">{{ v.title }}</span>
              <span class="label-text" style="margin-left: 8px;">{{ formatSeconds(v.duration_sec) }}</span>
            </div>
            <div style="display: flex; align-items: center; gap: 8px;">
              <span class="badge" :class="{ 'badge-danger': v.outline_status === 'failed' }">
                {{ statusLabel(v.outline_status) }}
              </span>
              <button
                type="button"
                class="btn btn-sm btn-danger"
                :disabled="deletingVideoId === v.id"
                @click.stop="handleDeleteVideo(v)"
              >
                {{ deletingVideoId === v.id ? '删除中...' : '删除视频' }}
              </button>
            </div>
          </div>
        </div>
      </div>

      <p v-else class="muted-text">当前课程暂无视频讲次，请在「课程 · 班级 · 资料上传」上传授课视频。</p>

      <!-- 异步章节切分实时百分比进度条 -->
      <div v-if="isProcessing" class="callout" style="margin-top: 16px; align-items: center;">
        <span class="callout-icon" aria-hidden="true">…</span>
        <div class="block-body">
          <div style="display: flex; justify-content: space-between; align-items: center; gap: 8px;">
            <strong>正在执行语音转写与章节切分</strong>
            <span class="badge badge-link">{{ jobProgress }}%</span>
          </div>
          <div class="ink-progress" style="margin: 8px 0 6px;">
            <div class="ink-progress-fill" :style="{ width: `${Math.max(5, jobProgress)}%` }"></div>
          </div>
        </div>
        <button type="button" class="btn btn-sm btn-outline" :disabled="syncingJob" @click="pollVideoJob">
          {{ syncingJob ? '同步中...' : '刷新状态' }}
        </button>
      </div>

      <!-- 智能切分、重生成或保存发布报错提示条 -->
      <div v-if="failedErrorMsg || regenErrorMsg || actionErrorMsg" class="callout" style="margin-top: 16px; border-color: #ef4444; background: #fef2f2; color: #991b1b; align-items: center;">
        <span class="callout-icon" aria-hidden="true">!</span>
        <div class="block-body">
          <strong>{{ actionErrorMsg ? '操作失败' : '智能生成失败' }}</strong>
          <div style="margin-top: 4px; font-size: 13px;">{{ actionErrorMsg || failedErrorMsg || regenErrorMsg }}</div>
        </div>
        <button
          v-if="videoMeta?.outline_status === 'failed' && !actionErrorMsg"
          type="button"
          class="btn btn-sm btn-outline"
          :disabled="retryingJob"
          @click="handleRetryVideoJob"
        >
          {{ retryingJob ? '重试提交中...' : '重新生成提纲' }}
        </button>
      </div>
    </section>

    <!-- 2. 章节提纲块编辑器 -->
    <section class="doc-section" v-if="selectedVideoId">
      <div class="section-header">
        <h2 class="section-title">章节边界与提要编辑</h2>
        <div class="btn-row">
          <button type="button" class="btn btn-outline btn-sm" @click="showQualityBox = !showQualityBox">
            {{ showQualityBox ? '收起反馈' : '上报 AI 提纲质量问题' }}
          </button>
          <button type="button" class="btn btn-outline btn-sm" @click="addEmptyChapter">+ 新增空章节</button>
          <button
            type="button"
            class="btn btn-primary btn-sm"
            :disabled="!editableChapters.length || savingVersion"
            @click="saveCalibratedVersion"
          >
            {{ savingVersion ? '保存中...' : '保存为新校准版本' }}
          </button>
        </div>
      </div>

      <div v-if="showQualityBox" class="callout" style="margin-bottom: 16px; align-items: center;">
        <div class="block-body" style="display: flex; gap: 8px; flex-wrap: wrap; align-items: center; width: 100%;">
          <input
            v-model="qualityReason"
            class="input"
            style="flex: 1; min-width: 220px;"
            placeholder="请描述 AI 切分或提要的质量问题（如时间点偏移、要点遗漏）..."
            @keyup.enter="submitOutlineQualityFeedback"
          />
          <button
            type="button"
            class="btn btn-primary btn-sm"
            :disabled="submittingQuality"
            @click="submitOutlineQualityFeedback"
          >
            {{ submittingQuality ? '上报中...' : '提交质量样本' }}
          </button>
        </div>
      </div>

      <input
        v-model="changeNote"
        class="input"
        style="margin-bottom: 16px;"
        placeholder="填写本次人工校准说明..."
      />

      <div v-if="editableChapters.length" class="chapter-editor-list">
        <div
          v-for="(ch, idx) in editableChapters"
          :key="ch._localKey || ch.chapter_id || idx"
          class="block-row editor-block"
          draggable="true"
          @dragstart="onDragStart(idx)"
          @dragover.prevent
          @drop="onDropChapter(idx)"
        >
          <span class="block-handle" title="拖拽调整章节顺序" aria-label="拖拽调整顺序">⋮⋮</span>
          <div class="block-body editor-fields">
            <div class="ch-input-line">
              <input v-model="ch.title" class="input title-input" placeholder="章节标题" />
              <div class="sec-pair">
                <label class="label-text">起</label>
                <input v-model.number="ch.start_sec" type="number" class="input sec-input" title="起始秒" />
                <label class="label-text">止</label>
                <input v-model.number="ch.end_sec" type="number" class="input sec-input" title="结束秒" />
              </div>
            </div>

            <textarea v-model="ch.summary" class="textarea" rows="2" placeholder="章节内容提要..."></textarea>

            <input
              v-model="ch._kpStr"
              class="input"
              placeholder="本节知识点（逗号分隔，如：注意力机制, QKV 投影）"
              @blur="syncKpArray(ch)"
            />

            <!-- 单章节智能重新生成指令与工具栏 -->
            <div class="ch-action-line">
              <div class="regen-box">
                <input
                  v-model="ch._instruction"
                  class="inline-input regen-input"
                  placeholder="可选重生成提示..."
                />
                <button
                  type="button"
                  class="btn btn-outline btn-sm"
                  :disabled="regeneratingIdx !== -1"
                  @click="regenerateSingleChapter(idx)"
                >
                  {{ regeneratingIdx === idx ? '智能重生成中...' : '智能重新生成本章' }}
                </button>
              </div>

              <div class="btn-row">
                <span class="label-text" style="align-self: center; margin-right: 4px;">
                  {{ formatSeconds(ch.start_sec) }}–{{ formatSeconds(ch.end_sec) }}
                </span>
                <button type="button" class="btn btn-sm" @click="splitChapter(idx)">拆分</button>
                <button
                  v-if="idx < editableChapters.length - 1"
                  type="button"
                  class="btn btn-sm"
                  @click="mergeWithNext(idx)"
                >
                  向下合并
                </button>
                <button type="button" class="btn btn-sm btn-danger" @click="deleteChapter(idx)">删除</button>
              </div>
            </div>
          </div>
        </div>
      </div>

      <p v-else-if="!isProcessing" class="muted-text">
        当前讲次暂无章节内容，可点击右上角「+ 新增空章节」手工创建。
      </p>
    </section>

    <!-- 3. 历史版本留痕与审核发布 -->
    <section class="doc-section" v-if="outlineVersions.length">
      <div class="section-header">
        <h2 class="section-title">提纲版本历史</h2>
      </div>

      <div class="block-list">
        <div v-for="ver in outlineVersions" :key="ver.id" class="block-row ver-row">
          <span class="block-handle" aria-hidden="true">⋮⋮</span>
          <div class="block-body ver-body">
            <div>
              <strong>第 {{ ver.version_no }} 版</strong>
              <span class="badge" style="margin-left: 8px;">
                {{ ver.is_published ? '线上发布版' : formatSourceType(ver.source) }}
              </span>
              <div class="muted-text" style="font-size: 13px;">{{ formatChangeNote(ver.change_note) }}</div>
            </div>
            <div class="btn-row">
              <button type="button" class="btn btn-sm" @click="loadVersionIntoEditor(ver)">载入编辑</button>
              <button
                v-if="!ver.is_published"
                type="button"
                class="btn btn-primary btn-sm"
                @click="publishVersion(ver.id)"
              >
                发布此版本
              </button>
            </div>
          </div>
        </div>
      </div>
    </section>
  </div>
</template>

<style scoped>
.vid-row {
  cursor: pointer;
}

.vid-line,
.ver-body {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: var(--spacing-8);
  flex-wrap: wrap;
}

.vid-title {
  font-weight: var(--font-weight-medium);
}

.ink-progress {
  height: 6px;
  background-color: var(--surface-white-page);
  border-radius: var(--radius-cards);
  overflow: hidden;
}

.ink-progress-fill {
  height: 100%;
  background-color: var(--color-ink);
  transition: width 250ms ease;
}

.chapter-editor-list {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-12);
}

.editor-block {
  padding: var(--spacing-12) var(--spacing-8);
  border-bottom: 1px solid var(--color-hairline);
  border-radius: var(--radius-cards);
}

.editor-fields {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-8);
}

.ch-input-line {
  display: flex;
  align-items: center;
  gap: var(--spacing-12);
  flex-wrap: wrap;
}

.title-input {
  flex: 1;
  min-width: 200px;
  font-weight: var(--font-weight-medium);
}

.sec-pair {
  display: flex;
  align-items: center;
  gap: var(--spacing-4);
}

.sec-input {
  width: 72px;
  font-family: var(--font-mono);
}

.ch-action-line {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: var(--spacing-8);
  flex-wrap: wrap;
}

.regen-box {
  display: flex;
  align-items: center;
  gap: var(--spacing-8);
  flex-wrap: wrap;
}

.regen-input {
  width: 210px;
  font-size: 12px;
  border-bottom: 1px solid var(--color-hairline);
}

.btn-row {
  display: flex;
  gap: var(--spacing-4);
  flex-wrap: wrap;
}

.ver-row {
  padding-top: var(--spacing-8);
  padding-bottom: var(--spacing-8);
  border-bottom: 1px solid var(--color-hairline);
}
</style>
