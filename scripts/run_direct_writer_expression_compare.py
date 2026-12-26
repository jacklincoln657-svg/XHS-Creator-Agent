# -*- coding: utf-8 -*-
"""
Direct Writer 泛化表达规范 · LIVE 前后对照（仅改 aligned 中 Direct 规则块）。

严格对照条件：同 topic/reason/audience/tone/audience_insights/创作任务字段；
仅替换【第一人称与经历边界】并追加【Direct 泛化写作规范】。
历史 writer_result / pre_critic 仅作 HISTORICAL_REFERENCE，不作严格 before。
标注：LIVE_LLM_ON_WRITER
"""

from __future__ import annotations

import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from langchain_core.output_parsers import PydanticOutputParser
from langchain_core.prompts import ChatPromptTemplate

from app.models.schemas import ContentGenerateRequest, ContentGenerateResponse
from app.services.content_opportunity import format_selected_opportunity_block
from app.services.content_service import generate_contents, load_prompt_template
from app.services.experience_confirmation import (
    DIRECT_AUTHENTICITY_BLOCK,
    DIRECT_EXPRESSION_NORMS_BLOCK,
)
from app.services.writing_intent import format_task_context, merge_writing_context_blocks

OUT_DIR = ROOT / "data" / "debug" / "direct_writer_expression_improvement"
CASES_DIR = OUT_DIR / "cases"
OLD_AUTH_HEAD = "【第一人称与经历边界】"
EXPR_HEAD = "【Direct 泛化写作规范】"

# 旧块原文（修改前常量，用于严格 before 重建）
LEGACY_AUTHENTICITY_BLOCK = (
    "【第一人称与经历边界】\n"
    "允许并鼓励：第一人称观点、口语共情、提问、普遍场景、合理假设。"
    "禁止：把评论/他人笔记经历改写成创作者亲历；"
    "禁止在无「创作者提供的真实经历」时编造具体时长、私人对话、履历与结果数据。"
    "不要因此改成第三人称报告体。"
)


def _utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def _first_content(writer_result: Optional[Dict[str, Any]]) -> Tuple[str, str, str, str]:
    if not writer_result:
        return "", "", "", ""
    results = writer_result.get("results") or []
    if not results:
        return "", "", "", ""
    block = results[0] if isinstance(results[0], dict) else {}
    topic = block.get("topic") or {}
    contents = block.get("contents") or []
    c0 = contents[0] if contents and isinstance(contents[0], dict) else {}
    return (
        str(topic.get("title") or "").strip(),
        str(topic.get("reason") or "").strip(),
        str(c0.get("title") or "").strip(),
        str(c0.get("body") or "").strip(),
    )


def _swap_aligned_to_new(aligned_legacy: str) -> str:
    """把冻结 aligned 中的旧 Authenticity 换成新 Authenticity + Expression。"""
    text = (aligned_legacy or "").strip()
    if not text:
        return DIRECT_AUTHENTICITY_BLOCK + "\n\n" + DIRECT_EXPRESSION_NORMS_BLOCK

    # 若已含新规范，原样返回
    if EXPR_HEAD in text and "不默认写成亲历分享" in text:
        return text

    start = text.find(OLD_AUTH_HEAD)
    if start < 0:
        # 无旧块：在写稿要求后或开头插入
        return merge_writing_context_blocks(
            text, DIRECT_AUTHENTICITY_BLOCK, DIRECT_EXPRESSION_NORMS_BLOCK
        )

    # 找到 Authenticity 段结束（下一个 \n\n【 或文末）
    after = text[start + 1 :]
    m = re.search(r"\n\n【", after)
    if m:
        end = start + 1 + m.start()
        head = text[:start].rstrip()
        tail = text[end:].lstrip()  # 以【开头
        return merge_writing_context_blocks(
            head, DIRECT_AUTHENTICITY_BLOCK, DIRECT_EXPRESSION_NORMS_BLOCK, tail
        )
    head = text[:start].rstrip()
    return merge_writing_context_blocks(
        head, DIRECT_AUTHENTICITY_BLOCK, DIRECT_EXPRESSION_NORMS_BLOCK
    )


