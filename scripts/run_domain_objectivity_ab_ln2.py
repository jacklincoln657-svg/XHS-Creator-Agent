# -*- coding: utf-8 -*-
"""
领域客观性最小对照（LN2）：C = 冻结策略；D = 同策略 + 实验客观性注入块。

严格控变量：同一 ExpressionStrategy JSON、选题、insights、base task_context、
真实性约束、Direct exp Prompt、模型配置。唯一差异：D 多一段已冻结约束。
不改生产策略模型 / Writer Prompt / 模块二。不跑 Critic。
"""

from __future__ import annotations

import hashlib
import json
import sys
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from langchain_core.output_parsers import PydanticOutputParser
from langchain_core.prompts import ChatPromptTemplate

from app.core.config import settings
from app.models.expression_strategy import ExpressionStrategy
from app.models.schemas import ContentGenerateRequest, ContentGenerateResponse
from app.services.content_opportunity import format_selected_opportunity_block
from app.services.content_service import (
    generate_contents,
    load_prompt_template,
)
from app.services.direct_expression_strategy import format_strategy_constraint_block
from app.services.experience_confirmation import DIRECT_AUTHENTICITY_BLOCK
from app.services.writing_intent import format_task_context, merge_writing_context_blocks

# 阶段四后历史实验 Prompt 已从 app/prompts/ 删除；按需从冻结副本还原以保证本脚本可复现。
from archived_exp_prompt import ensure_exp_prompt

DIRECT_CONTENT_PROMPT_EXPERIMENT_PATH = ensure_exp_prompt()

S3 = ROOT / "data" / "debug" / "direct_expression_strategy_ab_s3"
OUT = ROOT / "data" / "debug" / "domain_objectivity_ab_ln2"
CASE_ID = "neutral_ln2_design"


def _utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def _sha_text(t: str) -> str:
    return hashlib.sha256((t or "").encode("utf-8")).hexdigest()


