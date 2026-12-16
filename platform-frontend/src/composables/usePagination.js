import { computed, ref, watch } from 'vue'

export function usePagination(getItems, pageSize = 8) {
  const page = ref(1)

  const allItems = computed(() => {
    const list = getItems()
    return Array.isArray(list) ? list : []
  })

  const totalItems = computed(() => allItems.value.length)
  const totalPages = computed(() => Math.max(1, Math.ceil(totalItems.value / pageSize)))

  watch(totalPages, (tp) => {
    if (page.value > tp) page.value = tp
    if (page.value < 1) page.value = 1
  })

  const pagedItems = computed(() => {
    const safePage = Math.min(Math.max(1, page.value), totalPages.value)
    const start = (safePage - 1) * pageSize
    return allItems.value.slice(start, start + pageSize)
  })

  function setPage(next) {
    const target = Math.min(Math.max(1, Number(next) || 1), totalPages.value)
    page.value = target
  }

  return {
    page,
    pageSize,
    totalItems,
    totalPages,
    pagedItems,
    setPage,
  }
}
