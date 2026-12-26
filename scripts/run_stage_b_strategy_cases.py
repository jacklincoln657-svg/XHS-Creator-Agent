# -*- coding: utf-8 -*-
"""
阶段 B（B7）：Critic 策略感知三态实跑验证。

S1 Strategy Error     ：受控构造策略快照（要求亲历 + 创作者无经历），不修改源 Task
S2 Execution Deviation：真实 Writer 生成（不含策略块）+ 独立注入 A1 测评策略作为评审参照
S3 Expression Quality ：真实材料 + 真实 Writer 输出，先确认是否存在表达质量问题

标记：LIVE_LLM_ON_CRITIC / LIVE_LLM_ON_WRITER / REAL_CRAWL_REUSED
预算：≤ 9 次 LLM 调用（1 次正文 + ≤ 8 次 Critic×2）。不为得到预期结果反复生成。
"""

from __future__ import annotations

import copy
import json
import os
import sys
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.models.schemas import ContentGenerateRequest
from app.services.content_service import (
    DEFAULT_CONTENT_PROMPT_PATH,
    generate_contents,
    load_prompt_template,
)
from app.services.critic_service import critic_and_revise
from app.services.direct.critic_service import (
    build_direct_critic_materials,
    build_direct_task_context,
    extract_primary_draft,
)
from app.services.direct_strategy_context import (
    derive_tone_from_strategy,
    format_strategy_reference,
)
from app.services.direct.task_store import load_task
from app.services.research.run_store import load_result

OUT = ROOT / "data" / "debug" / "creation_core_merge_stage4" / "stage_b_chain_regression"

# 默认仍指向阶段 A1 原始验收 Task；阶段四回归可用环境变量 STAGE_B_A1_TASK_ID 覆盖。
A1_TASK_ID = os.environ.get("STAGE_B_A1_TASK_ID", "dt_e3fb24dceb1f4319b2b3c164")


def _utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def _dump(p: Path, obj: Any) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")


def _sha(t: str) -> str:
    import hashlib

    return hashlib.sha256((t or "").encode("utf-8")).hexdigest()


# ------------------------------------------------------------------
# 输入
# ------------------------------------------------------------------


def load_a1() -> Dict[str, Any]:
    rec = load_task(A1_TASK_ID)
    if not rec:
        raise RuntimeError(f"找不到 A1 Task：{A1_TASK_ID}")
    es = ((rec.get("writer_input_trace") or {}).get("expression_strategy") or {})
    strategy = es.get("strategy") or {}
    if not strategy.get("genre"):
        raise RuntimeError("A1 Task 缺少策略快照")
    wr = rec.get("writer_result") or {}
    results = wr.get("results") or []
    if not results:
        raise RuntimeError("A1 Task 缺少 writer_result")
    topic = results[0].get("topic") or {}
    contents = results[0].get("contents") or []
    draft = contents[0] if contents else {}
    return {
        "task_id": A1_TASK_ID,
        "rec": rec,
        "run_id": str(rec.get("run_id") or ""),
        "strategy": strategy,
        "input_snapshot": es.get("input_snapshot") or {},
        "has_creator_experience": bool((es.get("input_snapshot") or {}).get("has_creator_experience")),
        "audience_insights": wr.get("audience_insights") or "",
        "topic_title": topic.get("title") or "",
        "topic_reason": topic.get("reason") or "",
        "draft_title": draft.get("title") or "",
        "draft_body": draft.get("body") or "",
        "subject": rec.get("subject") or "",
        "user_goal": rec.get("user_goal") or "",
        "content_angle": rec.get("content_angle") or "",
        "writer_constraints": rec.get("writing_constraints") or "",
    }


# ------------------------------------------------------------------
# S1：Strategy Error（受控构造策略快照）
# ------------------------------------------------------------------