def _sha_file(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def _load(p: Path) -> Any:
    return json.loads(p.read_text(encoding="utf-8"))


def _dump(p: Path, obj: Any) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")


def _render_prompt(req: ContentGenerateRequest) -> str:
    template = load_prompt_template(getattr(req, "prompt_template_path", None))
    parser = PydanticOutputParser(pydantic_object=ContentGenerateResponse)
    prompt = ChatPromptTemplate.from_template(template)
    msgs = prompt.format_messages(
        count=req.count,
        topic=req.topic,
        reason=req.reason,
        audience=req.audience,
        tone=req.tone,
        audience_insights=(req.audience_insights or "").strip() or "（无写作素材包）",
        task_context=(req.task_context or "").strip() or "（无任务上下文）",
        format_instructions=parser.get_format_instructions(),
    )
    return "\n\n".join(getattr(m, "content", str(m)) for m in msgs)


def _build_base_context(frozen: Dict[str, Any]) -> str:
    intent = format_task_context(
        research_subject=frozen.get("subject") or "",
        task_goal=frozen.get("task_goal") or "",
        content_angle=frozen.get("content_angle") or "",
    )
    aligned = merge_writing_context_blocks(
        frozen.get("aligned_base") or "",
        DIRECT_AUTHENTICITY_BLOCK,
    )
    opp_block = ""
    snap = frozen.get("opportunity_snapshot")
    if isinstance(snap, dict) and str(snap.get("title") or "").strip():
        try:
            opp_block = format_selected_opportunity_block(snap) or ""
        except Exception:
            opp_block = ""
    return merge_writing_context_blocks(aligned, intent, opp_block)


def run_variant(
    *,
    label: str,
    frozen: Dict[str, Any],
    insights: str,
    base_ctx: str,
    strategy_block: str,
    extra_block: Optional[str],
) -> Dict[str, Any]:
    parts = [base_ctx, strategy_block]
    if extra_block:
        parts.append(extra_block)
    task_context = merge_writing_context_blocks(*parts)
    tone = (frozen.get("tone") or "").strip() or "由表达策略与任务决定"
    req = ContentGenerateRequest(
        topic=frozen["confirmed_topic"],
        reason=frozen["confirmed_reason"],
        audience=frozen["audience"],
        tone=tone,
        count=1,
        audience_insights=insights,
        task_context=task_context,
        prompt_template_path=DIRECT_CONTENT_PROMPT_EXPERIMENT_PATH,
    )
    actual_prompt = _render_prompt(req)
    started = time.perf_counter()
    status, err, out, raw = "ok", None, {}, {}
    try:
        resp = generate_contents(req)
        raw = resp.model_dump(mode="json")
        out = (raw.get("contents") or [{}])[0]
    except Exception as e:
        status, err = "error", f"{type(e).__name__}: {e}\n{traceback.format_exc()}"
    return {
        "variant": label,
        "marks": ["REAL_CRAWL_REUSED", "LIVE_LLM_ON_WRITER"]
        + (["EXPERIMENT_OBJECTIVITY_BLOCK"] if extra_block else []),
        "status": status,
        "error": err,
        "elapsed_ms": int((time.perf_counter() - started) * 1000),
        "template_path": DIRECT_CONTENT_PROMPT_EXPERIMENT_PATH,
        "has_strategy": True,
        "has_objectivity_block": bool(extra_block),
        "tone": tone,
        "actual_prompt_sha256": _sha_text(actual_prompt),
        "actual_prompt": actual_prompt,
        "task_context_sha256": _sha_text(task_context),
        "output": out,
        "raw_response": raw,
        "request": req.model_dump(mode="json"),
    }


def main() -> None:
    for sub in ["frozen", "raw_outputs", "blind_review", "execution_logs"]:
        (OUT / sub).mkdir(parents=True, exist_ok=True)

    frozen = _load(S3 / "frozen_inputs" / f"{CASE_ID}.json")
    topics = _load(S3 / "topic_generation" / f"{CASE_ID}.json")
    strat_trace = _load(S3 / "strategy_outputs" / f"{CASE_ID}.json")
    strategy = ExpressionStrategy.model_validate(strat_trace["strategy"])
    strategy_block = format_strategy_constraint_block(strategy)

    # Prefer frozen constraint file (must exist before generation)
    d_path = OUT / "d_constraint_block.txt"
    if not d_path.is_file():
        raise SystemExit(f"missing frozen D block: {d_path}")
    d_block = d_path.read_text(encoding="utf-8").strip()
    d_sha = _sha_text(d_block)

    insights = topics.get("audience_insights") or ""
    # Prefer S3 shared base if present for exact match; else rebuild
    base_ctx = topics.get("base_task_context") or _build_base_context(frozen)

    # Freeze shared artifacts before LIVE
    _dump(OUT / "frozen" / "frozen_input.json", frozen)
    _dump(
        OUT / "frozen" / "strategy.json",
        {
            "source": "s3/strategy_outputs/neutral_ln2_design.json",
            "strategy": strategy.model_dump(mode="json"),
            "strategy_block": strategy_block,
            "strategy_block_sha256": _sha_text(strategy_block),
        },
    )
    (OUT / "frozen" / "strategy_constraint_block.txt").write_text(
        strategy_block, encoding="utf-8"
    )
    (OUT / "frozen" / "audience_insights.txt").write_text(insights, encoding="utf-8")
    (OUT / "frozen" / "base_task_context.txt").write_text(base_ctx, encoding="utf-8")
    _dump(
        OUT / "frozen" / "sha256.json",
        {
            "d_constraint_block": d_sha,
            "strategy_block": _sha_text(strategy_block),
            "audience_insights": _sha_text(insights),
            "base_task_context": _sha_text(base_ctx),
            "direct_exp_prompt": _sha_file(ROOT / DIRECT_CONTENT_PROMPT_EXPERIMENT_PATH),
            "authenticity": _sha_text(DIRECT_AUTHENTICITY_BLOCK),
            "confirmed_topic": frozen.get("confirmed_topic"),
            "model": {
                "openai_model": settings.openai_model,
                "openai_temperature": settings.openai_temperature,
                "openai_base_url": settings.openai_base_url,
            },
            "frozen_at": _utc(),
            "control": "C_and_D_share_all_except_d_constraint_block",
        },
    )

    log_path = OUT / "execution_logs" / "execution_log.jsonl"
    order = ["C", "D"]  # C baseline then D
    pair: Dict[str, Any] = {
        "case_id": CASE_ID,
        "order": order,
        "confirmed_topic": frozen["confirmed_topic"],
        "d_constraint_sha256": d_sha,
    }

    with log_path.open("w", encoding="utf-8") as log_fh:
        for label in order:
            print(f"==> {label} LIVE…", flush=True)
            extra = d_block if label == "D" else None
            out = run_variant(
                label=label,
                frozen=frozen,
                insights=insights,
                base_ctx=base_ctx,
                strategy_block=strategy_block,
                extra_block=extra,
            )
            prompt = out.pop("actual_prompt", "")
            case_dir = OUT / "raw_outputs"
            if prompt:
                (case_dir / f"{label}_actual_prompt.txt").write_text(
                    prompt, encoding="utf-8"
                )
            _dump(case_dir / f"{label}_response.json", out)
            pair[label] = {
                "status": out.get("status"),
                "error": out.get("error"),
                "elapsed_ms": out.get("elapsed_ms"),
                "output": out.get("output"),
                "prompt_sha256": out.get("actual_prompt_sha256"),
                "task_context_sha256": out.get("task_context_sha256"),
                "has_objectivity_block": out.get("has_objectivity_block"),
            }
            log_fh.write(
                json.dumps(
                    {
                        "ts": _utc(),
                        "variant": label,
                        "status": out.get("status"),
                        "elapsed_ms": out.get("elapsed_ms"),
                        "prompt_sha256": out.get("actual_prompt_sha256"),
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )
            print(
                f"  {label} status={out.get('status')} ms={out.get('elapsed_ms')}",
                flush=True,
            )

    _dump(OUT / "raw_outputs" / "pair_summary.json", pair)
    _dump(
        OUT / "execution_logs" / "run_manifest.json",
        {
            "finished_at": _utc(),
            "case_id": CASE_ID,
            "order": order,
            "d_constraint_sha256": d_sha,
            "C": pair["C"]["status"],
            "D": pair["D"]["status"],
            "marks": [
                "REAL_CRAWL_REUSED",
                "LIVE_LLM_ON_WRITER",
                "STRATEGY_JSON_FROZEN_FROM_S3",
                "NO_REDECIDE_STRATEGY",
            ],
        },
    )
    print("DONE", pair["C"]["status"], pair["D"]["status"], flush=True)


if __name__ == "__main__":
    main()
