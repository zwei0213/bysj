from fastapi import APIRouter, Request
from app.core.schemas import ok_response
from app.schemas.business import QuestionClusterDTO
from app.services.telemetry_store import telemetry_store
from app.strategies.registry import strategy_registry

router = APIRouter(tags=["Analytics"])


@router.post("/analytics/question-clusters")
async def cluster_student_questions(body: QuestionClusterDTO, request: Request):
    caller_role = request.headers.get("X-Caller-Role") or body.caller_role or "teacher"
    caller_id = request.headers.get("X-Caller-ID") or body.caller_id or ""
    telemetry_store.check_rate_limit(caller_role, caller_id)

    clusterer = strategy_registry.get_question_clusterer()
    result = await clusterer.cluster_questions(body.model_dump())
    return ok_response(result, request)
