# -*- coding: utf-8 -*-
"""
为 Direct Writer Prompt A/B r2 准备两个中性非共鸣冻结案例。

材料：REAL_CRAWL_REUSED（既有 research_runs，不伪造 NoteBundle）
流程：创建 DirectTask → 绑定 run → LIVE 机会 → 确认 → 组装 writing_ammo → 冻结输入
写稿前强制覆盖 topic/goal/angle/tone 为中性表述。
不调用生产 Writer / Critic。
"""

from __future__ import annotations

import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.services.direct import insights_service as dis
from app.services.direct import task_service as dts
from app.services.direct.task_store import load_task, save_task
from app.services.writing_ammo import build_writing_ammo
from app.services.writing_intent import merge_writing_context_blocks

OUT = ROOT / "data" / "debug" / "direct_writer_prompt_ab_r2"
MARK = "LIVE_LLM_FROZEN_INPUT_AB"

# A 组 LEGACY：来自 r1 快照（历史真实文本，非猜测）
LEGACY_SOURCE = (
    "data/debug/direct_writer_prompt_ab/prompt_snapshots/A_authenticity_block.txt"
)

CASES = [
    {
        "case_id": "neutral_ln2_design",
        "run_id": "61c4b7ee666c44449d54b8e12d1e9ba7",
        "subject": "小小梦魇2 关卡与氛围设计",
        "user_goal": "整理《小小梦魇2》关卡解谜与氛围美术的评价要点，帮助犹豫的玩家判断适不适合入手",
        "content_angle": "从关卡设计与美术氛围切入，做机制说明与适配人群判断，不要写成通关日记",
        "writing_constraints": "少用绝对吹捧词；说明适合谁、不适合谁；不要写成第一人称通关日记",
        "audience": "对黑暗童话解谜感兴趣、但不确定是否开坑的玩家",
        "tone": "测评",
        # 写稿前冻结的中性选题（覆盖机会标题中可能的分享体钩子）
        "frozen_topic": "小小梦魇2：关卡解谜与氛围设计适不适合你",
        "frozen_reason": "材料里对关卡设计、美术氛围与劝退点有具体讨论，适合做成测评向判断，而不是亲测游记。",
        "material_stance_note": (
            "材料含评测/氛围/解谜/口碑讨论，通常足以支撑「机制说明+适配判断」"
            "相对「亲历通关分享」的不同立场；若机会证据偏弱需在评价中注明。"
        ),
    },
    {
        "case_id": "neutral_vocaloid_release",
        "run_id": "3c883f89cb0a4b13841897ed127df917",
        "subject": "虚拟歌手 / 术力口近期发行整理",
        "user_goal": "把近期虚拟歌手与术力口相关发行、推荐线索整理成可扫读的信息对照",
        "content_angle": "信息整理与清单对照，突出可核对条目；不要写成入坑日记或单向安利腔",
        "writing_constraints": "不要假装听完全盘；没有材料依据的曲目/厂牌别编；避免「我入坑以来」叙事",
        "audience": "想跟进虚拟歌手发行、需要快速对照信息的听众",
        "tone": "信息整理",
        "frozen_topic": "虚拟歌手近期发行怎么快速对照：条目整理",
        "frozen_reason": "材料偏发行/清单/汇总线索，适合信息整理立场，而不是入坑亲历分享。",
        "material_stance_note": (
            "材料以发行清单与推荐汇总为主，通常足以支撑「信息整理/对照」"
            "相对「入坑分享体」；若条目过少或不可核对，评价时记材料不足边界。"
        ),
    },
]


def _utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _load_run(run_id: str) -> Dict[str, Any]:
    base = ROOT / "data" / "raw" / "research_runs" / run_id
    return {
        "status": json.loads((base / "status.json").read_text(encoding="utf-8")),
        "result": json.loads((base / "result.json").read_text(encoding="utf-8")),
        "request": json.loads((base / "request.json").read_text(encoding="utf-8"))
        if (base / "request.json").exists()
        else {},
        "path": str(base),
    }


