<script setup>
import { ref, watch } from 'vue'
import { adminApi } from '../../../api/modules/admin'

const props = defineProps({
  initialRuntimeConfig: { type: Object, required: true },
})
const emit = defineEmits(['notify', 'refresh'])

const DASHSCOPE_DEFAULT_BASE_URL = 'https://dashscope.aliyuncs.com/compatible-mode/v1'
const DASHSCOPE_DEFAULT_MODEL = 'qwen-plus'
const DASHSCOPE_DEFAULT_EMBEDDING = 'text-embedding-v4'
const DASHSCOPE_DEFAULT_ASR_MODEL = 'paraformer-v2'
const DASHSCOPE_DEFAULT_OCR_MODEL = 'qwen-vl-ocr'

const localConfig = ref({
  active_provider: 'openai',
  asr_provider: 'dashscope',
  confidence_threshold: 0.28,
  student_rate_limit: 30,
  teacher_rate_limit: 60,
  openai_base_url: '',
  openai_api_key_input: '',
  openai_api_key_masked: '',
  has_openai_api_key: false,
  openai_model: '',
  openai_embedding_model: '',
  openai_asr_model: '',
  openai_ocr_model: '',
  gemini_api_key_input: '',
  gemini_api_key_masked: '',
  has_gemini_api_key: false,
  gemini_model: '',
  gemini_embedding_model: '',
  input_filter_enabled: true,
  output_filter_enabled: true,
})
const blockedKwStr = ref('')
const saving = ref(false)
const errorTip = ref('')

watch(
  () => props.initialRuntimeConfig,
  (cfg) => {
    const rl = cfg?.rate_limit_per_minute
    const stuLimit =
      typeof rl === 'object' && rl !== null
        ? (rl.student ?? 30)
        : (cfg?.student_rate_limit_per_minute ?? (typeof rl === 'number' ? rl : 30))
    const teaLimit =
      typeof rl === 'object' && rl !== null
        ? (rl.teacher ?? 60)
        : (cfg?.teacher_rate_limit_per_minute ?? (typeof rl === 'number' ? rl * 2 : 60))

    const gw = cfg?.model_gateway || {}
    const sf = cfg?.safety_filter || {}
    localConfig.value = {
      active_provider: cfg?.active_provider && cfg.active_provider !== 'local' ? cfg.active_provider : 'openai',
      asr_provider: (gw.asr_provider && gw.asr_provider !== 'gemini') ? gw.asr_provider : ((cfg?.asr_provider && cfg.asr_provider !== 'gemini') ? cfg.asr_provider : 'dashscope'),
      confidence_threshold: cfg?.confidence_threshold ?? 0.28,
      student_rate_limit: Number(stuLimit || 30),
      teacher_rate_limit: Number(teaLimit || 60),
      openai_base_url: gw.openai_base_url ?? cfg?.openai_base_url ?? '',
      openai_api_key_input: '',
      openai_api_key_masked: gw.openai_api_key_masked || '',
      has_openai_api_key: Boolean(gw.has_openai_api_key),
      openai_model: gw.openai_model ?? cfg?.openai_model ?? '',
      openai_embedding_model: gw.openai_embedding_model ?? cfg?.openai_embedding_model ?? '',
      openai_asr_model: gw.openai_asr_model ?? cfg?.openai_asr_model ?? '',
      openai_ocr_model: gw.openai_ocr_model ?? cfg?.openai_ocr_model ?? '',
      gemini_api_key_input: '',
      gemini_api_key_masked: gw.gemini_api_key_masked || '',
      has_gemini_api_key: Boolean(gw.has_gemini_api_key),
      gemini_model: gw.gemini_model ?? cfg?.gemini_model ?? 'gemini-2.5-flash',
      gemini_embedding_model: gw.gemini_embedding_model ?? cfg?.gemini_embedding_model ?? 'text-embedding-004',
      input_filter_enabled: sf.input_filter_enabled !== false,
      output_filter_enabled: sf.output_filter_enabled !== false,
    }
    blockedKwStr.value = (sf.blocked_keywords || []).join(', ')
  },
  { immediate: true }
)

