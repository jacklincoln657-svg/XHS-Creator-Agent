from fastapi import APIRouter, HTTPException

from app.models.schemas import (
    CompletenessReport,
    ContentGenerateRequest,
    ContentGenerateResponse,
    CriticIssueItem,
    CriticReport,
    CriticReviseMeta,
    CriticReviseRequest,
    CriticReviseResponse,
    CriticDraftVersion,
    ReviewContract,
)
from app.services.content_service import generate_contents
from app.services.critic_service import critic_and_revise

router = APIRouter(prefix="/content", tags=["Content"])


@router.post("/generate", response_model=ContentGenerateResponse)
def generate_content_endpoint(request: ContentGenerateRequest):
    try:
        return generate_contents(request)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/critic-revise", response_model=CriticReviseResponse)
def critic_revise_endpoint(request: CriticReviseRequest):
    """
    Critic（审视）→ 可选 Revise（最少改）。
    返回 draft_a / draft_b；是否用 B 替换 A 由前端用户确认。
    """
    title = (request.draft_title or "").strip()
    body = (request.draft_body or "").strip()
    if not title and not body:
        raise HTTPException(status_code=400, detail="draft_title / draft_body 不能都为空")
    try:
        raw = critic_and_revise(
            draft_title=title,
            draft_body=body,
            topic=request.topic,
            reason=request.reason,
            audience=request.audience,
            tone=request.tone,
            task_context=request.task_context,
            audience_insights=request.audience_insights,
            account_id=request.account_id,
            research_subject=request.research_subject,
            task_goal=request.task_goal,
            content_angle=request.content_angle,
            writing_constraints=request.writing_constraints,
            aligned_intent_context=request.aligned_intent_context,
            review_contract=(
                request.review_contract.model_dump() if request.review_contract else None
            ),
            # ⚠️ **策略感知（2026-12-01）**：不传 ⇒ `use_strategy=False`
            #    ⇒ 走旧版单段审稿 Prompt ⇒ 判据变弱 ⇒ 修订不发生（显示「无变化」）。
            strategy_reference=request.strategy_reference,
            strategy_present=request.strategy_present,
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

    issues = []
    for it in raw["critic"].get("issues") or []:
        if not isinstance(it, dict):
            continue
        issues.append(
            CriticIssueItem(
                quote=str(it.get("quote") or ""),
                issue_type=str(it.get("issue_type") or ""),
                severity=str(it.get("severity") or ""),
                reason=str(it.get("reason") or ""),
                material_support=str(it.get("material_support") or ""),
                suggested_fix=str(it.get("suggested_fix") or ""),
            )
        )

    return CriticReviseResponse(
        draft_a=CriticDraftVersion(**raw["draft_a"]),
        draft_b=CriticDraftVersion(**raw["draft_b"]),
        critic=CriticReport(
            overall=str(raw["critic"].get("overall") or "pass"),
            summary=str(raw["critic"].get("summary") or ""),
            issues=issues,
            elapsed_ms=raw["critic"].get("elapsed_ms"),
            parse_error=raw["critic"].get("parse_error"),
        ),
        revise=CriticReviseMeta(
            change_summary=str(raw["revise"].get("change_summary") or ""),
            accepted_issue_quotes=list(raw["revise"].get("accepted_issue_quotes") or []),
            rejected_issue_quotes=list(raw["revise"].get("rejected_issue_quotes") or []),
            elapsed_ms=raw["revise"].get("elapsed_ms"),
            skipped=bool(raw["revise"].get("skipped")),
            parse_error=raw["revise"].get("parse_error"),
        ),
        revised=bool(raw.get("revised")),
        changed=bool(raw.get("changed")),
        adopted_ready=bool(raw.get("adopted_ready")),
        review_status=str(raw.get("review_status") or "PASS"),
        review_contract=(
            ReviewContract(**raw["review_contract"])
            if isinstance(raw.get("review_contract"), dict)
            else None
        ),
        completeness=(
            CompletenessReport(**raw["completeness"])
            if isinstance(raw.get("completeness"), dict)
            else None
        ),
    )