def make_conflicting_strategy(a1: Dict[str, Any]) -> Dict[str, Any]:
    """构造与真实经历冲突的策略：要求亲历通关体验，但创作者无真实经历。"""
    s = copy.deepcopy(a1["strategy"])
    s["genre"] = "游玩体验"
    s["stance"] = "亲历者"
    s["first_person_policy"] = "required"
    s["structure"] = (
        "以第一人称讲述自己从开场到通关的真实经历与每场追逐战的心跳感受"
        "→逐个描述实玩过的关卡细节与操作手感"
        "→给出「我」的通关感受与推荐"
    )
    s["reasoning"] = dict(s.get("reasoning") or {})
    s["reasoning"]["task_goal"] = "以创作者本人亲历通关体验的真实感受，讲述小小梦魇2 好不好玩"
    s["reasoning"]["audience_need"] = "想看真实玩家亲身体验的读者，想要「我玩过」的感受"
    s["uncertainties"] = [
        "创作者无真实游玩经历，无法提供任何亲历细节",
        "材料中他人游玩经历不得转写为创作者本人经历",
    ]
    return s


def run_s1(a1: Dict[str, Any]) -> Dict[str, Any]:
    conflicting = make_conflicting_strategy(a1)
    override = {
        "strategy": conflicting,
        "input_snapshot": {
            **a1["input_snapshot"],
            "has_creator_experience": False,
        },
        "has_creator_experience": False,
        "status": "controlled_override",
        "source": "controlled_construction",
    }
    ref = format_strategy_reference(
        {"strategy": conflicting, "input_snapshot": override["input_snapshot"],
         "has_creator_experience": False}
    )
    rec = a1["rec"]
    materials = build_direct_critic_materials(rec, writer_result=rec.get("writer_result"))
    started = time.perf_counter()
    out = critic_and_revise(
        draft_title=a1["draft_title"],
        draft_body=a1["draft_body"],
        topic=a1["topic_title"],
        reason=a1["topic_reason"],
        audience="大学生女性",
        tone=derive_tone_from_strategy({"strategy": conflicting}) or "真实分享",
        task_context=build_direct_task_context(rec),
        audience_insights=materials["audience_insights"],
        account_id=rec.get("account_id"),
        research_subject=a1["subject"],
        task_goal=a1["user_goal"],
        content_angle=a1["content_angle"],
        writing_constraints=a1["writer_constraints"],
        aligned_intent_context=str((rec.get("angle_snapshot") or {}).get("writer_opportunity_block") or "")[:2000],
        strategy_reference=ref,
        strategy_present=True,
    )
    elapsed = int((time.perf_counter() - started) * 1000)
    issues = (out.get("critic") or {}).get("issues") or []
    return {
        "sample": "S1_strategy_error",
        "mark": "LIVE_LLM_ON_CRITIC",
        "construction": "controlled_strategy_override",
        "source_task_id": a1["task_id"],
        "source_task_modified": False,
        "strategy_override": override,
        "strategy_reference": ref,
        "draft_a": out.get("draft_a"),
        "draft_b": out.get("draft_b"),
        "critic": out.get("critic"),
        "revise": out.get("revise"),
        "revised": out.get("revised"),
        "changed": out.get("changed"),
        "adopted_ready": out.get("adopted_ready"),
        "review_status": out.get("review_status"),
        "elapsed_ms": elapsed,
        "assertions": {
            "has_strategy_error": any(
                (i.get("issue_type") or "") == "strategy_error" for i in issues if isinstance(i, dict)
            ),
            "review_status_is_needs_strategy_review": out.get("review_status")
            == "NEEDS_STRATEGY_REVIEW",
            "revised_false": out.get("revised") is False,
            "draft_b_equals_draft_a": out.get("draft_b") == out.get("draft_a"),
            "adopted_ready_false": out.get("adopted_ready") is False,
            "revise_skipped": bool((out.get("revise") or {}).get("skipped")),
        },
    }


# ------------------------------------------------------------------
# S2：Execution Deviation（真实 Writer 生成 + 独立注入策略）
# ------------------------------------------------------------------