def _ensure_legacy_aligned(aligned: str) -> str:
    """确保 before 使用旧 Authenticity（无 Expression 块）。"""
    text = (aligned or "").strip()
    if not text:
        return LEGACY_AUTHENTICITY_BLOCK
    if "允许并鼓励：第一人称" in text and EXPR_HEAD not in text:
        return text
    # 若已是新文案，回写为旧块以便严格 before
    start = text.find(OLD_AUTH_HEAD)
    if start < 0:
        return merge_writing_context_blocks(text, LEGACY_AUTHENTICITY_BLOCK)
    after = text[start + 1 :]
    m = re.search(r"\n\n【", after)
    if m:
        end = start + 1 + m.start()
        head = text[:start].rstrip()
        tail = text[end:].lstrip()
        # 去掉可能已有的 Expression 段
        if tail.startswith(EXPR_HEAD):
            m2 = re.search(r"\n\n【", tail[1:])
            if m2:
                tail = tail[1 + m2.start() :].lstrip()
            else:
                tail = ""
        return merge_writing_context_blocks(head, LEGACY_AUTHENTICITY_BLOCK, tail)
    return merge_writing_context_blocks(text[:start].rstrip(), LEGACY_AUTHENTICITY_BLOCK)


def _build_task_context(
    aligned: str,
    *,
    subject: str,
    task_goal: str,
    content_angle: str,
    opportunity_snapshot: Optional[Dict[str, Any]],
) -> str:
    intent = merge_writing_context_blocks(
        aligned,
        format_task_context(
            research_subject=subject,
            task_goal=task_goal,
            content_angle=content_angle,
        ),
    )
    opp_block = ""
    if isinstance(opportunity_snapshot, dict) and str(opportunity_snapshot.get("title") or "").strip():
        try:
            opp_block = format_selected_opportunity_block(opportunity_snapshot) or ""
        except Exception:
            opp_block = ""
    return merge_writing_context_blocks(intent, opp_block)


def _render_prompt(req: ContentGenerateRequest) -> str:
    template = load_prompt_template()
    parser = PydanticOutputParser(pydantic_object=ContentGenerateResponse)
    prompt = ChatPromptTemplate.from_template(template)
    msgs = prompt.format_messages(
        count=req.count,
        topic=req.topic,
        reason=req.reason,
        audience=req.audience,
        tone=req.tone,
        audience_insights=(req.audience_insights or "").strip()
        or "（无写作素材包，请仅依据选题与受众正常创作，勿编造评论反馈）",
        task_context=(req.task_context or "").strip()
        or "（无已确认创作任务；请依据选题与受众创作，勿编造用户意图）",
        format_instructions=parser.get_format_instructions(),
    )
    return "\n\n".join(getattr(m, "content", str(m)) for m in msgs)


def _load_stage_b1(case_id: str) -> Optional[Dict[str, Any]]:
    p = ROOT / "data" / "debug" / "direct_writer_stage_b1" / "cases" / f"{case_id}.json"
    if not p.exists():
        return None
    return json.loads(p.read_text(encoding="utf-8"))


def _load_task(task_id: str) -> Optional[Dict[str, Any]]:
    p = ROOT / "data" / "raw" / "direct_tasks" / f"{task_id}.json"
    if not p.exists():
        return None
    return json.loads(p.read_text(encoding="utf-8"))


def _pack_from_stage_b1(case_id: str, label: str, resonance: bool) -> Optional[Dict[str, Any]]:
    raw = _load_stage_b1(case_id)
    if not raw:
        return None
    trace = raw.get("writer_input_trace") or {}
    wr = raw.get("writer_result") or {}
    topic, reason, hist_title, hist_body = _first_content(wr)
    insights = str(wr.get("audience_insights") or "").strip()
    aligned = str(trace.get("aligned_intent_context") or "").strip()
    if not (topic and reason and insights and aligned):
        return {
            "case_id": label,
            "status": "NOT_AVAILABLE",
            "reason": "冻结输入不完整（缺 topic/reason/insights/aligned）",
            "resonance_case": resonance,
        }
    return {
        "case_id": label,
        "status": "READY",
        "resonance_case": resonance,
        "source": f"direct_writer_stage_b1/cases/{case_id}.json",
        "task_id": trace.get("task_id") or raw.get("task_id"),
        "run_id": trace.get("run_id") or raw.get("run_id"),
        "subject": str(trace.get("research_subject") or ""),
        "task_goal": str(trace.get("task_goal") or ""),
        "content_angle": str(trace.get("content_angle") or ""),
        "audience": str(trace.get("audience") or "大学生女性"),
        "tone": str(trace.get("tone") or "真实分享"),
        "creator_experience": str(trace.get("creator_experience") or ""),
        "writing_constraints_in_aligned": "【写稿要求】" in aligned,
        "aligned_legacy": aligned,
        "opportunity_snapshot": trace.get("selected_opportunity_snapshot"),
        "topic": topic,
        "reason": reason,
        "audience_insights": insights,
        "historical_reference": {
            "note": "历史 Writer 原稿；输入时代与本次 LIVE 不完全等同会话，仅供参考",
            "title": hist_title,
            "body": hist_body,
        },
        "note_titles": trace.get("note_titles") or [],
    }


