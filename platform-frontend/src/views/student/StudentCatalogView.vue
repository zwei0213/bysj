<script setup>
import { ref, computed, onMounted } from 'vue'
import { useRouter } from 'vue-router'
import { commonApi } from '../../api/modules/common'
import { studentApi } from '../../api/modules/student'

const router = useRouter()
const courses = ref([])
const categories = ref([])
const selectedCategory = ref('')
const featuredOnly = ref(false)
const keyword = ref('')
const loading = ref(true)
const filtering = ref(false)
const enteringCourseId = ref('')
const errorMsg = ref('')

const page = ref(1)
const pageSize = 12
const totalPages = ref(1)
const totalCourses = ref(0)

const categoryOptions = computed(() => {
  const names = new Set()
  for (const c of categories.value) {
    const label = typeof c === 'string' ? c : (c?.name || c?.title || '')
    if (label) names.add(label)
  }
  for (const crs of courses.value) {
    if (crs.category) names.add(crs.category)
  }
  return Array.from(names)
})

async function loadCategories() {
  try {
    const res = await commonApi.fetchCategories()
    categories.value = res?.items || (Array.isArray(res) ? res : [])
  } catch {
    categories.value = []
  }
}

async function loadCoursesOnly(resetPage = false) {
  if (resetPage === true) {
    page.value = 1
  }
  filtering.value = true
  errorMsg.value = ''
  try {
    const courseRes = await studentApi.fetchCoursesWithMeta({
      keyword: keyword.value,
      category: selectedCategory.value,
      featuredOnly: featuredOnly.value,
      page: page.value,
      pageSize,
    })
    courses.value = courseRes.data?.items || []
    const pag = courseRes.meta?.pagination || {}
    totalCourses.value = Number(pag.total ?? courses.value.length)
    totalPages.value = Math.max(1, Number(pag.total_pages || 1))
    page.value = Math.min(Math.max(1, Number(pag.page || page.value)), totalPages.value)
  } catch (err) {
    errorMsg.value = err.message || '筛选课程目录失败'
  } finally {
    filtering.value = false
  }
}

async function selectCategory(cat) {
  selectedCategory.value = cat
  await loadCoursesOnly(true)
}

async function goPage(nextPage) {
  if (nextPage < 1 || nextPage > totalPages.value || nextPage === page.value) return
  page.value = nextPage
  await loadCoursesOnly(false)
}

async function loadAll() {
  loading.value = true
  errorMsg.value = ''
  page.value = 1
  try {
    const [courseRes] = await Promise.all([
      studentApi.fetchCoursesWithMeta({
        keyword: keyword.value,
        category: selectedCategory.value,
        featuredOnly: featuredOnly.value,
        page: page.value,
        pageSize,
      }),
      loadCategories(),
    ])
    courses.value = courseRes.data?.items || []
    const pag = courseRes.meta?.pagination || {}
    totalCourses.value = Number(pag.total ?? courses.value.length)
    totalPages.value = Math.max(1, Number(pag.total_pages || 1))
  } catch (err) {
    errorMsg.value = err.message || '加载课程目录失败'
  } finally {
    loading.value = false
  }
}

async function enrollAndOpen(course) {
  if (!course?.id || enteringCourseId.value) return
  enteringCourseId.value = course.id
  errorMsg.value = ''
  try {
    if (!course.is_enrolled) {
      await studentApi.enrollCourse(course.id)
    }
    router.push(`/student/courses/${course.id}`)
  } catch (err) {
    errorMsg.value = err.message || '选修或进入课程失败'
  } finally {
    enteringCourseId.value = ''
  }
}

function getCourseBannerStyle(course) {
  return {
    backgroundColor: course.cover_color || 'var(--neutral-800)',
  }
}

async function resetFilters() {
  keyword.value = ''
  selectedCategory.value = ''
  featuredOnly.value = false
  await loadCoursesOnly(true)
}

onMounted(loadAll)
</script>