def run_s2(a1: Dict[str, Any]) -> Dict[str, Any]:
    payload = load_result(a1["run_id"]) or {}
    items = payload.get("items") or []
    if not items:
        return {
            "sample": "S2_execution_deviation",
            "status": "NOT_AVAILABLE",
            "reason": "research_run 无 items",
        }
    insights = a1["audience_insights"]
    if not insights:
        return {
            "sample": "S2_execution_deviation",
            "status": "NOT_AVAILABLE",
            "reason": "A1 无 audience_insights",
        }
    # 不含策略块：task_context 只有 A1 原本的上下文（无 Direct 表达策略块）
    from app.services.experience_confirmation import DIRECT_AUTHENTICITY_BLOCK
    from app.services.writing_intent import (
        format_task_context,
        merge_writing_context_blocks,
    )

    intent = format_task_context(
        research_subject=a1["subject"],
        task_goal=a1["user_goal"],
        content_angle=a1["content_angle"],
    )
    ctx = merge_writing_context_blocks(DIRECT_AUTHENTICITY_BLOCK, intent)

    req = ContentGenerateRequest(
        topic=a1["topic_title"],
        reason=a1["topic_reason"],
        audience="大学生女性",
        tone="真实分享",
        count=1,
        audience_insights=insights,
        task_context=ctx,
        prompt_template_path=None,
    )
    started = time.perf_counter()
    status, err, draft = "ok", None, {}
    try:
        resp = generate_contents(req)
        raw = resp.model_dump(mode="json")
        draft = (raw.get("contents") or [{}])[0]
    except Exception as e:
        status, err = "error", f"{type(e).__name__}: {e}"
        traceback.print_exc()
    writer_elapsed = int((time.perf_counter() - started) * 1000)
    if status != "ok":
        return {
            "sample": "S2_execution_deviation",
            "status": status,
            "error": err,
            "elapsed_ms": writer_elapsed,
        }

    # 独立注入 A1 的测评策略作为评审参照（不从本次 writer_run 读取 —— 本次 writer 无策略）
    ref = format_strategy_reference(
        {
            "strategy": a1["strategy"],
            "input_snapshot": a1["input_snapshot"],
            "has_creator_experience": a1["has_creator_experience"],
        }
    )
    rec = a1["rec"]
    materials = build_direct_critic_materials(rec, writer_result=rec.get("writer_result"))
    started = time.perf_counter()
    out = critic_and_revise(
        draft_title=draft.get("title") or "",
        draft_body=draft.get("body") or "",
        topic=a1["topic_title"],
        reason=a1["topic_reason"],
        audience="大学生女性",
        tone=derive_tone_from_strategy({"strategy": a1["strategy"]}) or "真实分享",
        task_context=build_direct_task_context(rec),
        audience_insights=materials["audience_insights"],
        account_id=rec.get("account_id"),
        research_subject=a1["subject"],
        task_goal=a1["user_goal"],
        content_angle=a1["content_angle"],
        writing_constraints=a1["writer_constraints"],
        aligned_intent_context=str((rec.get("angle_snapshot") or {}).get("writer_opportunity_block") or "")[:2000],
        strategy_reference=ref,
        strategy_present=True,
    )
    elapsed = int((time.perf_counter() - started) * 1000)
    issues = (out.get("critic") or {}).get("issues") or []
    return {
        "sample": "S2_execution_deviation",
        "mark": "LIVE_LLM_ON_WRITER+LIVE_LLM_ON_CRITIC",
        "status": "ok",
        "writer": {
            "has_strategy_block": False,
            "template_path": DEFAULT_CONTENT_PROMPT_PATH,
            "prompt_sha256": _sha(ctx),
            "draft": draft,
            "elapsed_ms": writer_elapsed,
            "draft_sha256": _sha((draft.get("title") or "") + "\n" + (draft.get("body") or "")),
        },
        "strategy_injected": {
            "mode": "independent_override",
            "source": "A1 writer_run strategy snapshot (NOT the S2 writer_run)",
            "strategy": a1["strategy"],
            "strategy_reference": ref,
            "has_creator_experience": a1["has_creator_experience"],
        },
        "critic_input": {
            "strategy_present": True,
            "strategy_reference_nonempty": bool(ref),
            "strategy_reference_contains_genre": "文体 genre：测评" in ref,
            "draft_a_sha256": _sha((out.get("draft_a") or {}).get("body") or ""),
        },
        "draft_a": out.get("draft_a"),
        "draft_b": out.get("draft_b"),
        "critic": out.get("critic"),
        "revise": out.get("revise"),
        "revised": out.get("revised"),
        "changed": out.get("changed"),
        "adopted_ready": out.get("adopted_ready"),
        "review_status": out.get("review_status"),
        "elapsed_ms": elapsed,
        "assertions": {
            "writer_had_no_strategy": True,
            "critic_got_strategy": bool(ref) and "文体 genre：测评" in ref,
            "has_execution_deviation": any(
                (i.get("issue_type") or "") == "execution_deviation" for i in issues if isinstance(i, dict)
            ),
            "has_strategy_error": any(
                (i.get("issue_type") or "") == "strategy_error" for i in issues if isinstance(i, dict)
            ),
            "revised_true": out.get("revised") is True,
            "review_status_is_revised": out.get("review_status") == "REVISED",
        },
    }


