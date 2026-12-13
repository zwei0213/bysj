<script setup>
import { ref, onMounted } from 'vue'
import { adminApi } from '../../../api/modules/admin'
import { formatPermissionKey } from '../../../utils/labels'

const emit = defineEmits(['notify', 'error'])

const permRows = ref([])
const savingPerms = ref(false)
const loadError = ref('')

async function loadPermissionsMatrix() {
  loadError.value = ''
  try {
    const res = await adminApi.fetchPermissionsMatrix()
    const byRole = res?.roles || res?.matrix || res
    if (byRole && typeof byRole === 'object' && byRole.student && typeof byRole.student === 'object' && !Array.isArray(byRole.student)) {
      const keys = Object.keys({ ...byRole.student, ...byRole.teacher, ...byRole.admin })
      permRows.value = keys.map((k) => {
        const mapped = formatPermissionKey(k)
        const defaultAllow = !k.startsWith('admin:')
        return {
          key: k,
          label: mapped !== k ? mapped : (res?.labels?.[k] || k),
          student: byRole.student?.[k] !== undefined ? Boolean(byRole.student[k]) : defaultAllow,
          teacher: byRole.teacher?.[k] !== undefined ? Boolean(byRole.teacher[k]) : defaultAllow,
          admin: byRole.admin?.[k] !== undefined ? Boolean(byRole.admin[k]) : true,
        }
      })
      return
    }
    loadError.value = '权限矩阵返回格式异常，已禁止保存以免覆盖系统权限配置。'
  } catch (err) {
    permRows.value = []
    loadError.value = err?.message || '加载角色权限矩阵失败，请刷新重试。'
  }
}

async function savePermissionsMatrix() {
  if (loadError.value || !permRows.value.length) return
  savingPerms.value = true
  emit('error', '')
  try {
    const rolesPayload = { student: {}, teacher: {}, admin: {} }
    for (const r of permRows.value) {
      rolesPayload.student[r.key] = Boolean(r.student)
      rolesPayload.teacher[r.key] = Boolean(r.teacher)
      rolesPayload.admin[r.key] = Boolean(r.admin)
    }
    await adminApi.savePermissionsMatrix({ roles: rolesPayload })
    emit('notify', '三角色权限矩阵配置已保存生效。')
  } catch (err) {
    emit('error', err.message || '保存权限矩阵失败')
  } finally {
    savingPerms.value = false
  }
}

onMounted(loadPermissionsMatrix)
</script>

<template>
  <section class="doc-section">
    <div class="section-header">
      <h2 class="section-title">三角色权限矩阵配置</h2>
      <div class="row-actions">
        <button v-if="loadError" type="button" class="btn btn-sm" @click="loadPermissionsMatrix">重新加载</button>
        <button type="button" class="btn btn-primary btn-sm" :disabled="savingPerms || Boolean(loadError) || !permRows.length" @click="savePermissionsMatrix">
          {{ savingPerms ? '保存中...' : '保存权限矩阵' }}
        </button>
      </div>
    </div>

    <div v-if="loadError" class="callout callout-danger" role="alert" style="margin-bottom: 12px;">
      <span>{{ loadError }}</span>
    </div>

    <div class="table-scroll">
      <table class="data-table">
        <thead>
          <tr>
            <th>功能权限项</th>
            <th>学生</th>
            <th>授课教师</th>
            <th>平台管理员</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="p in permRows" :key="p.key">
            <td>{{ formatPermissionKey(p.key) !== p.key ? formatPermissionKey(p.key) : p.label }}</td>
            <td><input type="checkbox" v-model="p.student" /></td>
            <td><input type="checkbox" v-model="p.teacher" /></td>
            <td><input type="checkbox" v-model="p.admin" disabled /></td>
          </tr>
        </tbody>
      </table>
    </div>
  </section>
</template>
