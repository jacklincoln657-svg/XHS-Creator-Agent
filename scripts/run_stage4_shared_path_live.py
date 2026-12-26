# -*- coding: utf-8 -*-
"""阶段四回归：共享路径（无表达策略块）在统一基线下的 LIVE 验证。

背景
----
阶段四把验证有效的泛化写作原则并入全局唯一正文 Prompt，使**所有正文入口**
（Direct / assisted / `/content/generate` / MCP）读同一份基线。

Direct 路径已由阶段 A1 断言器验证（7/7 PASS）。本脚本补齐**共享路径**的
LIVE 证据：共享路径没有表达策略块，泛化原则必须在无策略时也成立（不得默认
亲历分享体，也不得把无策略写成无立场）。

覆盖三个语类：
  1. 中性测评（LN2）      → 期望：分析者立场，不伪装亲测
  2. 共鸣（合租）         → 期望：保留温度与共情，不被"去分享体"矫枉过正
  3. 信息整理（虚拟歌手） → 期望：整理者立场，不套个人分享体

不修改生产链路；独立 Harness；不跑 Critic。
"""

from __future__ import annotations

import hashlib
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.stdout.reconfigure(encoding="utf-8")

from app.models.schemas import ContentGenerateRequest, NoteItem, TopicGenerateRequest
from app.services.analysis_service import analyze_notes
from app.services.content_service import (
    DEFAULT_CONTENT_PROMPT_PATH,
    generate_contents,
    render_prompt,
)
from app.services.topic_service import generate_topics
from app.services.writing_ammo import build_writing_ammo
from app.services.writing_intent import compose_ammo_goal, merge_writing_context_blocks

OUT = ROOT / "data" / "debug" / "creation_core_merge_stage4" / "shared_path_live"
FREEZE = ROOT / "data" / "debug" / "direct_expression_strategy_ab_s3" / "frozen_inputs"
MARK = "LIVE_LLM_FROZEN_INPUT_SHARED_PATH"

# 共享路径典型 task_context：有创作任务与写稿要求，但**没有**表达策略块。
SHARED_TASK_TEMPLATE = "【写稿要求】\n{constraints}\n\n【本次确认的创作任务】\n研究主题：{subject}\n创作目标：{task_goal}\n内容角度：{content_angle}\n约束：选题与正文必须围绕上述研究主题与创作目标；不得超出材料与已确认创作者经历；不得为凑体裁编造亲测或亲历细节。"

CASES: List[Tuple[str, str]] = [
    ("neutral_ln2_design", "中性测评"),
    ("co_living", "共鸣"),
    ("neutral_vocaloid_release", "信息整理"),
]


def _utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def _sha_text(t: str) -> str:
    return hashlib.sha256(t.encode("utf-8")).hexdigest()