def _pack_from_task(task_id: str, label: str, resonance: bool) -> Optional[Dict[str, Any]]:
    raw = _load_task(task_id)
    if not raw:
        return {
            "case_id": label,
            "status": "NOT_AVAILABLE",
            "reason": f"任务文件不存在: {task_id}",
            "resonance_case": resonance,
        }
    # prefer pre_critic for historical body; insights from current writer_result
    wr = raw.get("writer_result") or {}
    pre = raw.get("writer_result_pre_critic") or wr
    trace = raw.get("writer_input_trace") or {}
    topic, reason, _, _ = _first_content(wr if (wr.get("results")) else pre)
    _, _, hist_title, hist_body = _first_content(pre)
    insights = str(wr.get("audience_insights") or "").strip()
    aligned = str(trace.get("aligned_intent_context") or "").strip()
    if not (topic and reason and insights and aligned):
        return {
            "case_id": label,
            "status": "NOT_AVAILABLE",
            "reason": "任务冻结输入不完整（缺 topic/reason/insights/aligned）",
            "resonance_case": resonance,
            "task_id": task_id,
        }
    return {
        "case_id": label,
        "status": "READY",
        "resonance_case": resonance,
        "source": f"data/raw/direct_tasks/{task_id}.json",
        "task_id": task_id,
        "run_id": raw.get("run_id") or trace.get("run_id"),
        "subject": str(trace.get("research_subject") or raw.get("subject") or ""),
        "task_goal": str(trace.get("task_goal") or raw.get("user_goal") or ""),
        "content_angle": str(trace.get("content_angle") or raw.get("content_angle") or ""),
        "audience": str(trace.get("audience") or "大学生女性"),
        "tone": str(trace.get("tone") or "真实分享"),
        "creator_experience": str(
            trace.get("creator_experience") or raw.get("creator_experience") or ""
        ),
        "aligned_legacy": aligned,
        "opportunity_snapshot": trace.get("selected_opportunity_snapshot"),
        "topic": topic,
        "reason": reason,
        "audience_insights": insights,
        "historical_reference": {
            "note": "优先 writer_result_pre_critic；仅 HISTORICAL_REFERENCE",
            "title": hist_title,
            "body": hist_body,
        },
        "note_titles": trace.get("note_titles") or [],
    }


def run_one(pack: Dict[str, Any]) -> Dict[str, Any]:
    if pack.get("status") != "READY":
        return pack

    aligned_before = _ensure_legacy_aligned(pack["aligned_legacy"])
    aligned_after = _swap_aligned_to_new(pack["aligned_legacy"])

    tc_before = _build_task_context(
        aligned_before,
        subject=pack["subject"],
        task_goal=pack["task_goal"],
        content_angle=pack["content_angle"],
        opportunity_snapshot=pack.get("opportunity_snapshot"),
    )
    tc_after = _build_task_context(
        aligned_after,
        subject=pack["subject"],
        task_goal=pack["task_goal"],
        content_angle=pack["content_angle"],
        opportunity_snapshot=pack.get("opportunity_snapshot"),
    )

    base_kw = dict(
        topic=pack["topic"],
        reason=pack["reason"],
        audience=pack["audience"],
        tone=pack["tone"],
        count=1,
        audience_insights=pack["audience_insights"],
    )
    req_before = ContentGenerateRequest(**base_kw, task_context=tc_before)
    req_after = ContentGenerateRequest(**base_kw, task_context=tc_after)

    prompt_before = _render_prompt(req_before)
    prompt_after = _render_prompt(req_after)

    out_before = generate_contents(req_before)
    out_after = generate_contents(req_after)

    def _dump_resp(resp: ContentGenerateResponse) -> Dict[str, Any]:
        if hasattr(resp, "model_dump"):
            return resp.model_dump(mode="json")
        return {"contents": []}

    db = _dump_resp(out_before)
    da = _dump_resp(out_after)
    cb = (db.get("contents") or [{}])[0]
    ca = (da.get("contents") or [{}])[0]

    return {
        "case_id": pack["case_id"],
        "status": "COMPARED",
        "mark": "LIVE_LLM_ON_WRITER",
        "compared_at": _utc(),
        "resonance_case": pack["resonance_case"],
        "source": pack["source"],
        "task_id": pack.get("task_id"),
        "run_id": pack.get("run_id"),
        "frozen_inputs": {
            "subject": pack["subject"],
            "task_goal": pack["task_goal"],
            "content_angle": pack["content_angle"],
            "audience": pack["audience"],
            "tone": pack["tone"],
            "topic": pack["topic"],
            "reason": pack["reason"],
            "creator_experience": pack.get("creator_experience") or "",
            "note_titles": pack.get("note_titles") or [],
            "audience_insights_chars": len(pack["audience_insights"]),
            "aligned_before_has_encourage_first_person": "允许并鼓励：第一人称" in aligned_before,
            "aligned_after_has_expression_norms": EXPR_HEAD in aligned_after,
            "only_diff": "Direct Authenticity 文案 + Expression Norms 块；其余冻结字段相同",
        },
        "historical_reference": pack.get("historical_reference"),
        "live_before": {
            "title": cb.get("title"),
            "body": cb.get("body"),
            "content_type": cb.get("content_type"),
            "hashtags": cb.get("hashtags"),
        },
        "live_after": {
            "title": ca.get("title"),
            "body": ca.get("body"),
            "content_type": ca.get("content_type"),
            "hashtags": ca.get("hashtags"),
        },
        "aligned_before": aligned_before,
        "aligned_after": aligned_after,
        "prompt_before_path": None,
        "prompt_after_path": None,
        "prompt_before_chars": len(prompt_before),
        "prompt_after_chars": len(prompt_after),
        "_prompt_before": prompt_before,
        "_prompt_after": prompt_after,
    }


