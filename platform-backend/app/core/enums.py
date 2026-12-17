"""工程端业务领域状态与角色枚举常量（继承 StrEnum，与数据库及 JSON 字符串完全兼容）。"""
from enum import StrEnum


class UserRole(StrEnum):
    STUDENT = "student"
    TEACHER = "teacher"
    ADMIN = "admin"


class TeacherApprovalStatus(StrEnum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"


class CourseStatus(StrEnum):
    DRAFT = "draft"
    PENDING_REVIEW = "pending_review"
    REJECTED = "rejected"
    PUBLISHED = "published"
    CLOSED = "closed"
    ARCHIVED = "archived"
    TAKEDOWN = "takedown"


class OutlineStatus(StrEnum):
    PROCESSING = "processing"
    DRAFT_REVIEW = "draft_review"
    PUBLISHED = "published"
    FAILED = "failed"


class DocumentIndexStatus(StrEnum):
    INDEXING = "indexing"
    READY = "ready"
    STALE = "stale"
    REMOVED = "removed"


class QuestionReviewStatus(StrEnum):
    PENDING_REVIEW = "pending_review"
    APPROVED = "approved"
    REJECTED = "rejected"


class ExamPaperStatus(StrEnum):
    DRAFT = "draft"
    PUBLISHED = "published"
    CLOSED = "closed"


class QuizSessionType(StrEnum):
    CHAPTER_PRACTICE = "chapter_practice"
    PERSONALIZED = "personalized"
    WRONG_RETRY = "wrong_retry"
    TEACHER_EXAM = "teacher_exam"


class QuizSessionStatus(StrEnum):
    IN_PROGRESS = "in_progress"
    SUBMITTED = "submitted"


class InboxStatus(StrEnum):
    PENDING = "pending"
    RESOLVED = "resolved"


class TicketStatus(StrEnum):
    OPEN = "open"
    IN_PROGRESS = "in_progress"
    RESOLVED = "resolved"


COURSE_STATUS_LABELS: dict[str, str] = {
    "draft": "草稿",
    "pending_review": "待审核",
    "rejected": "已驳回",
    "published": "已发布上架",
    "closed": "已结课",
    "archived": "已归档",
    "takedown": "已下架",
}

TICKET_STATUS_LABELS: dict[str, str] = {
    "open": "待处理",
    "in_progress": "处理中",
    "resolved": "已解决",
}

USER_ROLE_LABELS: dict[str, str] = {
    "student": "学生",
    "teacher": "教师",
    "admin": "管理员",
}

TEACHER_APPROVAL_LABELS: dict[str, str] = {
    "pending": "待审核",
    "approved": "已通过",
    "rejected": "已驳回",
}


AUDIT_STATUS_LABELS: dict[str, str] = {
    **COURSE_STATUS_LABELS,
    **TICKET_STATUS_LABELS,
    "approved": "已采纳通过",
    "pending": "待处理",
    "draft_review": "待教师校准",
    "processing": "正在处理",
    "corrected": "已修正生效",
    "blocked": "已合规屏蔽",
    "synced_eval": "已修正生效",
    "queued_for_harness_eval": "已纳入纠偏池",
    "queued": "排队等待中",
    "running": "正在执行",
    "succeeded": "执行成功",
    "failed": "执行失败",
    "cancelled": "已取消",
    "dead_letter": "死信告警",
}


def zh_course_status(status: str | None) -> str:
    val = str(status or "").strip()
    return COURSE_STATUS_LABELS.get(val, val)


def zh_ticket_status(status: str | None) -> str:
    val = str(status or "").strip()
    return TICKET_STATUS_LABELS.get(val, val)


def zh_audit_status(status: str | None) -> str:
    val = str(status or "").strip()
    return AUDIT_STATUS_LABELS.get(val, val)
