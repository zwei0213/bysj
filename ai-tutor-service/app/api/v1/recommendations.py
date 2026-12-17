from fastapi import APIRouter, Request
from app.core.schemas import ok_response
from app.schemas.business import RecommendationDTO
from app.services.telemetry_store import telemetry_store
from app.strategies.registry import strategy_registry

router = APIRouter(tags=["Recommendations"])


@router.post("/recommendations/generations")
async def generate_recommendations(body: RecommendationDTO, request: Request):
    caller_role = request.headers.get("X-Caller-Role") or body.caller_role or "student"
    caller_id = request.headers.get("X-Caller-ID") or body.caller_id or ""
    telemetry_store.check_rate_limit(caller_role, caller_id)

    recommender = strategy_registry.get_recommender()
    result = await recommender.recommend(body.model_dump())
    return ok_response(result, request)