<template>
  <article class="doc-page">
    <header class="doc-header">
      <div class="section-header" style="margin-bottom: 0;">
        <div>
          <h1 class="doc-display">选课中心</h1>
          <p class="doc-subtitle" style="margin-top: 6px;">浏览全校已发布课程，按学科分类或关键词挑选课程并开始学习。</p>
        </div>
        <button type="button" class="btn btn-outline btn-sm" @click="router.push('/student')">
          ← 返回今日学习
        </button>
      </div>
    </header>

    <div v-if="errorMsg" class="callout callout-danger doc-section" role="alert">
      <span class="callout-icon" aria-hidden="true">!</span>
      <span>{{ errorMsg }}</span>
    </div>

    <div v-if="loading" class="course-card-grid doc-section">
      <div v-for="i in 3" :key="i" class="skeleton-box" style="height: 260px;"></div>
    </div>

    <section v-else class="doc-section">
      <div class="catalog-toolbar">
        <div class="search-box">
          <input
            v-model="keyword"
            class="input search-input"
            placeholder="搜索课程名称..."
            @keyup.enter="loadCoursesOnly(true)"
          />
          <button type="button" class="btn btn-outline btn-sm" @click="loadCoursesOnly(true)">搜索</button>
        </div>

        <label class="chk-featured">
          <input type="checkbox" v-model="featuredOnly" @change="loadCoursesOnly(true)" />
          <span>仅看精品推荐课</span>
        </label>
      </div>

      <div v-if="categoryOptions.length" class="tabs-bar category-tabs">
        <button
          type="button"
          class="tab-pill"
          :class="{ active: selectedCategory === '' }"
          @click="selectCategory('')"
        >
          全部分类
        </button>
        <button
          v-for="cat in categoryOptions"
          :key="cat"
          type="button"
          class="tab-pill"
          :class="{ active: selectedCategory === cat }"
          @click="selectCategory(cat)"
        >
          {{ cat }}
        </button>
      </div>

      <div class="course-card-grid" v-if="courses.length" :style="{ opacity: filtering ? 0.65 : 1 }">
        <article
          v-for="c in courses"
          :key="c.id"
          class="course-card"
          tabindex="0"
          @click="enrollAndOpen(c)"
          @keydown.enter="enrollAndOpen(c)"
        >
          <div class="course-banner" :style="!c.cover_url ? getCourseBannerStyle(c) : null">
            <img
              v-if="c.cover_url"
              :src="c.cover_url"
              :alt="c.title"
              class="course-banner-img"
            />
            <div v-else class="course-banner-pattern" aria-hidden="true">
              <span class="course-banner-mono">{{ (c.title || '课').slice(0, 1) }}</span>
            </div>
            <div class="course-banner-badges">
              <span class="banner-pill">{{ c.category }}</span>
              <span v-if="c.is_featured" class="banner-pill banner-pill-featured">精品推荐</span>
            </div>
          </div>

          <div class="course-card-body">
            <h2 class="course-card-title">{{ c.title }}</h2>
            <div v-if="c.subtitle" class="course-card-sub">{{ c.subtitle }}</div>
            <p v-if="c.description" class="course-card-desc">{{ c.description }}</p>

            <div class="course-card-footer">
              <span class="label-text">教师：{{ c.teacher_name }}</span>
              <span class="course-cta" :class="{ enrolled: c.is_enrolled }">
                {{ enteringCourseId === c.id ? '进入中...' : (c.is_enrolled ? '进入学习 →' : '选修并打开 →') }}
              </span>
            </div>
          </div>
        </article>
      </div>

      <div v-else class="empty-state">
        <div class="empty-state-icon" aria-hidden="true">
          <svg viewBox="0 0 24 24"><circle cx="11" cy="11" r="7"/><path d="m20 20-3.5-3.5" stroke-linecap="round"/></svg>
        </div>
        <div class="empty-state-title">未匹配到符合条件的课程</div>
        <p class="empty-state-desc">尝试更换搜索关键词、切换全部分类，或取消「仅看精品推荐课」筛选。</p>
        <div v-if="keyword || selectedCategory || featuredOnly" class="empty-state-actions">
          <button type="button" class="btn btn-outline" @click="resetFilters">清空筛选条件</button>
        </div>
      </div>

      <div v-if="totalPages > 1" class="catalog-pagination">
        <button type="button" class="btn btn-sm btn-outline" :disabled="page <= 1" @click="goPage(page - 1)">
          上一页
        </button>
        <span class="label-text">第 {{ page }} / {{ totalPages }} 页（共 {{ totalCourses }} 门）</span>
        <button type="button" class="btn btn-sm btn-outline" :disabled="page >= totalPages" @click="goPage(page + 1)">
          下一页
        </button>
      </div>
    </section>
  </article>
