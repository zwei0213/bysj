<script setup>
import { computed } from 'vue'

const props = defineProps({
  page: { type: Number, required: true },
  totalPages: { type: Number, required: true },
  totalItems: { type: Number, default: 0 },
  unitLabel: { type: String, default: '条' },
})

const emit = defineEmits(['update:page'])

const currentPage = computed(() => Math.max(1, Number(props.page) || 1))
const totalPageCount = computed(() => Math.max(1, Number(props.totalPages) || 1))

const pageNumbers = computed(() => {
  const total = totalPageCount.value
  const current = Math.min(currentPage.value, total)
  if (total <= 7) {
    return Array.from({ length: total }, (_, i) => i + 1)
  }
  const pages = [1]
  const start = Math.max(2, current - 1)
  const end = Math.min(total - 1, current + 1)
  if (start > 2) pages.push('...')
  for (let i = start; i <= end; i += 1) pages.push(i)
  if (end < total - 1) pages.push('...')
  pages.push(total)
  return pages
})

function go(next) {
  const target = Number(next)
  if (!Number.isFinite(target) || target < 1 || target > totalPageCount.value || target === currentPage.value) return
  emit('update:page', target)
}
</script>

<template>
  <nav v-if="totalPageCount > 1" class="pagination-bar" aria-label="列表分页">
    <button
      type="button"
      class="btn btn-sm btn-outline"
      :disabled="currentPage <= 1"
      @click.stop="go(currentPage - 1)"
    >
      上一页
    </button>

    <div class="pagination-pages">
      <template v-for="(item, idx) in pageNumbers" :key="`${item}_${idx}`">
        <span v-if="item === '...'" class="label-text pagination-ellipsis">...</span>
        <button
          v-else
          type="button"
          class="btn btn-sm"
          :class="item === currentPage ? 'btn-primary' : 'btn-outline'"
          @click.stop="go(item)"
        >
          {{ item }}
        </button>
      </template>
    </div>

    <button
      type="button"
      class="btn btn-sm btn-outline"
      :disabled="currentPage >= totalPageCount"
      @click.stop="go(currentPage + 1)"
    >
      下一页
    </button>

    <span class="label-text pagination-summary">
      第 {{ currentPage }} / {{ totalPageCount }} 页（共 {{ totalItems }} {{ unitLabel }}）
    </span>
  </nav>
</template>

<style scoped>
.pagination-bar {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: var(--spacing-8);
  flex-wrap: wrap;
  margin-top: var(--spacing-16);
}

.pagination-pages {
  display: flex;
  align-items: center;
  gap: 4px;
  flex-wrap: wrap;
}

.pagination-ellipsis {
  padding: 0 4px;
}

.pagination-summary {
  margin-left: var(--spacing-4);
}
</style>