def _pick_candidate(
    cands: List[Dict[str, Any]],
    *,
    angle_id: Optional[str] = None,
) -> tuple:
    """测试/中性样例固定选择：显式 angle_id；不是生产推荐。"""
    if not cands:
        raise RuntimeError("无可用候选")
    aid = (angle_id or "").strip()
    if aid:
        match = next(
            (c for c in cands if isinstance(c, dict) and c.get("angle_id") == aid),
            None,
        )
        if not match:
            raise RuntimeError(f"指定 angle_id 不存在: {aid}")
        return match, f"explicit_angle_id={aid}（测试固定选择，非生产推荐）"
    # 候选 id 在生成后才可知：锁定首条的 angle_id 作为本跑 harness 固定值
    first = cands[0] if isinstance(cands[0], dict) else None
    if not first or not str(first.get("angle_id") or "").strip():
        raise RuntimeError("候选缺少 angle_id，无法做测试固定选择")
    locked = str(first["angle_id"]).strip()
    return first, f"test_harness_lock_angle_id={locked}（非 is_recommended、非生产推荐）"


def _strip_auth_expr(aligned: str) -> str:
    text = (aligned or "").strip()
    if not text:
        return ""
    import re

    parts = re.split(r"\n\n(?=【)", text)
    kept = []
    for p in parts:
        p = p.strip()
        if not p:
            continue
        if p.startswith("【第一人称与经历边界】") or p.startswith("【Direct 泛化写作规范】"):
            continue
        kept.append(p)
    return "\n\n".join(kept)


def _assert_neutral(case: Dict[str, Any]) -> List[str]:
    """禁止把分享/亲历预设成任务目标；允许在否定句里写「不要写成通关日记」。"""
    import re

    banned = ("分享", "实测", "亲历", "体验游记", "真实分享", "安利分享", "通关日记")
    fields = {
        "user_goal": case["user_goal"],
        "content_angle": case["content_angle"],
        "tone": case["tone"],
        "frozen_topic": case["frozen_topic"],
    }
    bad = []
    for k, v in fields.items():
        scrubbed = re.sub(
            r"(不要|别|禁止|避免|勿|不做|而非|而不是)[^，。；;]*",
            "",
            v,
        )
        for b in banned:
            if b in scrubbed:
                bad.append(f"{k} contains '{b}'")
    return bad