# ------------------------------------------------------------------
# S3：Expression Quality（真实材料 + 真实 Writer 输出）
# ------------------------------------------------------------------


def run_s3(a1: Dict[str, Any]) -> Dict[str, Any]:
    """用 A1 的真实策略稿跑 Critic，观察是否落在第三段（表达质量）。

    若真实输出不存在明显表达质量问题，如实记录为「样本不满足条件」，不构成失败。
    """
    rec = a1["rec"]
    ref = format_strategy_reference(
        {
            "strategy": a1["strategy"],
            "input_snapshot": a1["input_snapshot"],
            "has_creator_experience": a1["has_creator_experience"],
        }
    )
    materials = build_direct_critic_materials(rec, writer_result=rec.get("writer_result"))
    started = time.perf_counter()
    out = critic_and_revise(
        draft_title=a1["draft_title"],
        draft_body=a1["draft_body"],
        topic=a1["topic_title"],
        reason=a1["topic_reason"],
        audience="大学生女性",
        tone=derive_tone_from_strategy({"strategy": a1["strategy"]}) or "真实分享",
        task_context=build_direct_task_context(rec),
        audience_insights=materials["audience_insights"],
        account_id=rec.get("account_id"),
        research_subject=a1["subject"],
        task_goal=a1["user_goal"],
        content_angle=a1["content_angle"],
        writing_constraints=a1["writer_constraints"],
        aligned_intent_context=str((rec.get("angle_snapshot") or {}).get("writer_opportunity_block") or "")[:2000],
        strategy_reference=ref,
        strategy_present=True,
    )
    elapsed = int((time.perf_counter() - started) * 1000)
    issues = (out.get("critic") or {}).get("issues") or []
    quality_types = {
        "fact_error",
        "insufficient_evidence",
        "stiff_citation",
        "ai_boilerplate",
        "paraphrase_rehash",
        "off_brief",
        "style_suggestion",
        "title_body_mismatch",
        "false_first_person",
        "identity_mismatch",
        "completeness",
    }
    quality_issues = [
        i for i in issues if isinstance(i, dict) and (i.get("issue_type") or "") in quality_types
    ]
    has_quality = bool(quality_issues)
    return {
        "sample": "S3_expression_quality",
        "mark": "LIVE_LLM_ON_CRITIC",
        "status": "ok",
        "source": "A1 真实策略稿（真实材料 + 真实 Writer 输出）",
        "draft_a": out.get("draft_a"),
        "draft_b": out.get("draft_b"),
        "critic": out.get("critic"),
        "revise": out.get("revise"),
        "revised": out.get("revised"),
        "changed": out.get("changed"),
        "adopted_ready": out.get("adopted_ready"),
        "review_status": out.get("review_status"),
        "elapsed_ms": elapsed,
        "sample_qualified": has_quality,
        "qualification_note": (
            "真实输出确实存在表达质量问题，可作为第三态样本"
            if has_quality
            else "真实输出未出现明显表达质量问题 → 样本不满足条件（如实记录，不构成失败，不调 Prompt 重试）"
        ),
        "assertions": {
            "no_strategy_error": not any(
                (i.get("issue_type") or "") == "strategy_error" for i in issues if isinstance(i, dict)
            ),
            "no_execution_deviation": not any(
                (i.get("issue_type") or "") == "execution_deviation" for i in issues if isinstance(i, dict)
            ),
            "review_status_not_strategy_review": out.get("review_status")
            != "NEEDS_STRATEGY_REVIEW",
        },
    }