</template>

<style scoped>
.catalog-toolbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--spacing-12);
  flex-wrap: wrap;
  margin-bottom: var(--spacing-12);
}

.search-box {
  display: flex;
  align-items: center;
  gap: 8px;
}

.search-input {
  width: 240px;
}

.chk-featured {
  display: inline-flex;
  align-items: center;
  gap: var(--spacing-8);
  font-size: var(--text-sm);
  color: var(--color-ink-secondary);
  cursor: pointer;
}

.category-tabs {
  margin-bottom: var(--spacing-20);
}

.course-card-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(305px, 1fr));
  gap: var(--spacing-20);
}

.course-card {
  display: flex;
  flex-direction: column;
  background-color: var(--surface-white-page);
  border: 1px solid var(--color-hairline);
  border-radius: var(--radius-cards);
  overflow: hidden;
  box-shadow: var(--shadow-card);
  cursor: pointer;
  transition: transform 150ms ease, box-shadow 150ms ease, border-color 150ms ease;
}

.course-card:hover,
.course-card:focus-visible {
  transform: translateY(-2px);
  box-shadow: var(--shadow-card-hover);
  border-color: var(--color-border-strong);
}

.course-banner {
  position: relative;
  height: 124px;
  overflow: hidden;
  display: flex;
  align-items: flex-end;
  padding: var(--spacing-12) var(--spacing-16);
  box-shadow: inset 0 -1px 0 rgba(26, 24, 22, 0.08); /* Crisp edge for light uploaded covers (§7.4.2) */
}

.course-banner::after {
  content: '';
  position: absolute;
  inset: 0;
  background: linear-gradient(to top, rgba(26, 24, 22, 0.42) 0%, rgba(26, 24, 22, 0.06) 55%, transparent 100%);
  pointer-events: none;
}

.course-banner-img {
  position: absolute;
  inset: 0;
  width: 100%;
  height: 100%;
  object-fit: cover;
}

.course-banner-pattern {
  position: absolute;
  inset: 0;
  display: flex;
  align-items: center;
  justify-content: flex-end;
  padding-right: var(--spacing-20);
}

.course-banner-mono {
  font-size: 64px;
  font-weight: var(--font-weight-semibold);
  line-height: 1;
  color: rgba(255, 255, 255, 0.14);
  user-select: none;
}

.course-banner-badges {
  position: relative;
  z-index: 1;
  display: flex;
  gap: var(--spacing-8);
  flex-wrap: wrap;
}

.banner-pill {
  padding: 2px 8px;
  border-radius: var(--radius-sm);
  background: rgba(255, 255, 255, 0.94);
  color: var(--color-ink);
  font-size: var(--text-xs);
  font-weight: var(--font-weight-medium);
}

.banner-pill-featured {
  background: var(--warning-100);
  color: var(--warning-800);
  font-weight: var(--font-weight-semibold);
}

.course-card-body {
  flex: 1;
  display: flex;
  flex-direction: column;
  padding: var(--spacing-16) var(--spacing-20);
}

.course-card-title {
  font-size: var(--text-body-lg);
  font-weight: var(--font-weight-semibold);
  color: var(--color-ink);
  line-height: 1.38;
}

.course-card-sub {
  margin-top: var(--spacing-4);
  font-size: var(--text-label);
  color: var(--color-ink-muted);
}

.course-card-desc {
  margin: var(--spacing-8) 0 var(--spacing-16);
  font-size: var(--text-sm);
  color: var(--color-ink-secondary);
  line-height: 1.6;
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
  overflow: hidden;
}

.course-card-footer {
  margin-top: auto;
  padding-top: var(--spacing-12);
  border-top: 1px solid var(--color-hairline);
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: var(--spacing-8);
}

.course-cta {
  font-size: var(--text-label);
  font-weight: var(--font-weight-semibold);
  color: var(--color-brand);
}

.course-cta.enrolled {
  padding: 2px 8px;
  border-radius: var(--radius-sm);
  background-color: var(--brand-100);
  color: var(--brand-700);
}

.catalog-pagination {
  margin-top: var(--spacing-24);
  display: flex;
  justify-content: center;
  align-items: center;
  gap: var(--spacing-12);
}
</style>
