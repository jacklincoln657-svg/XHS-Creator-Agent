from fastapi import APIRouter, HTTPException

from app.models.schemas import (
    AgentRunRequest,
    AgentRunResponse,
    HumanFeedbackCreateRequest,
    HumanFeedbackCreateResponse,
    HumanFeedbackRecord,
)
from app.services.agent_service import run_agent_pipeline
from app.services.human_feedback_store import save_human_feedback

router = APIRouter(prefix="/agent", tags=["Agent"])


@router.post("/run", response_model=AgentRunResponse)
async def run_agent_endpoint(request: AgentRunRequest):
    try:
        return await run_agent_pipeline(request)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.post(
    "/human-feedback",
    response_model=HumanFeedbackCreateResponse,
    summary="保存人工反馈（选题选中/跳过/改向/改稿意见）；跨任务复用，非自进化",
)
async def create_human_feedback_endpoint(
    request: HumanFeedbackCreateRequest,
) -> HumanFeedbackCreateResponse:
    try:
        rec = save_human_feedback(request.model_dump())
        return HumanFeedbackCreateResponse(
            ok=True, record=HumanFeedbackRecord(**rec)
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
