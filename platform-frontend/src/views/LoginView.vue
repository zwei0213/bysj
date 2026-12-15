<script setup>
import { ref } from 'vue'
import { useRouter } from 'vue-router'
import { useAuthStore } from '../stores/auth'

const auth = useAuthStore()
const router = useRouter()

const mode = ref('login')
const loginForm = ref({ username: '', password: '' })
const regForm = ref({
  username: '',
  display_name: '',
  email: '',
  password: '',
  confirm_password: '',
  role: 'student',
})
const errorMsg = ref('')
const loading = ref(false)

function navigateByRole(user) {
  if (user.role === 'admin') router.push('/admin')
  else if (user.role === 'teacher' && user.teacher_approved) router.push('/teacher')
  else router.push('/student')
}

async function handleLogin() {
  errorMsg.value = ''
  if (!loginForm.value.username.trim() || !loginForm.value.password) {
    errorMsg.value = '请输入登录账号与密码'
    return
  }
  loading.value = true
  try {
    const user = await auth.login(loginForm.value.username.trim(), loginForm.value.password)
    navigateByRole(user)
  } catch (err) {
    errorMsg.value = err.message || '登录认证失败'
  } finally {
    loading.value = false
  }
}

async function handleRegister() {
  errorMsg.value = ''
  const uname = regForm.value.username.trim()
  if (!uname || !regForm.value.display_name.trim()) {
    errorMsg.value = '请填写登录账号与真实姓名'
    return
  }
  if (uname.length < 3 || !/^[A-Za-z0-9_.-]+$/.test(uname)) {
    errorMsg.value = '登录账号至少 3 位，仅支持字母、数字及 _ . -'
    return
  }
  if (!regForm.value.password) {
    errorMsg.value = '请输入注册密码'
    return
  }
  if (regForm.value.password.trim() !== regForm.value.password || regForm.value.password.length < 8) {
    errorMsg.value = '密码长度不能少于 8 位，且首尾不能包含空白字符'
    return
  }
  if (regForm.value.password !== regForm.value.confirm_password) {
    errorMsg.value = '两次输入的密码不一致'
    return
  }
  loading.value = true
  try {
    const user = await auth.register({
      username: regForm.value.username.trim(),
      display_name: regForm.value.display_name.trim(),
      email: regForm.value.email.trim(),
      password: regForm.value.password,
      role: regForm.value.role,
    })
    navigateByRole(user)
  } catch (err) {
    errorMsg.value = err.message || '账号注册失败'
  } finally {
    loading.value = false
  }
}
</script>

<template>
  <main class="auth-shell">
    <section class="auth-card">
      <div class="auth-card-head">
        <div class="auth-brand-row">
          <span class="auth-monogram" aria-hidden="true">知</span>
          <span class="auth-brand-name">知心智学</span>
        </div>
        <h1 class="auth-heading">{{ mode === 'login' ? '欢迎回到学习空间' : '创建平台账号' }}</h1>
        <p class="auth-sub">
          {{ mode === 'login' ? '登录后继续课程视频学习、AI 溯源答疑与薄弱点巩固。' : '注册学员或教师账号，快速接入课程知识空间。' }}
        </p>
      </div>

      <div class="mode-segment">
        <button
          type="button"
          class="seg-btn"
          :class="{ active: mode === 'login' }"
          @click="mode = 'login'; errorMsg = ''"
        >
          账号登录
        </button>
        <button
          type="button"
          class="seg-btn"
          :class="{ active: mode === 'register' }"
          @click="mode = 'register'; errorMsg = ''"
        >
          新用户注册
        </button>
      </div>

      <form v-if="mode === 'login'" @submit.prevent="handleLogin" class="form-stack">
        <div class="field">
          <label class="label-text" for="login-username">登录账号</label>
          <input
            id="login-username"
            v-model="loginForm.username"
            class="input"
            autocomplete="username"
            placeholder="请输入账号或学工号"
          />
        </div>

        <div class="field">
          <label class="label-text" for="login-password">密码</label>
          <input
            id="login-password"
            v-model="loginForm.password"
            type="password"
            class="input"
            autocomplete="current-password"
            placeholder="请输入登录密码"
          />
        </div>

        <div v-if="errorMsg" class="callout callout-danger" role="alert">
          <span class="callout-icon" aria-hidden="true">!</span>
          <span>{{ errorMsg }}</span>
        </div>

        <button type="submit" class="btn btn-primary submit-full" :disabled="loading">
          {{ loading ? '正在验证身份...' : '进入工作区 →' }}
        </button>
      </form>

      <form v-else @submit.prevent="handleRegister" class="form-stack">
        <div class="field">
          <label class="label-text" for="reg-role">注册身份</label>
          <select id="reg-role" v-model="regForm.role" class="select">
            <option value="student">学员账号（注册后立即开通选课学习）</option>
            <option value="teacher">授课教师入驻（提交后由管理员审核开通）</option>
          </select>
        </div>

        <div class="grid-2-auth">
          <div class="field">
            <label class="label-text" for="reg-username">登录账号</label>
            <input id="reg-username" v-model="regForm.username" class="input" placeholder="学工号/用户名" />
          </div>
          <div class="field">
            <label class="label-text" for="reg-name">真实姓名</label>
            <input id="reg-name" v-model="regForm.display_name" class="input" placeholder="姓名或昵称" />
          </div>
        </div>

        <div class="field">
          <label class="label-text" for="reg-email">联系邮箱</label>
          <input id="reg-email" v-model="regForm.email" type="email" class="input" placeholder="常用联系邮箱（选填）" />
        </div>

        <div class="grid-2-auth">
          <div class="field">
            <label class="label-text" for="reg-password">设置密码</label>
            <input id="reg-password" v-model="regForm.password" type="password" class="input" placeholder="至少 8 位登录密码" />
          </div>
          <div class="field">
            <label class="label-text" for="reg-confirm">确认密码</label>
            <input id="reg-confirm" v-model="regForm.confirm_password" type="password" class="input" placeholder="再次输入密码" />
          </div>
        </div>

        <div v-if="errorMsg" class="callout callout-danger" role="alert">
          <span class="callout-icon" aria-hidden="true">!</span>
          <span>{{ errorMsg }}</span>
        </div>

        <button type="submit" class="btn btn-primary submit-full" :disabled="loading">
          {{ loading ? '创建中...' : '创建账号并进入 →' }}
        </button>
      </form>
    </section>
  </main>