def prepare_one(case: Dict[str, Any]) -> Dict[str, Any]:
    bad = _assert_neutral(case)
    if bad:
        raise RuntimeError(f"{case['case_id']} not neutral: {bad}")

    run_id = case["run_id"]
    bundle = _load_run(run_id)
    items = bundle["result"].get("items") or []
    status = (bundle["status"].get("status") or "").strip()

    task = dts.create_direct_task(
        subject=case["subject"],
        user_goal=case["user_goal"],
        content_angle=case["content_angle"],
        writing_constraints=case["writing_constraints"],
        account_id=None,
    )
    rec = load_task(task["task_id"])
    assert rec
    rec["stage"] = "results_ready"
    rec["run_id"] = run_id
    rec["result_snapshot"] = {
        "count": int(bundle["result"].get("count") or len(items)),
        "has_items": bool(items),
        "sample_titles": [
            (it.get("title") or "")[:80] for it in items[:5] if isinstance(it, dict)
        ],
        "run_status": status,
        "research_status": bundle["result"].get("research_status"),
    }
    rec["research_brief"] = {
        "status": "ready",
        "assistant_reply": "A/B r2 中性案例：复用 REAL_CRAWL research_run，跳过新采集。",
        "subject": case["subject"],
        "domain": "",
        "task_goal": case["user_goal"],
        "content_angle": case["content_angle"],
        "search_keywords": list(
            bundle["request"].get("effective_keywords")
            or bundle["request"].get("keywords")
            or []
        )[:12],
        "exclude_terms": [],
        "clarifying_question": "",
    }
    save_task(rec)

    insights = dis.prepare_direct_insights(rec["task_id"], force=True)
    cands = list(insights.get("angle_candidates") or [])
    if not cands:
        return {
            "case_id": case["case_id"],
            "status": "ERROR",
            "error": "empty_candidates",
            "task_id": rec["task_id"],
            "run_id": run_id,
        }

    selected, rule = _pick_candidate(cands)
    confirmed = dis.confirm_direct_angle(rec["task_id"], angle_id=selected["angle_id"])
    rec = load_task(rec["task_id"])
    assert rec

    # 组装 ammo / aligned（不写稿）
    from app.services.direct.insights_service import load_task_bound_items, items_to_note_items
    from app.services.direct.writer_service import build_agent_request_for_direct_task

    _run_id, raw_items, _payload = load_task_bound_items(rec)
    notes = items_to_note_items(raw_items)
    agent_req = build_agent_request_for_direct_task(
        rec,
        notes=notes,
        audience=case["audience"],
        tone=case["tone"],
        topic_count=1,
        content_count_per_topic=1,
    )
    pack = build_writing_ammo(
        notes,
        audience=case["audience"],
        goal=case["user_goal"],
    )
    insights_text = (pack.prompt_block or "").strip()
    if not insights_text:
        insights_text = json.dumps(pack.to_dict(), ensure_ascii=False)[:4000]

    aligned_raw = agent_req.aligned_intent_context or ""
    aligned_base = _strip_auth_expr(aligned_raw)
    # 确保 constraints 在 base 中
    if case["writing_constraints"] and case["writing_constraints"] not in aligned_base:
        aligned_base = merge_writing_context_blocks(
            f"【写稿要求】\n{case['writing_constraints']}",
            aligned_base,
        )

    opp = agent_req.selected_opportunity_snapshot
    opp_dump = opp.model_dump(mode="json") if opp and hasattr(opp, "model_dump") else (
        opp if isinstance(opp, dict) else None
    )

    frozen = {
        "case_id": case["case_id"],
        "mark": MARK,
        "status": "ok",
        "material_source": "REAL_CRAWL_REUSED",
        "source_run": f"data/raw/research_runs/{run_id}",
        "classification": {
            "type": "neutral_non_resonance",
            "counts_for_core_threshold": True,
            "available": True,
            "neutrality_check": {
                "topic": case["frozen_topic"],
                "goal": case["user_goal"],
                "content_angle": case["content_angle"],
                "tone": case["tone"],
                "banned_hits": _assert_neutral(case),
            },
            "material_stance_boundary": case["material_stance_note"],
        },
        "frozen_at": _utc(),
        "task_id": rec["task_id"],
        "run_id": run_id,
        "subject": case["subject"],
        "task_goal": case["user_goal"],
        "content_angle": case["content_angle"],
        "audience": case["audience"],
        "tone": case["tone"],
        "creator_experience": "",
        "writing_constraints": case["writing_constraints"],
        "aligned_legacy_raw": aligned_raw,
        "aligned_base": aligned_base,
        "opportunity_snapshot": opp_dump,
        "topic": case["frozen_topic"],
        "reason": case["frozen_reason"],
        "audience_insights": insights_text,
        "note_titles": [getattr(n, "title", "") for n in notes[:12]],
        "note_count": len(notes),
        "opportunity_auto_select": {
            "rule": rule,
            "angle_id": selected.get("angle_id"),
            "opportunity_title_raw": selected.get("title"),
            "note": "冻结 topic 使用中性覆盖，不直接采用可能带分享钩子的机会标题",
        },
        "candidates_count": len(cands),
        "research_snapshot": insights.get("research_snapshot"),
        "historical_reference_only": {
            "note": "本案例未预先跑生产 Writer；A/B Harness 现场 LIVE 生成",
        },
    }
    return frozen


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "frozen_inputs").mkdir(parents=True, exist_ok=True)
    (OUT / "neutral_prep").mkdir(parents=True, exist_ok=True)

    results = []
    for case in CASES:
        print(f"==> prepare {case['case_id']}", flush=True)
        try:
            frozen = prepare_one(case)
        except Exception as e:
            frozen = {
                "case_id": case["case_id"],
                "status": "ERROR",
                "error": f"{type(e).__name__}: {e}",
            }
            import traceback

            frozen["traceback"] = traceback.format_exc()
            print(f"  ERROR {e}", flush=True)
        path = OUT / "frozen_inputs" / f"{frozen['case_id']}.json"
        path.write_text(json.dumps(frozen, ensure_ascii=False, indent=2), encoding="utf-8")
        results.append(
            {
                "case_id": frozen.get("case_id"),
                "status": frozen.get("status"),
                "task_id": frozen.get("task_id"),
                "run_id": frozen.get("run_id"),
                "error": frozen.get("error"),
                "path": str(path.relative_to(ROOT)).replace("\\", "/"),
            }
        )
        print(f"  -> {frozen.get('status')} {path}", flush=True)

    # legacy provenance note
    legacy_path = ROOT / LEGACY_SOURCE
    legacy_text = legacy_path.read_text(encoding="utf-8")
    prov = {
        "legacy_authenticity_source_path": LEGACY_SOURCE,
        "legacy_authenticity_sha256": _sha256_text(legacy_text),
        "legacy_authenticity_text": legacy_text,
        "note": "A 组 LEGACY Authenticity 必须逐字使用此历史快照，禁止猜测重建",
        "prepared_at": _utc(),
        "cases": results,
    }
    (OUT / "neutral_prep" / "prep_manifest.json").write_text(
        json.dumps(prov, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print("DONE", json.dumps(results, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