function applyDashScopePreset() {
  localConfig.value.active_provider = 'openai'
  localConfig.value.asr_provider = 'dashscope'
  localConfig.value.openai_base_url = DASHSCOPE_DEFAULT_BASE_URL
  localConfig.value.openai_model = DASHSCOPE_DEFAULT_MODEL
  localConfig.value.openai_embedding_model = DASHSCOPE_DEFAULT_EMBEDDING
  localConfig.value.openai_asr_model = DASHSCOPE_DEFAULT_ASR_MODEL
  localConfig.value.openai_ocr_model = DASHSCOPE_DEFAULT_OCR_MODEL
  emit('notify', '已填入阿里云百炼预设参数，点击「保存运行时配置」后生效。')
}

async function saveRuntimeConfig() {
  if (saving.value) return
  saving.value = true
  errorTip.value = ''
  try {
    const kws = blockedKwStr.value.split(/[,，]/).map((s) => s.trim()).filter(Boolean)
    const modelGateway = {
      openai_base_url: String(localConfig.value.openai_base_url || '').trim(),
      openai_model: String(localConfig.value.openai_model || '').trim(),
      openai_embedding_model: String(localConfig.value.openai_embedding_model || '').trim(),
      openai_asr_model: String(localConfig.value.openai_asr_model || '').trim(),
      openai_ocr_model: String(localConfig.value.openai_ocr_model || '').trim(),
      gemini_model: String(localConfig.value.gemini_model || '').trim(),
      gemini_embedding_model: String(localConfig.value.gemini_embedding_model || '').trim(),
    }
    if (String(localConfig.value.asr_provider || '').trim()) {
      modelGateway.asr_provider = String(localConfig.value.asr_provider).trim()
    }
    if ((localConfig.value.openai_api_key_input || '').trim()) {
      modelGateway.openai_api_key = localConfig.value.openai_api_key_input.trim()
    }
    if ((localConfig.value.gemini_api_key_input || '').trim()) {
      modelGateway.gemini_api_key = localConfig.value.gemini_api_key_input.trim()
    }

    await adminApi.patchAiRuntimeConfig({
      active_provider: localConfig.value.active_provider && localConfig.value.active_provider !== 'local' ? localConfig.value.active_provider : 'openai',
      confidence_threshold: Number(localConfig.value.confidence_threshold),
      model_gateway: modelGateway,
      rate_limit_per_minute: {
        student: Math.max(1, Number(localConfig.value.student_rate_limit) || 30),
        teacher: Math.max(1, Number(localConfig.value.teacher_rate_limit) || 60),
      },
      safety_filter: {
        input_filter_enabled: Boolean(localConfig.value.input_filter_enabled),
        output_filter_enabled: Boolean(localConfig.value.output_filter_enabled),
        blocked_keywords: kws,
      },
    })
    localConfig.value.openai_api_key_input = ''
    localConfig.value.gemini_api_key_input = ''
    emit('notify', '模型网关配置、密钥与安全限额已在线保存并即时生效。')
    emit('refresh')
  } catch (err) {
    errorTip.value = err.message || '保存运行时配置失败'
  } finally {
    saving.value = false
  }
}
</script>

