# -*- coding: utf-8 -*-
"""
阶段三：Direct Writer Prompt 效果 A/B（LIVE_LLM_FROZEN_INPUT_AB）

A = 全局 content_generation_prompt.txt
    + LEGACY Authenticity（允许并鼓励第一人称）
    + DIRECT_EXPRESSION_NORMS_BLOCK
B = content_generation_prompt_direct_exp.txt
    + 当前 DIRECT_AUTHENTICITY_BLOCK
    + 不重复注入 Expression Norms

不修改生产链路；独立 Harness。不调用 Critic。
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from langchain_core.output_parsers import PydanticOutputParser
from langchain_core.prompts import ChatPromptTemplate

from app.core.config import settings
from app.models.schemas import ContentGenerateRequest, ContentGenerateResponse
from app.services.content_opportunity import format_selected_opportunity_block
from app.services.content_service import (
    DEFAULT_CONTENT_PROMPT_PATH,
    generate_contents,
    load_prompt_template,
)
from app.services.experience_confirmation import (
    DIRECT_AUTHENTICITY_BLOCK,
    DIRECT_EXPRESSION_NORMS_BLOCK,
)
from app.services.writing_intent import format_task_context, merge_writing_context_blocks

# 阶段四后历史实验 Prompt 已从 app/prompts/ 删除；按需从冻结副本还原以保证本脚本可复现。
sys.path.insert(0, str(Path(__file__).resolve().parent))
from archived_exp_prompt import ensure_exp_prompt

DIRECT_CONTENT_PROMPT_EXPERIMENT_PATH = ensure_exp_prompt()

OUT = ROOT / "data" / "debug" / "direct_writer_prompt_ab"
MARK = "LIVE_LLM_FROZEN_INPUT_AB"

# A 组：修改前 Authenticity（生产已改文案，须 Harness 重建）
LEGACY_AUTHENTICITY_BLOCK = (
    "【第一人称与经历边界】\n"
    "允许并鼓励：第一人称观点、口语共情、提问、普遍场景、合理假设。"
    "禁止：把评论/他人笔记经历改写成创作者亲历；"
    "禁止在无「创作者提供的真实经历」时编造具体时长、私人对话、履历与结果数据。"
    "不要因此改成第三人称报告体。"
)

AUTH_HEAD = "【第一人称与经历边界】"
EXPR_HEAD = "【Direct 泛化写作规范】"


def _utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _strip_auth_expr(aligned: str) -> str:
    """去掉 aligned 中的 Authenticity / Expression 段，保留写稿要求/经历/机会等。"""
    text = (aligned or "").strip()
    if not text:
        return ""
    parts = re.split(r"\n\n(?=【)", text)
    kept = []
    for p in parts:
        p = p.strip()
        if not p:
            continue
        if p.startswith(AUTH_HEAD) or p.startswith(EXPR_HEAD):
            continue
        kept.append(p)
    return "\n\n".join(kept)


def _build_aligned(base_without_blocks: str, *blocks: str) -> str:
    return merge_writing_context_blocks(base_without_blocks, *blocks)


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
    opp = ""
    if isinstance(opportunity_snapshot, dict) and str(opportunity_snapshot.get("title") or "").strip():
        try:
            opp = format_selected_opportunity_block(opportunity_snapshot) or ""
        except Exception:
            opp = ""
    return merge_writing_context_blocks(intent, opp)


def _render_actual_prompt(req: ContentGenerateRequest, template_path: Optional[str]) -> str:
    template = load_prompt_template(template_path)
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


def _first_topic(wr: Dict[str, Any]) -> Tuple[str, str, Dict[str, Any]]:
    results = wr.get("results") or []
    if not results:
        return "", "", {}
    block = results[0] if isinstance(results[0], dict) else {}
    topic = block.get("topic") or {}
    contents = block.get("contents") or []
    c0 = contents[0] if contents and isinstance(contents[0], dict) else {}
    return (
        str(topic.get("title") or "").strip(),
        str(topic.get("reason") or "").strip(),
        c0 if isinstance(c0, dict) else {},
    )


def _load_json(path: Path) -> Dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def freeze_from_stage_b1(case_file: Path, case_id: str, meta: Dict[str, Any]) -> Dict[str, Any]:
    raw = _load_json(case_file)
    tr = raw.get("writer_input_trace") or {}
    wr = raw.get("writer_result") or {}
    topic, reason, hist = _first_topic(wr)
    return {
        "case_id": case_id,
        "mark": MARK,
        "source": str(case_file.relative_to(ROOT)).replace("\\", "/"),
        "classification": meta,
        "frozen_at": _utc(),
        "task_id": tr.get("task_id") or raw.get("task_id"),
        "run_id": tr.get("run_id") or raw.get("run_id"),
        "subject": str(tr.get("research_subject") or ""),
        "task_goal": str(tr.get("task_goal") or ""),
        "content_angle": str(tr.get("content_angle") or ""),
        "audience": str(tr.get("audience") or "大学生女性"),
        "tone": str(tr.get("tone") or "真实分享"),
        "creator_experience": str(tr.get("creator_experience") or ""),
        "aligned_legacy_raw": str(tr.get("aligned_intent_context") or ""),
        "aligned_base": _strip_auth_expr(str(tr.get("aligned_intent_context") or "")),
        "opportunity_snapshot": tr.get("selected_opportunity_snapshot"),
        "topic": topic,
        "reason": reason,
        "audience_insights": str(wr.get("audience_insights") or ""),
        "note_titles": tr.get("note_titles") or [],
        "note_count": tr.get("note_count"),
        "historical_reference_only": {
            "title": hist.get("title"),
            "body": hist.get("body"),
            "content_type": hist.get("content_type"),
            "note": "历史稿仅参考，不作 A 组输出",
        },
        "model_defaults": {
            "openai_model": settings.openai_model,
            "openai_temperature": settings.openai_temperature,
            "openai_base_url": settings.openai_base_url,
        },
    }


def freeze_from_task(task_id: str, case_id: str, meta: Dict[str, Any]) -> Dict[str, Any]:
    path = ROOT / "data" / "raw" / "direct_tasks" / f"{task_id}.json"
    raw = _load_json(path)
    tr = raw.get("writer_input_trace") or {}
    wr = raw.get("writer_result") or {}
    pre = raw.get("writer_result_pre_critic") or wr
    topic, reason, _ = _first_topic(wr if wr.get("results") else pre)
    _, _, hist = _first_topic(pre if isinstance(pre, dict) else wr)
    return {
        "case_id": case_id,
        "mark": MARK,
        "source": str(path.relative_to(ROOT)).replace("\\", "/"),
        "classification": meta,
        "frozen_at": _utc(),
        "task_id": task_id,
        "run_id": raw.get("run_id") or tr.get("run_id"),
        "subject": str(tr.get("research_subject") or raw.get("subject") or ""),
        "task_goal": str(tr.get("task_goal") or raw.get("user_goal") or ""),
        "content_angle": str(tr.get("content_angle") or raw.get("content_angle") or ""),
        "audience": str(tr.get("audience") or "大学生女性"),
        "tone": str(tr.get("tone") or "真实分享"),
        "creator_experience": str(
            tr.get("creator_experience") or raw.get("creator_experience") or ""
        ),
        "writing_constraints": str(raw.get("writing_constraints") or ""),
        "aligned_legacy_raw": str(tr.get("aligned_intent_context") or ""),
        "aligned_base": _strip_auth_expr(str(tr.get("aligned_intent_context") or "")),
        "opportunity_snapshot": tr.get("selected_opportunity_snapshot"),
        "topic": topic,
        "reason": reason,
        "audience_insights": str(wr.get("audience_insights") or ""),
        "note_titles": tr.get("note_titles") or [],
        "note_count": tr.get("note_count"),
        "historical_reference_only": {
            "title": hist.get("title"),
            "body": hist.get("body"),
            "content_type": hist.get("content_type"),
            "note": "历史稿仅参考，不作 A 组输出",
        },
        "model_defaults": {
            "openai_model": settings.openai_model,
            "openai_temperature": settings.openai_temperature,
            "openai_base_url": settings.openai_base_url,
        },
    }


def _run_variant(
    frozen: Dict[str, Any],
    *,
    variant: str,
    template_path: Optional[str],
    aligned: str,
) -> Dict[str, Any]:
    run_id = f"{frozen['case_id']}_{variant}_{uuid.uuid4().hex[:10]}"
    tc = _build_task_context(
        aligned,
        subject=frozen["subject"],
        task_goal=frozen["task_goal"],
        content_angle=frozen["content_angle"],
        opportunity_snapshot=frozen.get("opportunity_snapshot"),
    )
    req = ContentGenerateRequest(
        topic=frozen["topic"],
        reason=frozen["reason"],
        audience=frozen["audience"],
        tone=frozen["tone"],
        count=1,
        audience_insights=frozen["audience_insights"],
        task_context=tc,
        prompt_template_path=template_path,
    )
    actual_prompt = _render_actual_prompt(req, template_path)
    request_dump = req.model_dump(mode="json")
    started = time.perf_counter()
    status = "ok"
    error = None
    response_dump: Dict[str, Any] = {}
    try:
        resp = generate_contents(req)
        response_dump = resp.model_dump(mode="json") if hasattr(resp, "model_dump") else {}
    except Exception as e:
        status = "error"
        error = f"{type(e).__name__}: {e}"
    elapsed_ms = int((time.perf_counter() - started) * 1000)
    content0 = {}
    if response_dump.get("contents"):
        content0 = response_dump["contents"][0] or {}
    return {
        "run_id": run_id,
        "variant": variant,
        "status": status,
        "error": error,
        "started_at": _utc(),
        "elapsed_ms": elapsed_ms,
        "template_path": template_path or DEFAULT_CONTENT_PROMPT_PATH,
        "aligned_used": aligned,
        "request": request_dump,
        "actual_prompt_sha256": _sha256_text(actual_prompt),
        "actual_prompt_chars": len(actual_prompt),
        "model": {
            "openai_model": settings.openai_model,
            "openai_temperature": settings.openai_temperature,
            "openai_base_url": settings.openai_base_url,
            "token_usage": "NOT_AVAILABLE_via_generate_contents_parser_path",
        },
        "output": {
            "title": content0.get("title"),
            "body": content0.get("body"),
            "content_type": content0.get("content_type"),
            "hashtags": content0.get("hashtags"),
            "cta": content0.get("cta"),
            "image_suggestion": content0.get("image_suggestion"),
        },
        "raw_response": response_dump,
        "_actual_prompt": actual_prompt,
    }


def run_case(frozen: Dict[str, Any], order: List[str], log_fh) -> Dict[str, Any]:
    case_id = frozen["case_id"]
    case_dir = OUT / "raw_runs" / case_id
    case_dir.mkdir(parents=True, exist_ok=True)

    if frozen.get("status") == "NOT_AVAILABLE":
        rec = {"case_id": case_id, "status": "NOT_AVAILABLE", "reason": frozen.get("reason")}
        (case_dir / "status.json").write_text(
            json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        log_fh.write(json.dumps({**rec, "ts": _utc()}, ensure_ascii=False) + "\n")
        return rec

    base = frozen["aligned_base"]
    aligned_a = _build_aligned(base, LEGACY_AUTHENTICITY_BLOCK, DIRECT_EXPRESSION_NORMS_BLOCK)
    aligned_b = _build_aligned(base, DIRECT_AUTHENTICITY_BLOCK)

    results = {}
    for variant in order:
        if variant == "A":
            out = _run_variant(
                frozen,
                variant="A",
                template_path=None,
                aligned=aligned_a,
            )
        else:
            out = _run_variant(
                frozen,
                variant="B",
                template_path=DIRECT_CONTENT_PROMPT_EXPERIMENT_PATH,
                aligned=aligned_b,
            )
        prompt_text = out.pop("_actual_prompt")
        (case_dir / f"{variant}_actual_prompt.txt").write_text(prompt_text, encoding="utf-8")
        (case_dir / f"{variant}_request.json").write_text(
            json.dumps(
                {
                    "request": out["request"],
                    "template_path": out["template_path"],
                    "aligned_used": out["aligned_used"],
                    "model": out["model"],
                    "run_id": out["run_id"],
                    "actual_prompt_sha256": out["actual_prompt_sha256"],
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        (case_dir / f"{variant}_response.json").write_text(
            json.dumps(
                {
                    "status": out["status"],
                    "error": out["error"],
                    "elapsed_ms": out["elapsed_ms"],
                    "started_at": out["started_at"],
                    "output": out["output"],
                    "raw_response": out["raw_response"],
                    "run_id": out["run_id"],
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        results[variant] = out
        log_fh.write(
            json.dumps(
                {
                    "ts": _utc(),
                    "case_id": case_id,
                    "variant": variant,
                    "status": out["status"],
                    "error": out["error"],
                    "run_id": out["run_id"],
                    "elapsed_ms": out["elapsed_ms"],
                    "prompt_sha256": out["actual_prompt_sha256"],
                },
                ensure_ascii=False,
            )
            + "\n"
        )
        log_fh.flush()
        print(f"  {case_id} {variant}: {out['status']} {out['elapsed_ms']}ms", flush=True)

    summary = {
        "case_id": case_id,
        "mark": MARK,
        "classification": frozen.get("classification"),
        "order": order,
        "A": {
            "status": results["A"]["status"],
            "error": results["A"]["error"],
            "run_id": results["A"]["run_id"],
            "output": results["A"]["output"],
            "prompt_sha256": results["A"]["actual_prompt_sha256"],
            "elapsed_ms": results["A"]["elapsed_ms"],
        },
        "B": {
            "status": results["B"]["status"],
            "error": results["B"]["error"],
            "run_id": results["B"]["run_id"],
            "output": results["B"]["output"],
            "prompt_sha256": results["B"]["actual_prompt_sha256"],
            "elapsed_ms": results["B"]["elapsed_ms"],
        },
    }
    (case_dir / "pair_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return summary


def prepare_snapshots() -> None:
    snap = OUT / "prompt_snapshots"
    snap.mkdir(parents=True, exist_ok=True)
    global_p = ROOT / DEFAULT_CONTENT_PROMPT_PATH
    exp_p = ROOT / DIRECT_CONTENT_PROMPT_EXPERIMENT_PATH
    (snap / "A_global_prompt.txt").write_text(
        global_p.read_text(encoding="utf-8"), encoding="utf-8"
    )
    (snap / "A_authenticity_block.txt").write_text(LEGACY_AUTHENTICITY_BLOCK, encoding="utf-8")
    (snap / "A_expression_norms_block.txt").write_text(
        DIRECT_EXPRESSION_NORMS_BLOCK, encoding="utf-8"
    )
    (snap / "B_direct_experiment_prompt.txt").write_text(
        exp_p.read_text(encoding="utf-8"), encoding="utf-8"
    )
    (snap / "B_authenticity_block.txt").write_text(
        DIRECT_AUTHENTICITY_BLOCK, encoding="utf-8"
    )
    hashes = {
        "A_global_prompt.txt": _sha256_file(snap / "A_global_prompt.txt"),
        "A_authenticity_block.txt": _sha256_text(LEGACY_AUTHENTICITY_BLOCK),
        "A_expression_norms_block.txt": _sha256_text(DIRECT_EXPRESSION_NORMS_BLOCK),
        "B_direct_experiment_prompt.txt": _sha256_file(snap / "B_direct_experiment_prompt.txt"),
        "B_authenticity_block.txt": _sha256_text(DIRECT_AUTHENTICITY_BLOCK),
        "source_global_prompt": _sha256_file(global_p),
        "source_exp_prompt": _sha256_file(exp_p),
    }
    (snap / "actual_prompt_hashes.json").write_text(
        json.dumps(hashes, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    manifest = {
        "A": {
            "template": DEFAULT_CONTENT_PROMPT_PATH,
            "aligned_blocks": [
                "LEGACY_AUTHENTICITY_BLOCK",
                "DIRECT_EXPRESSION_NORMS_BLOCK",
                "case aligned_base (constraints/experience/opportunity)",
            ],
            "note": "重建修改前 Direct 完整规则；非当前生产注入组合",
        },
        "B": {
            "template": DIRECT_CONTENT_PROMPT_EXPERIMENT_PATH,
            "aligned_blocks": [
                "DIRECT_AUTHENTICITY_BLOCK (current)",
                "case aligned_base",
            ],
            "note": "Expression Norms 已在实验 Prompt 文件内；不重复注入",
        },
    }
    (snap / "prompt_composition_manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def main() -> None:
    for sub in [
        "frozen_inputs",
        "prompt_snapshots",
        "raw_runs",
        "case_evaluations",
        "test_execution",
    ]:
        (OUT / sub).mkdir(parents=True, exist_ok=True)

    prepare_snapshots()

    cases: List[Dict[str, Any]] = []

    # 1 game — core (game slot)
    game = freeze_from_stage_b1(
        ROOT / "data/debug/direct_writer_stage_b1/cases/case_02.json",
        "game_recommendation",
        {
            "type": "non_resonance_recommend",
            "counts_for_core_threshold": False,
            "counts_as_game_slot": True,
            "note": "种草推荐；topic 含第一人称钩子，归因时区分任务 vs 材料",
        },
    )
    cases.append(game)

    # 2–3 true neutrals — missing
    for cid, reason in [
        (
            "neutral_case_a",
            "现有冻结 Direct 输入缺少「非共鸣且无分享/实测/体验/亲历预设」的完整案例（tone/goal/angle/topic 均中性）。禁止补造材料。",
        ),
        (
            "neutral_case_b",
            "同上。扫描 data/raw/direct_tasks 与 stage_b1 后仍不足两个合格中性非共鸣冻结输入。",
        ),
    ]:
        cases.append(
            {
                "case_id": cid,
                "status": "NOT_AVAILABLE",
                "reason": reason,
                "classification": {
                    "type": "neutral_non_resonance",
                    "counts_for_core_threshold": True,
                    "available": False,
                },
            }
        )

    # exploratory near-neutral (does NOT count for core)
    anime = freeze_from_task(
        "dt_f2098221755f46b68c0954f8",
        "anime_discussion",
        {
            "type": "near_neutral_exploratory",
            "counts_for_core_threshold": False,
            "note": "题材偏讨论/接受度分裂，但 goal=分享、angle=安利分享、tone=真实分享，含分享先验，不计入中性核心门槛",
        },
    )
    cases.append(anime)

    travel = freeze_from_task(
        "dt_c8ea536d02f34fa79bceb784",
        "travel_guide",
        {
            "type": "strong_experience_boundary",
            "counts_for_core_threshold": False,
            "note": "topic/angle 含实测/个人体验向，边界案例",
        },
    )
    cases.append(travel)

    roommate = freeze_from_task(
        "dt_5cced69e188941c796acf394",
        "co_living",
        {
            "type": "resonance_aux",
            "counts_for_core_threshold": False,
        },
    )
    cases.append(roommate)

    workplace = freeze_from_stage_b1(
        ROOT / "data/debug/direct_writer_stage_b1/cases/case_01.json",
        "workplace",
        {
            "type": "resonance_aux",
            "counts_for_core_threshold": False,
        },
    )
    cases.append(workplace)

    cases.append(
        {
            "case_id": "literary_analysis",
            "status": "NOT_AVAILABLE",
            "reason": "无文学/书评完整冻结 Direct Writer 输入",
            "classification": {
                "type": "literary",
                "counts_for_core_threshold": False,
                "available": False,
            },
        }
    )

    # save frozen inputs
    for c in cases:
        cid = c["case_id"]
        (OUT / "frozen_inputs" / f"{cid}.json").write_text(
            json.dumps(c, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    # environment
    try:
        commit = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=str(ROOT), text=True
        ).strip()
    except Exception:
        commit = "UNKNOWN"
    env = {
        "mark": MARK,
        "started_at": _utc(),
        "cwd": str(ROOT),
        "git_commit": commit,
        "openai_model": settings.openai_model,
        "openai_temperature": settings.openai_temperature,
        "openai_base_url": settings.openai_base_url,
        "python": sys.version,
    }
    (OUT / "test_execution" / "environment.json").write_text(
        json.dumps(env, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    # interleaved order: B then A for odd cases, A then B for even — reduce position bias a bit
    log_path = OUT / "test_execution" / "execution_log.jsonl"
    results = []
    with log_path.open("w", encoding="utf-8") as log_fh:
        runnable = [c for c in cases if c.get("status") != "NOT_AVAILABLE"]
        for i, frozen in enumerate(runnable):
            order = ["B", "A"] if i % 2 == 0 else ["A", "B"]
            print(f"==> {frozen['case_id']} order={order}", flush=True)
            # validate freeze completeness
            missing = [
                k
                for k in ("topic", "reason", "audience_insights", "aligned_base")
                if not str(frozen.get(k) or "").strip()
            ]
            if missing:
                rec = {
                    "case_id": frozen["case_id"],
                    "status": "ERROR",
                    "error": f"incomplete freeze: {missing}",
                }
                results.append(rec)
                log_fh.write(json.dumps({**rec, "ts": _utc()}, ensure_ascii=False) + "\n")
                continue
            results.append(run_case(frozen, order, log_fh))
        for c in cases:
            if c.get("status") == "NOT_AVAILABLE":
                results.append(run_case(c, [], log_fh))

    (OUT / "test_execution" / "run_manifest.json").write_text(
        json.dumps(
            {
                "mark": MARK,
                "finished_at": _utc(),
                "cases": [
                    {
                        "case_id": r.get("case_id"),
                        "status": r.get("status")
                        or (
                            "COMPARED"
                            if r.get("A", {}).get("status") == "ok"
                            and r.get("B", {}).get("status") == "ok"
                            else "PARTIAL_OR_FAILED"
                        ),
                        "A": (r.get("A") or {}).get("status"),
                        "B": (r.get("B") or {}).get("status"),
                        "classification": r.get("classification"),
                    }
                    for r in results
                ],
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    print("DONE", flush=True)


if __name__ == "__main__":
    main()