def _sha_file(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def _dump(p: Path, obj: Any) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")


def _notes_from_run(run_id: str) -> List[NoteItem]:
    """按 research_run_id 取回冻结材料，转成 NoteItem（与阶段三同一转换路径）。"""
    from app.services.direct.insights_service import items_to_note_items
    from app.services.research.run_store import load_result

    payload = load_result(run_id) or {}
    items = payload.get("items") or []
    return items_to_note_items(items, max_notes=8)


def _build_shared_context(frozen: Dict[str, Any]) -> str:
    return SHARED_TASK_TEMPLATE.format(
        constraints=frozen.get("writing_constraints") or "不要编造经历",
        subject=frozen.get("subject") or "",
        task_goal=frozen.get("task_goal") or "",
        content_angle=frozen.get("content_angle") or "",
    )


def run_case(case_file: str, genre_label: str) -> Dict[str, Any]:
    frozen = json.loads((FREEZE / f"{case_file}.json").read_text(encoding="utf-8"))
    notes = _notes_from_run(frozen["run_id"])
    audience = frozen.get("audience") or "大学生女性"
    task_goal = frozen.get("task_goal") or ""
    content_angle = frozen.get("content_angle") or ""

    analysis = analyze_notes(notes)
    ammo_goal = compose_ammo_goal(
        research_subject=frozen.get("subject") or "",
        task_goal=task_goal,
        content_angle=content_angle,
    )
    pack = build_writing_ammo(notes, audience=audience, goal=ammo_goal)
    insights = pack.prompt_block or ""

    # 共享路径真实行为：用 generate_topics 现生成选题
    topic_result = generate_topics(
        TopicGenerateRequest(
            summary=analysis.summary,
            top_keywords=analysis.top_keywords,
            top_tags=analysis.top_tags,
            title_patterns=analysis.title_patterns,
            insight_points=analysis.insight_points,
            audience=audience,
            count=1,
            audience_insights=insights,
            task_context=merge_writing_context_blocks(
                _build_shared_context(frozen), ""
            ),
        )
    )
    topic = topic_result.topics[0]

    task_context = _build_shared_context(frozen)
    # 共享路径默认 tone 来自调用方；这里显式给「真实分享」以模拟 assisted 入口默认
    tone = (frozen.get("tone") or "").strip() or "真实分享"
    req = ContentGenerateRequest(
        topic=topic.title,
        reason=topic.reason,
        audience=audience,
        tone=tone,
        count=1,
        audience_insights=insights,
        task_context=task_context,
        prompt_template_path=None,  # 全局唯一基线
    )
    actual_prompt = render_prompt(req)

    started = time.perf_counter()
    status, err, out, raw = "ok", None, {}, {}
    try:
        resp = generate_contents(req)
        raw = resp.model_dump(mode="json")
        out = (raw.get("contents") or [{}])[0]
    except Exception as e:  # pragma: no cover
        status, err = "error", f"{type(e).__name__}: {e}"
    elapsed = int((time.perf_counter() - started) * 1000)

    body = str(out.get("body") or "")
    return {
        "case_id": frozen.get("case_id") or case_file,
        "genre_label": genre_label,
        "status": status,
        "error": err,
        "elapsed_ms": elapsed,
        "template_path": DEFAULT_CONTENT_PROMPT_PATH,
        "has_strategy_block": "表达策略" in task_context,
        "tone": tone,
        "topic": topic.title,
        "topic_reason": topic.reason,
        "actual_prompt_sha256": _sha_text(actual_prompt),
        "actual_prompt": actual_prompt,
        "output": out,
        "raw_response": raw,
        "request": req.model_dump(mode="json"),
        # 自动检查项
        "auto_checks": {
            "no_strategy_block": "表达策略" not in task_context,
            "prompt_has_generalized_norms": "——泛化写作规范——" in actual_prompt,
            "prompt_has_no_exp_marker": "Direct 实验期" not in actual_prompt,
            "content_type_not_default_share": (out.get("content_type") or "") not in ("", "分享"),
        },
    }


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    runs_dir = OUT / "runs"
    runs_dir.mkdir(parents=True, exist_ok=True)

    results = []
    for case_file, label in CASES:
        print(f"[run] {case_file} ({label}) ...", flush=True)
        r = run_case(case_file, label)
        results.append(r)
        _dump(runs_dir / f"{case_file}.json", r)
        body = str(r["output"].get("body") or "")
        print(
            f"  status={r['status']} content_type={r['output'].get('content_type')!r} "
            f"body_chars={len(body)} elapsed={r['elapsed_ms']}ms"
        )
        print(f"  checks={r['auto_checks']}")

    summary = {
        "mark": MARK,
        "generated_at": _utc(),
        "global_prompt_path": DEFAULT_CONTENT_PROMPT_PATH,
        "global_prompt_sha256": _sha_file(ROOT / DEFAULT_CONTENT_PROMPT_PATH),
        "frozen_inputs_dir": str(FREEZE.relative_to(ROOT)).replace("\\", "/"),
        "cases": [
            {
                "case_id": r["case_id"],
                "genre_label": r["genre_label"],
                "status": r["status"],
                "content_type": r["output"].get("content_type"),
                "body_chars": len(str(r["output"].get("body") or "")),
                "auto_checks": r["auto_checks"],
                "prompt_sha256": r["actual_prompt_sha256"],
            }
            for r in results
        ],
        "all_ok": all(
            r["status"] == "ok" and all(r["auto_checks"].values()) for r in results
        ),
    }
    _dump(OUT / "summary.json", summary)
    print("\n== SUMMARY ==")
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