<template>
  <div>
    <div v-if="errorTip" class="callout callout-danger doc-section" role="alert">
      <span class="callout-icon" aria-hidden="true">!</span>
      <span>{{ errorTip }}</span>
    </div>

    <!-- 1. 模型推理通道、网关与接口密钥 -->
    <section class="doc-section">
      <div class="section-header">
        <h2 class="section-title">模型推理通道、网关与密钥</h2>
        <button type="button" class="btn btn-outline btn-sm" @click="applyDashScopePreset">
          一键填入阿里云百炼预设
        </button>
      </div>

      <div class="card form-col">
        <div class="grid-2">
          <div class="field">
            <label class="label-text" for="ai-active-provider">主推理引擎通道 (Active Provider)</label>
            <select id="ai-active-provider" v-model="localConfig.active_provider" class="select">
              <option value="openai">OpenAI 兼容接口 / 百炼 (openai)</option>
              <option value="gemini">Google Gemini 多模态接口 (gemini)</option>
            </select>
          </div>
          <div class="field">
            <label class="label-text" for="ai-asr-provider">视频语音转写通道 (ASR Provider)</label>
            <select id="ai-asr-provider" v-model="localConfig.asr_provider" class="select">
              <option value="dashscope">阿里云百炼云端 ASR (dashscope)</option>
              <option value="auto">自动选择 (auto)</option>
              <option value="openai">OpenAI 兼容 Whisper (openai)</option>
              <option value="local_whisper">本地离线 Whisper (local_whisper)</option>
            </select>
          </div>
        </div>

        <div class="grid-2">
          <div class="field">
            <label class="label-text" for="ali-base-url">OpenAI 兼容接口地址 (Base URL)</label>
            <input
              id="ali-base-url"
              v-model="localConfig.openai_base_url"
              class="input"
              placeholder="例如：https://dashscope.aliyuncs.com/compatible-mode/v1 或 https://api.openai.com/v1"
            />
            <span class="field-hint">支持任意 OpenAI 兼容端点（阿里云百炼、OpenAI、vLLM / Ollama 等），不会自动覆盖既有地址。</span>
          </div>
          <div class="field">
            <label class="label-text" for="ali-api-key">
              网关 API Key
              <span v-if="localConfig.has_openai_api_key" class="badge badge-success" style="margin-left: 6px;">
                已配置（{{ localConfig.openai_api_key_masked }}）
              </span>
              <span v-else class="badge badge-warning" style="margin-left: 6px;">尚未配置密钥</span>
            </label>
            <input
              id="ali-api-key"
              v-model="localConfig.openai_api_key_input"
              type="password"
              autocomplete="new-password"
              class="input"
              :placeholder="localConfig.has_openai_api_key ? '留空保持原密钥不变，输入新密钥将覆盖更新...' : '请输入模型网关 API Key (sk-...)...'"
            />
          </div>
        </div>

        <div class="grid-2">
          <div class="field">
            <label class="label-text" for="ali-chat-model">对话与智能出题模型</label>
            <input id="ali-chat-model" v-model="localConfig.openai_model" class="input" placeholder="例如：qwen-plus / gpt-4o-mini" />
          </div>
          <div class="field">
            <label class="label-text" for="ali-embed-model">文本向量嵌入模型（选填）</label>
            <input id="ali-embed-model" v-model="localConfig.openai_embedding_model" class="input" placeholder="例如：text-embedding-v4 / text-embedding-3-small" />
          </div>
        </div>

        <div v-if="localConfig.active_provider === 'gemini'" class="grid-2">
          <div class="field">
            <label class="label-text" for="gemini-api-key">
              Google Gemini API Key
              <span v-if="localConfig.has_gemini_api_key" class="badge badge-success" style="margin-left: 6px;">
                已配置（{{ localConfig.gemini_api_key_masked }}）
              </span>
              <span v-else class="badge badge-warning" style="margin-left: 6px;">尚未配置密钥</span>
            </label>
            <input
              id="gemini-api-key"
              v-model="localConfig.gemini_api_key_input"
              type="password"
              autocomplete="new-password"
              class="input"
              :placeholder="localConfig.has_gemini_api_key ? '留空保持原密钥不变，输入新密钥将覆盖更新...' : '请输入 Gemini API Key (AIza...)...'"
            />
          </div>
          <div class="field">
            <label class="label-text" for="gemini-model">Gemini 对话与出题模型</label>
            <input id="gemini-model" v-model="localConfig.gemini_model" class="input" placeholder="例如：gemini-2.5-flash" />
          </div>
        </div>

        <div v-if="localConfig.active_provider === 'gemini'" class="grid-2">
          <div class="field">
            <label class="label-text" for="gemini-embed-model">Gemini 向量嵌入模型（选填）</label>
            <input id="gemini-embed-model" v-model="localConfig.gemini_embedding_model" class="input" placeholder="例如：text-embedding-004" />
          </div>
        </div>

        <div class="grid-2">
          <div class="field">
            <label class="label-text" for="ali-asr-model">视频语音识别模型 (ASR Model)</label>
            <input id="ali-asr-model" v-model="localConfig.openai_asr_model" class="input" placeholder="例如：paraformer-v2 / whisper-1" />
          </div>
          <div class="field">
            <label class="label-text" for="ali-ocr-model">PDF 扫描页视觉识别模型 (OCR Model)</label>
            <input id="ali-ocr-model" v-model="localConfig.openai_ocr_model" class="input" placeholder="例如：qwen-vl-ocr" />
            <span class="field-hint">文字版 PDF 本地免费提取；扫描/图片页调用配置视觉 OCR 模型，异常自动回退本地 RapidOCR。</span>
          </div>
        </div>

        <div class="grid-2">
          <div class="field">
            <label class="label-text" for="ali-confidence">低置信度转人工阈值</label>
            <input id="ali-confidence" v-model.number="localConfig.confidence_threshold" type="number" step="0.05" min="0.05" max="0.95" class="input" />
          </div>
        </div>

        <div>
          <button type="button" class="btn btn-primary" :disabled="saving" @click="saveRuntimeConfig">
            {{ saving ? '保存中...' : '保存运行时配置' }}
          </button>
        </div>
      </div>
    </section>

    <!-- 2. 限流与安全过滤策略 -->
    <section class="doc-section">
      <div class="section-header">
        <h2 class="section-title">调用限流与内容安全策略</h2>
      </div>

      <div class="card form-col">
        <div class="grid-2">
          <div class="field">
            <label class="label-text" for="rl-student">学生每分钟智能服务调用限额（次/分钟）</label>
            <input id="rl-student" v-model.number="localConfig.student_rate_limit" type="number" min="1" max="600" class="input" />
          </div>
          <div class="field">
            <label class="label-text" for="rl-teacher">授课教师每分钟智能服务调用限额（次/分钟）</label>
            <input id="rl-teacher" v-model.number="localConfig.teacher_rate_limit" type="number" min="1" max="1200" class="input" />
          </div>
        </div>

        <div class="grid-2">
          <label class="check-row">
            <input type="checkbox" v-model="localConfig.input_filter_enabled" />
            <span>启用输入提问敏感词拦截</span>
          </label>
          <label class="check-row">
            <input type="checkbox" v-model="localConfig.output_filter_enabled" />
            <span>启用输出回答敏感词脱敏</span>
          </label>
        </div>

        <div class="field">
          <label class="label-text" for="safety-kw">双向拦截敏感词（逗号分隔）</label>
          <input id="safety-kw" v-model="blockedKwStr" class="input" placeholder="输入需拦截的敏感词汇..." />
        </div>

        <div>
          <button type="button" class="btn btn-primary" :disabled="saving" @click="saveRuntimeConfig">
            {{ saving ? '保存中...' : '保存运行时配置' }}
          </button>
        </div>
      </div>
    </section>
  </div>
</template>

<style scoped>
.grid-2 {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: var(--spacing-16);
}

@media (max-width: 640px) {
  .grid-2 {
    grid-template-columns: 1fr;
  }
}

.form-col {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-16);
}

.field {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-4);
}

.check-row {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  font-size: var(--text-label);
  color: var(--color-ink);
  cursor: pointer;
}
</style>
