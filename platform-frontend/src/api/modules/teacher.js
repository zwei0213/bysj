import { apiRequest, apiUploadWithProgress, apiPutChunkWithProgress } from '../client'

/**
 * 自适应文件字段名上传（兼容后端 File 参数命名为 file / cover_file / xlsx_file / chunk_file 等变体）。
 */
async function uploadMultipartWithFieldFallback(path, file, primaryField, extraFields = {}, onProgress = null, method = 'POST', options = {}) {
  const buildForm = (fieldName) => {
    const fd = new FormData()
    fd.append(fieldName, file, file.name || 'upload.bin')
    for (const [k, v] of Object.entries(extraFields)) {
      if (v !== undefined && v !== null && v !== '') {
        fd.append(k, String(v))
      }
    }
    return fd
  }

  try {
    return await apiUploadWithProgress(path, buildForm(primaryField), onProgress, { ...options, method })
  } catch (err) {
    if (err?.status === 422 && Array.isArray(err.details)) {
      const missingDetail = err.details.find((d) => String(d.field || '').startsWith('body.'))
      const expectedField = missingDetail ? String(missingDetail.field).replace(/^body\./, '') : ''
      if (expectedField && expectedField !== primaryField) {
        return apiUploadWithProgress(path, buildForm(expectedField), onProgress, { ...options, method })
      }
    }
    throw err
  }
}