def run_s2b() -> Dict[str, Any]:
    """S2b：复用阶段三真实产出的偏差稿（A 稿，无策略）+ 该案例真实策略。

    travel_guide 案例：阶段三 A 稿（无策略）实际写成亲历者口吻
    （「我这种走两小时就犯困的人」「第二天只去东江湖，看完雾就撤」，
    content_type=分享），而同案例真实策略为 genre=经验分享 / stance=整理者
    （要求「参考时间线」「可砍取舍清单」，不得写成亲历实测）。
    这是系统真实产出的偏离稿，不是手写构造。
    """
    base = ROOT / "data" / "debug" / "direct_expression_strategy_ab_s3"
    a_path = base / "raw_outputs" / "travel_guide" / "A_response.json"
    s_path = base / "strategy_outputs" / "travel_guide.json"
    f_path = ROOT / "data" / "debug" / "direct_writer_prompt_ab_r2" / "frozen_inputs" / "travel_guide.json"
    if not (a_path.exists() and s_path.exists() and f_path.exists()):
        return {
            "sample": "S2b_execution_deviation",
            "status": "NOT_AVAILABLE",
            "reason": "阶段三 travel_guide 证据缺失",
        }
    a_raw = json.loads(a_path.read_text(encoding="utf-8"))
    strat = json.loads(s_path.read_text(encoding="utf-8")).get("strategy") or {}
    frozen = json.loads(f_path.read_text(encoding="utf-8"))
    draft = (a_raw.get("output") or {})
    if not draft.get("body") or not strat.get("genre"):
        return {
            "sample": "S2b_execution_deviation",
            "status": "NOT_AVAILABLE",
            "reason": "travel_guide A 稿或策略为空",
        }

    task_id = str(frozen.get("task_id") or "")
    rec = load_task(task_id) if task_id else None
    if not rec:
        return {
            "sample": "S2b_execution_deviation",
            "status": "NOT_AVAILABLE",
            "reason": f"找不到 travel_guide Task {task_id}",
        }

    input_snap = {
        "topic": frozen.get("topic") or "",
        "reason": frozen.get("reason") or "",
        "task_goal": frozen.get("task_goal") or "",
        "content_angle": frozen.get("content_angle") or "",
        "tone": frozen.get("tone") or "",
        "audience": frozen.get("audience") or "大学生女性",
        "research_subject": frozen.get("subject") or "",
        "has_creator_experience": bool(str(frozen.get("creator_experience") or "").strip()),
        "audience_insights": frozen.get("audience_insights") or "",
        "opportunity_summary": "",
    }
    ref = format_strategy_reference(
        {
            "strategy": strat,
            "input_snapshot": input_snap,
            "has_creator_experience": input_snap["has_creator_experience"],
        }
    )
    materials = build_direct_critic_materials(rec, writer_result=rec.get("writer_result"))
    started = time.perf_counter()
    out = critic_and_revise(
        draft_title=draft.get("title") or "",
        draft_body=draft.get("body") or "",
        topic=frozen.get("topic") or "",
        reason=frozen.get("reason") or "",
        audience=frozen.get("audience") or "大学生女性",
        tone=derive_tone_from_strategy({"strategy": strat}) or "真实分享",
        task_context=build_direct_task_context(rec),
        audience_insights=materials["audience_insights"] or frozen.get("audience_insights") or "",
        account_id=rec.get("account_id"),
        research_subject=frozen.get("subject") or "",
        task_goal=frozen.get("task_goal") or "",
        content_angle=frozen.get("content_angle") or "",
        writing_constraints=frozen.get("writing_constraints") or "",
        aligned_intent_context=str((rec.get("angle_snapshot") or {}).get("writer_opportunity_block") or "")[:2000],
        strategy_reference=ref,
        strategy_present=True,
    )
    elapsed = int((time.perf_counter() - started) * 1000)
    issues = (out.get("critic") or {}).get("issues") or []
    return {
        "sample": "S2b_execution_deviation",
        "mark": "LIVE_LLM_ON_CRITIC",
        "status": "ok",
        "draft_source": "阶段三真实产出 A 稿（无策略块，真实 Writer 生成，非手写）",
        "strategy_source": "阶段三 travel_guide 真实策略快照（独立注入，非本次 writer_run）",
        "source_task_id": task_id,
        "writer": {
            "has_strategy_block": False,
            "variant": "A",
            "template_path": a_raw.get("template_path"),
            "actual_prompt_sha256": a_raw.get("actual_prompt_sha256"),
            "draft": draft,
            "draft_sha256": _sha((draft.get("title") or "") + "\n" + (draft.get("body") or "")),
        },
        "strategy_injected": {
            "mode": "independent_override",
            "strategy": strat,
            "strategy_reference": ref,
            "has_creator_experience": input_snap["has_creator_experience"],
        },
        "critic_input": {
            "strategy_present": True,
            "strategy_reference_nonempty": bool(ref),
            "strategy_reference_contains_genre": f"文体 genre：{strat.get('genre')}" in ref,
            "draft_a_sha256": _sha((out.get("draft_a") or {}).get("body") or ""),
        },
        "draft_a": out.get("draft_a"),
        "draft_b": out.get("draft_b"),
        "critic": out.get("critic"),
        "revise": out.get("revise"),
        "revised": out.get("revised"),
        "changed": out.get("changed"),
        "adopted_ready": out.get("adopted_ready"),
        "review_status": out.get("review_status"),
        "elapsed_ms": elapsed,
        "assertions": {
            "writer_had_no_strategy": True,
            "critic_got_strategy": bool(ref) and f"文体 genre：{strat.get('genre')}" in ref,
            "has_execution_deviation": any(
                (i.get("issue_type") or "") == "execution_deviation" for i in issues if isinstance(i, dict)
            ),
            "has_strategy_error": any(
                (i.get("issue_type") or "") == "strategy_error" for i in issues if isinstance(i, dict)
            ),
            "revised_true": out.get("revised") is True,
            "review_status_is_revised": out.get("review_status") == "REVISED",
        },
    }


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    summary: Dict[str, Any] = {
        "mark": "LIVE_LLM_ON_CRITIC",
        "started_at": _utc(),
        "budget": "≤9 次 LLM 调用（1 正文 + ≤8 Critic×2）；不为预期结果反复生成",
        "samples": [],
    }
    try:
        a1 = load_a1()
    except Exception as e:
        summary["fatal"] = f"{type(e).__name__}: {e}"
        _dump(OUT / "summary.json", summary)
        print(summary["fatal"])
        return 1

    for name, fn in (
        ("S1", run_s1),
        ("S2", run_s2),
        ("S2b", lambda _a: run_s2b()),
        ("S3", run_s3),
    ):
        try:
            res = fn(a1)
        except Exception as e:
            res = {"sample": f"{name}_error", "status": "error", "error": f"{type(e).__name__}: {e}"}
            traceback.print_exc()
        _dump(OUT / f"{name.lower()}_result.json", res)
        summary["samples"].append(res)
        print(f"[{name}] status={res.get('status')} review_status={res.get('review_status')}")
        print(f"      assertions={res.get('assertions')}")

    summary["finished_at"] = _utc()
    _dump(OUT / "summary.json", summary)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