</template>

<style scoped>
.auth-shell {
  min-height: 100vh;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: var(--spacing-24);
  background-color: var(--surface-sidebar);
}

.auth-card {
  width: min(440px, 100%);
  background: var(--surface-white-page);
  border-top: 3px solid var(--brand-600); /* Subtle top brand accent (§8.2) */
  border-radius: var(--radius-lg);
  padding: var(--spacing-32);
  box-shadow: var(--shadow-md); /* Elevation separation on tinted page without redundant full border (§8.5.1) */
}

.auth-card-head {
  margin-bottom: var(--spacing-24);
}

.auth-brand-row {
  display: inline-flex;
  align-items: center;
  gap: var(--spacing-8);
  margin-bottom: var(--spacing-16);
}

.auth-monogram {
  width: 28px;
  height: 28px;
  border-radius: var(--radius-md);
  background-color: var(--neutral-900);
  color: #ffffff;
  font-size: var(--text-sm);
  font-weight: var(--font-weight-semibold);
  display: inline-flex;
  align-items: center;
  justify-content: center;
}

.auth-brand-name {
  font-size: var(--text-sm);
  font-weight: var(--font-weight-semibold);
  color: var(--color-ink-secondary);
}

.auth-heading {
  font-size: var(--text-xl);
  font-weight: var(--font-weight-semibold);
  line-height: var(--leading-heading);
  letter-spacing: -0.02em;
  color: var(--color-ink);
}

.auth-sub {
  margin-top: var(--spacing-8);
  font-size: var(--text-sm);
  color: var(--color-ink-muted);
  line-height: 1.55;
}

.mode-segment {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: var(--spacing-4);
  padding: var(--spacing-4);
  border-radius: var(--radius-md);
  background-color: var(--neutral-100);
  box-shadow: var(--shadow-inset);
  margin-bottom: var(--spacing-24);
}

.seg-btn {
  padding: 8px 12px;
  border: none;
  border-radius: var(--radius-sm);
  background: transparent;
  color: var(--color-ink-muted);
  font-size: var(--text-sm);
  font-weight: var(--font-weight-medium);
  cursor: pointer;
  transition: background-color 150ms ease, color 150ms ease, box-shadow 150ms ease;
}

.seg-btn:hover {
  color: var(--color-ink);
}

.seg-btn.active {
  background: var(--surface-white-page);
  color: var(--color-ink);
  font-weight: var(--font-weight-semibold);
  box-shadow: var(--shadow-xs);
}

.form-stack {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-16); /* Outer > inner strictly enforced (§3.6.a) */
}

.grid-2-auth {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: var(--spacing-12);
}

.field {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-4);
}

.submit-full {
  width: 100%;
  min-height: 42px;
  padding: 10px 16px;
  font-size: var(--text-base);
  margin-top: var(--spacing-8);
}

@media (max-width: 480px) {
  .auth-card {
    padding: var(--spacing-24) var(--spacing-20);
  }
  .grid-2-auth {
    grid-template-columns: 1fr;
  }
}
</style>