def main() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    CASES_DIR.mkdir(parents=True, exist_ok=True)

    packs = [
        _pack_from_stage_b1("case_02", "game_recommend", False),
        _pack_from_task("dt_c8ea536d02f34fa79bceb784", "travel_guide", False),
        _pack_from_task("dt_5cced69e188941c796acf394", "roommate_resonance", True),
        _pack_from_stage_b1("case_01", "workplace_resonance", True),
        {
            "case_id": "literary_analysis",
            "status": "NOT_AVAILABLE",
            "reason": "无文学/书评完整冻结 Direct Writer 输入，不补造",
            "resonance_case": False,
        },
    ]

    results = []
    for pack in packs:
        assert pack is not None
        print(f"==> {pack.get('case_id')} status={pack.get('status')}", flush=True)
        if pack.get("status") != "READY":
            results.append(pack)
            (CASES_DIR / f"{pack['case_id']}.json").write_text(
                json.dumps(pack, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            continue
        try:
            compared = run_one(pack)
            # persist prompts separately
            pb = compared.pop("_prompt_before")
            pa = compared.pop("_prompt_after")
            pb_path = CASES_DIR / f"{pack['case_id']}_prompt_before.txt"
            pa_path = CASES_DIR / f"{pack['case_id']}_prompt_after.txt"
            pb_path.write_text(pb, encoding="utf-8")
            pa_path.write_text(pa, encoding="utf-8")
            compared["prompt_before_path"] = str(pb_path.relative_to(ROOT)).replace("\\", "/")
            compared["prompt_after_path"] = str(pa_path.relative_to(ROOT)).replace("\\", "/")
            results.append(compared)
            (CASES_DIR / f"{pack['case_id']}.json").write_text(
                json.dumps(compared, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            print(
                f"    LIVE ok before_title={(compared['live_before'].get('title') or '')[:40]}",
                flush=True,
            )
        except Exception as e:
            err = {
                "case_id": pack["case_id"],
                "status": "ERROR",
                "mark": "LIVE_LLM_ON_WRITER",
                "error": f"{type(e).__name__}: {e}",
                "resonance_case": pack.get("resonance_case"),
            }
            results.append(err)
            (CASES_DIR / f"{pack['case_id']}.json").write_text(
                json.dumps(err, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            print(f"    ERROR {e}", flush=True)

    summary = {
        "mark": "LIVE_LLM_ON_WRITER",
        "finished_at": _utc(),
        "cases": [
            {
                "case_id": r.get("case_id"),
                "status": r.get("status"),
                "resonance_case": r.get("resonance_case"),
                "error": r.get("error") or r.get("reason"),
            }
            for r in results
        ],
    }
    (OUT_DIR / "live_compare_manifest.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
