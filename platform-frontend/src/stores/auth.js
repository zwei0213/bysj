import { defineStore } from 'pinia'
import { ref, computed } from 'vue'
import { commonApi } from '../api/modules/common'

function loadStoredUser() {
  const raw = localStorage.getItem('slp_user')
  if (!raw) return null
  try {
    return JSON.parse(raw)
  } catch {
    localStorage.removeItem('slp_user')
    return null
  }
}

export const useAuthStore = defineStore('auth', () => {
  const token = ref(localStorage.getItem('slp_access_token') || '')
  const refreshToken = ref(localStorage.getItem('slp_refresh_token') || '')
  const user = ref(loadStoredUser())

  if (typeof window !== 'undefined') {
    window.addEventListener('slp:auth-refreshed', (ev) => {
      const data = ev?.detail || {}
      if (data.access_token) token.value = data.access_token
      if (data.refresh_token) refreshToken.value = data.refresh_token
      if (data.user) user.value = data.user
    })
    window.addEventListener('slp:session-expired', () => {
      token.value = ''
      refreshToken.value = ''
      user.value = null
    })
  }

  const isAuthenticated = computed(() => Boolean(token.value && user.value))
  const role = computed(() => user.value?.role || '')
  const isTeacherApproved = computed(() => {
    if (!user.value) return false
    if (user.value.teacher_status) {
      return user.value.teacher_status === 'approved' || Boolean(user.value.teacher_approved)
    }
    return Boolean(user.value.teacher_approved)
  })
  const teacherStatus = computed(() => {
    if (!user.value || user.value.role !== 'teacher') return ''
    if (user.value.teacher_status) return user.value.teacher_status
    return user.value.teacher_approved ? 'approved' : 'pending'
  })
  const teacherRejectReason = computed(() => {
    return user.value?.reject_reason || user.value?.teacher_reject_reason || ''
  })

  function _persistSession(data) {
    token.value = data.access_token
    refreshToken.value = data.refresh_token || ''
    user.value = data.user
    localStorage.setItem('slp_access_token', data.access_token)
    if (data.refresh_token) {
      localStorage.setItem('slp_refresh_token', data.refresh_token)
    } else {
      localStorage.removeItem('slp_refresh_token')
    }
    localStorage.setItem('slp_user', JSON.stringify(data.user))
  }

  async function login(username, password) {
    const data = await commonApi.login(username, password)
    _persistSession(data)
    return data.user
  }

  async function register(payload) {
    const data = await commonApi.register(payload)
    _persistSession(data)
    return data.user
  }

  async function refreshProfile() {
    if (!token.value) return null
    try {
      const me = await commonApi.fetchMe()
      user.value = me
      localStorage.setItem('slp_user', JSON.stringify(me))
      return me
    } catch (err) {
      if (err?.status === 401 || err?.status === 403) {
        logout()
        return null
      }
      return user.value
    }
  }

  function logout() {
    token.value = ''
    refreshToken.value = ''
    user.value = null
    localStorage.removeItem('slp_access_token')
    localStorage.removeItem('slp_refresh_token')
    localStorage.removeItem('slp_user')
  }

  return {
    token,
    refreshToken,
    user,
    isAuthenticated,
    role,
    isTeacherApproved,
    teacherStatus,
    teacherRejectReason,
    login,
    register,
    refreshProfile,
    logout,
  }
})