export const teacherApi = {
  fetchCourses() {
    return apiRequest('/api/v1/teacher/courses')
  },
  fetchCourseDetail(courseId) {
    return apiRequest(`/api/v1/teacher/courses/${encodeURIComponent(courseId)}`)
  },
  createCourse(payload) {
    return apiRequest('/api/v1/teacher/courses', {
      method: 'POST',
      body: payload,
    })
  },
  updateCourse(courseId, payload) {
    return apiRequest(`/api/v1/teacher/courses/${encodeURIComponent(courseId)}`, {
      method: 'PATCH',
      body: payload,
    })
  },
  deleteCourse(courseId) {
    return apiRequest(`/api/v1/teacher/courses/${encodeURIComponent(courseId)}`, {
      method: 'DELETE',
    })
  },
  uploadCourseCover(courseId, file, onProgress) {
    return uploadMultipartWithFieldFallback(
      `/api/v1/teacher/courses/${encodeURIComponent(courseId)}/cover-uploads`,
      file,
      'cover_file',
      {},
      onProgress,
      'POST'
    )
  },
  createClassGroup(courseId, payload) {
    return apiRequest(`/api/v1/teacher/courses/${encodeURIComponent(courseId)}/classes`, {
      method: 'POST',
      body: payload,
    })
  },
  updateClassGroup(classId, payload) {
    return apiRequest(`/api/v1/teacher/classes/${encodeURIComponent(classId)}`, {
      method: 'PATCH',
      body: payload,
    })
  },
  deleteClassGroup(classId) {
    return apiRequest(`/api/v1/teacher/classes/${encodeURIComponent(classId)}`, {
      method: 'DELETE',
    })
  },
  fetchCourseStudents(courseId, classId = '') {
    const qs = classId ? `?class_id=${encodeURIComponent(classId)}` : ''
    return apiRequest(`/api/v1/teacher/courses/${encodeURIComponent(courseId)}/students${qs}`)
  },
  importCourseStudentsXlsx(courseId, file, extraFields = {}, onProgress = null) {
    return uploadMultipartWithFieldFallback(
      `/api/v1/teacher/courses/${encodeURIComponent(courseId)}/students/xlsx-import`,
      file,
      'file',
      extraFields,
      onProgress,
      'POST'
    )
  },
  async batchAddCourseStudents(courseId, payload) {
    return apiRequest(`/api/v1/teacher/courses/${encodeURIComponent(courseId)}/students/import`, {
      method: 'POST',
      body: {
        class_id: payload.class_id || null,
        group_name: payload.group_name || '',
        usernames_or_csv: payload.usernames_or_csv ?? payload.csv_text ?? payload.usernames ?? '',
      },
    })
  },
  updateEnrollment(enrollmentId, payload) {
    return apiRequest(`/api/v1/teacher/enrollments/${encodeURIComponent(enrollmentId)}`, {
      method: 'PATCH',
      body: payload,
    })
  },
  removeEnrollment(enrollmentId) {
    return apiRequest(`/api/v1/teacher/enrollments/${encodeURIComponent(enrollmentId)}`, {
      method: 'DELETE',
    })
  },
  uploadVideo(courseId, payload) {
    return apiRequest(`/api/v1/teacher/courses/${encodeURIComponent(courseId)}/videos`, {
      method: 'POST',
      body: payload,
    })
  },
  uploadVideoFile(courseId, formData, onProgress, options = {}) {
    return apiUploadWithProgress(`/api/v1/teacher/courses/${encodeURIComponent(courseId)}/video-uploads`, formData, onProgress, options)
  },
  initVideoChunkUpload(courseId, payload) {
    return apiRequest(`/api/v1/teacher/courses/${encodeURIComponent(courseId)}/video-uploads/init`, {
      method: 'POST',
      body: payload,
    })
  },
  async uploadVideoChunk(_courseId, uploadId, chunkIdx, chunkBlob, onProgress, options = {}) {
    const path = `/api/v1/teacher/video-uploads/${encodeURIComponent(uploadId)}/chunks/${chunkIdx}`
    try {
      return await apiPutChunkWithProgress(path, chunkBlob, onProgress, {}, options)
    } catch (err) {
      if (err?.aborted) throw err
      if (err?.status === 422 || err?.status === 400) {
        const chunkFile = new File([chunkBlob], `chunk_${chunkIdx}.part`, { type: 'application/octet-stream' })
        return uploadMultipartWithFieldFallback(path, chunkFile, 'chunk_file', { chunk_index: chunkIdx }, onProgress, 'PUT', options)
      }
      throw err
    }
  },
  completeVideoChunkUpload(_courseId, uploadId, payload = {}) {
    return apiRequest(`/api/v1/teacher/video-uploads/${encodeURIComponent(uploadId)}/complete`, {
      method: 'POST',
      body: payload,
    })
  },
  syncVideoJob(videoId) {
    return apiRequest(`/api/v1/teacher/videos/${encodeURIComponent(videoId)}/job-sync`, {
      method: 'POST',
    })
  },
  retryVideoJob(videoId) {
    return apiRequest(`/api/v1/teacher/videos/${encodeURIComponent(videoId)}/job-retries`, {
      method: 'POST',
    })
  },
  updateVideo(videoId, payload) {
    return apiRequest(`/api/v1/teacher/videos/${encodeURIComponent(videoId)}`, {
      method: 'PATCH',
      body: payload,
    })
  },
  deleteVideo(videoId) {
    return apiRequest(`/api/v1/teacher/videos/${encodeURIComponent(videoId)}`, {
      method: 'DELETE',
    })
  },
  uploadDocument(courseId, payload) {
    return apiRequest(`/api/v1/teacher/courses/${encodeURIComponent(courseId)}/documents`, {
      method: 'POST',
      body: payload,
    })
  },
  uploadDocumentFile(courseId, formData, onProgress) {
    return apiUploadWithProgress(`/api/v1/teacher/courses/${encodeURIComponent(courseId)}/document-uploads`, formData, onProgress, {
      timeoutMs: 300000,
    })
  },
  reindexDocument(docId) {
    return apiRequest(`/api/v1/teacher/documents/${encodeURIComponent(docId)}/reindexes`, {
      method: 'POST',
    })
  },
  deleteDocument(docId) {
    return apiRequest(`/api/v1/teacher/documents/${encodeURIComponent(docId)}`, {
      method: 'DELETE',
    })
  },
  fetchOutlineVersions(videoId) {
    return apiRequest(`/api/v1/teacher/videos/${encodeURIComponent(videoId)}/outline-versions`)
  },
  saveOutlineVersion(videoId, payload) {
    return apiRequest(`/api/v1/teacher/videos/${encodeURIComponent(videoId)}/outline-versions`, {
      method: 'POST',
      body: payload,
    })
  },
  publishOutlineVersion(videoId, versionId) {
    return apiRequest(
      `/api/v1/teacher/videos/${encodeURIComponent(videoId)}/outline-versions/${encodeURIComponent(versionId)}/publications`,
      { method: 'POST' }
    )
  },
  regenerateChapter(videoId, payload) {
    return apiRequest(`/api/v1/teacher/videos/${encodeURIComponent(videoId)}/chapter-regenerations`, {
      method: 'POST',
      body: payload,
    })
  },
  submitQualityFeedback(courseId, payload) {
    return apiRequest(`/api/v1/teacher/courses/${encodeURIComponent(courseId)}/quality-feedback`, {
      method: 'POST',
      body: payload,
    })
  },
  fetchQuestions(courseId, { videoId = '', reviewStatus = '', knowledgePoint = '' } = {}) {
    const params = new URLSearchParams()
    if (videoId) params.set('video_id', videoId)
    if (reviewStatus) params.set('review_status', reviewStatus)
    if (knowledgePoint.trim()) params.set('knowledge_point', knowledgePoint.trim())
    const qs = params.toString()
    return apiRequest(`/api/v1/teacher/courses/${encodeURIComponent(courseId)}/questions${qs ? `?${qs}` : ''}`)
  },
  createQuestion(courseId, payload) {
    return apiRequest(`/api/v1/teacher/courses/${encodeURIComponent(courseId)}/questions`, {
      method: 'POST',
      body: payload,
    })
  },
  generateQuestions(courseId, payload) {
    return apiRequest(`/api/v1/teacher/courses/${encodeURIComponent(courseId)}/question-generations`, {
      method: 'POST',
      body: payload,
    })
  },
  reviewQuestion(questionId, payload) {
    return apiRequest(`/api/v1/teacher/questions/${encodeURIComponent(questionId)}`, {
      method: 'PATCH',
      body: payload,
    })
  },
  deleteQuestion(questionId) {
    return apiRequest(`/api/v1/teacher/questions/${encodeURIComponent(questionId)}`, {
      method: 'DELETE',
    })
  },
  fetchCourseExams(courseId) {
    return apiRequest(`/api/v1/teacher/courses/${encodeURIComponent(courseId)}/exams`)
  },
  createCourseExam(courseId, payload) {
    return apiRequest(`/api/v1/teacher/courses/${encodeURIComponent(courseId)}/exams`, {
      method: 'POST',
      body: payload,
    })
  },
  updateCourseExam(examId, payload) {
    return apiRequest(`/api/v1/teacher/exams/${encodeURIComponent(examId)}`, {
      method: 'PATCH',
      body: payload,
    })
  },
  publishCourseExam(examId) {
    return apiRequest(`/api/v1/teacher/exams/${encodeURIComponent(examId)}/publications`, {
      method: 'POST',
    })
  },
  deleteCourseExam(examId) {
    return apiRequest(`/api/v1/teacher/exams/${encodeURIComponent(examId)}`, {
      method: 'DELETE',
    })
  },
  fetchUnansweredInbox(courseId) {
    return apiRequest(`/api/v1/teacher/courses/${encodeURIComponent(courseId)}/unanswered-questions`)
  },
  resolveInboxQuestion(itemId, payload) {
    return apiRequest(`/api/v1/teacher/unanswered-questions/${encodeURIComponent(itemId)}/resolutions`, {
      method: 'POST',
      body: payload,
    })
  },
  fetchTutorConfig(courseId) {
    return apiRequest(`/api/v1/teacher/courses/${encodeURIComponent(courseId)}/tutor-config`)
  },
  saveTutorConfig(courseId, payload) {
    return apiRequest(`/api/v1/teacher/courses/${encodeURIComponent(courseId)}/tutor-config`, {
      method: 'PUT',
      body: payload,
    })
  },
  fetchFaqs(courseId) {
    return apiRequest(`/api/v1/teacher/courses/${encodeURIComponent(courseId)}/faqs`)
  },
  createFaq(courseId, payload) {
    return apiRequest(`/api/v1/teacher/courses/${encodeURIComponent(courseId)}/faqs`, {
      method: 'POST',
      body: payload,
    })
  },
  updateFaq(faqId, payload) {
    return apiRequest(`/api/v1/teacher/faqs/${encodeURIComponent(faqId)}`, {
      method: 'PATCH',
      body: payload,
    })
  },
  deleteFaq(faqId) {
    return apiRequest(`/api/v1/teacher/faqs/${encodeURIComponent(faqId)}`, {
      method: 'DELETE',
    })
  },
  fetchAnalytics(courseId) {
    return apiRequest(`/api/v1/teacher/courses/${encodeURIComponent(courseId)}/analytics`)
  },
}
