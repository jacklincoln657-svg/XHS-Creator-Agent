# -*- coding: utf-8 -*-
"""
阶段五 · 步骤 6-7：生成 A（旧核）与 B（新核）正文

唯一变量 = Writer Prompt。
其余全部锁定：同一 run_id 材料、同一冻结素材包、同一策略快照、
同一 confirmed_topic、同一 effective_tone、同一 task_context、同一模型参数。

A 组 = app/prompts/_archive/content_generation_prompt_old_baseline.txt（sha bc89cd29…）
B 组 = app/prompts/content_generation_prompt.txt（sha 49c98a67…，默认全局路径）

每个案例各跑 1 次，不重跑。
"""

from __future__ import annotations

import sys
import time
import traceback
from pathlib import Path
from typing import Any, Dict, List

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from stage5_common import (
    CASES,
    FROZEN_CASES,
    FROZEN_INSIGHTS,
    OLD_PROMPT_ARCHIVE_REL,
    RUNS,
    build_base_context,
    log,
    read_json,
    sha_text,
    utc_now,
    write_json,
)

from app.core.config import settings
from app.models.schemas import ContentGenerateRequest
from app.services.content_service import generate_contents, render_prompt
from app.services.direct_expression_strategy import (
    ExpressionStrategy,
    format_strategy_constraint_block,
)

# A/B 顺序交替，降低「顺序效应」对后续案例的污染
ORDER_MAP = {
    "neutral_ln2_design": ["A", "B"],
    "neutral_vocaloid_release": ["B", "A"],
    "game_recommendation": ["A", "B"],
    "travel_guide": ["B", "A"],
    "co_living": ["A", "B"],
    "workplace": ["B", "A"],
    "psych_low_phase": ["A", "B"],
    "anime_discussion": ["B", "A"],
}


def build_request(case: Dict[str, Any], insights: str, prompt_path: str) -> ContentGenerateRequest:
    """构造 A/B 完全一致的请求（除 prompt_template_path 外无任何差异）。"""
    strategy = ExpressionStrategy.model_validate(case["strategy"])
    strategy_block = format_strategy_constraint_block(strategy)
    base_ctx = build_base_context(case)
    task_context = base_ctx + "\n\n" + strategy_block
    return ContentGenerateRequest(
        topic=case["confirmed_topic"],
        reason=case["confirmed_reason"],
        audience=case["audience"],
        tone=case["effective_tone"],
        count=1,
        audience_insights=insights,
        task_context=task_context,
        prompt_template_path=prompt_path,
    )


def run_variant(case: Dict[str, Any], insights: str, variant: str, prompt_path: str) -> Dict[str, Any]:
    req = build_request(case, insights, prompt_path)
    actual_prompt = render_prompt(req)
    t0 = time.perf_counter()
    status, err, out, raw = "ok", None, {}, {}
    try:
        resp = generate_contents(req)
        raw = resp.model_dump(mode="json")
        out = (raw.get("contents") or [{}])[0]
    except Exception as e:
        status, err = "error", f"{type(e).__name__}: {e}"
        log(f"    !! {case['case_id']} {variant} 生成失败：{err}")
    return {
        "variant": variant,
        "status": status,
        "error": err,
        "elapsed_ms": int((time.perf_counter() - t0) * 1000),
        "prompt_template_path": prompt_path,
        "prompt_template_sha256": sha_text(
            __import__("pathlib").Path(
                OLD_PROMPT_ARCHIVE_REL
                if variant == "A"
                else "app/prompts/content_generation_prompt.txt"
            ).read_text(encoding="utf-8-sig").replace("\r\n", "\n")
        ),
        "tone": case["effective_tone"],
        "actual_prompt_sha256": sha_text(actual_prompt),
        "actual_prompt": actual_prompt,
        "output": out,
        "raw_response": raw,
        "request": req.model_dump(mode="json"),
        "has_strategy": True,
        "task_context_has_strategy": "【Direct 表达策略" in (req.task_context or ""),
    }


def main() -> int:
    RUNS.mkdir(parents=True, exist_ok=True)
    failures = []
    skipped = 0

    for c in CASES:
        cid = c["case_id"]
        case = read_json(FROZEN_CASES / f"{cid}.json")
        if not case.get("verified", True):
            log(f"跳过 {cid}：未验证（{case.get('unverified_reason')}）")
            continue
        insights = (FROZEN_INSIGHTS / f"{cid}.txt").read_text(encoding="utf-8")
        case_dir = RUNS / cid
        case_dir.mkdir(parents=True, exist_ok=True)

        pair: Dict[str, Any] = {}
        for variant in ORDER_MAP[cid]:
            # 续跑保护：已成功生成的正文不重跑（省调用，且保持样本一致）
            existing = case_dir / f"{variant}_response.json"
            if existing.exists():
                prev = read_json(existing)
                if prev.get("status") == "ok" and (prev.get("output") or {}).get("body"):
                    skipped += 1
                    pair[variant] = {
                        "status": "ok",
                        "error": None,
                        "elapsed_ms": prev.get("elapsed_ms"),
                        "output": prev.get("output"),
                        "prompt_sha256": prev.get("actual_prompt_sha256"),
                        "prompt_template_sha256": prev.get("prompt_template_sha256"),
                        "tone": prev.get("tone"),
                        "task_context_has_strategy": prev.get("task_context_has_strategy"),
                    }
                    log(f"  {cid:26} {variant} 已存在（跳过，不重跑）")
                    continue
            prompt_path = (
                OLD_PROMPT_ARCHIVE_REL if variant == "A" else None
            )
            out = run_variant(case, insights, variant, prompt_path)
            prompt_text = out.pop("actual_prompt", "")
            (case_dir / f"{variant}_actual_prompt.txt").write_text(
                prompt_text, encoding="utf-8"
            )
            write_json(case_dir / f"{variant}_response.json", out)
            pair[variant] = {
                "status": out.get("status"),
                "error": out.get("error"),
                "elapsed_ms": out.get("elapsed_ms"),
                "output": out.get("output"),
                "prompt_sha256": out.get("actual_prompt_sha256"),
                "prompt_template_sha256": out.get("prompt_template_sha256"),
                "tone": out.get("tone"),
                "task_context_has_strategy": out.get("task_context_has_strategy"),
            }
            log(
                f"  {cid:26} {variant} status={out.get('status'):6} "
                f"{out.get('elapsed_ms'):>6}ms body_chars={len((out.get('output') or {}).get('body') or '')}"
            )
            if out.get("status") != "ok":
                failures.append((cid, variant, out.get("error")))

        # A/B 对称性断言：除 prompt 外，请求字段必须完全一致
        a = read_json(case_dir / "A_response.json") if (case_dir / "A_response.json").exists() else None
        b = read_json(case_dir / "B_response.json") if (case_dir / "B_response.json").exists() else None
        if a and b:
            ra, rb = a.get("request") or {}, b.get("request") or {}
            diffs = []
            for k in sorted(set(ra) | set(rb)):
                if k == "prompt_template_path":
                    continue
                if ra.get(k) != rb.get(k):
                    diffs.append(k)
            same_ctx = ra.get("task_context") == rb.get("task_context")
            same_ins = ra.get("audience_insights") == rb.get("audience_insights")
            same_tone = ra.get("tone") == rb.get("tone")
            same_topic = ra.get("topic") == rb.get("topic")
            log(
                f"    对称性: ctx相同={same_ctx} insights相同={same_ins} "
                f"tone相同={same_tone} topic相同={same_topic} 其他差异={diffs or '无'}"
            )
            if not (same_ctx and same_ins and same_tone and same_topic and not diffs):
                failures.append((cid, "symmetry", diffs or "字段不一致"))
                write_json(
                    case_dir / "pair_summary.json",
                    {"case_id": cid, "symmetry_ok": False, "diff_fields": diffs},
                )
                continue
        write_json(
            case_dir / "pair_summary.json",
            {
                "case_id": cid,
                "genre_slot": case.get("genre_slot"),
                "confirmed_topic": case.get("confirmed_topic"),
                "effective_tone": case.get("effective_tone"),
                "symmetry_ok": True,
                "A": pair.get("A"),
                "B": pair.get("B"),
                "frozen_at": utc_now(),
            },
        )

    if failures:
        log(f"!! 存在失败项 → 中止：{failures}")
        return 2
    log(f"步骤 6-7 完成：16 篇正文生成成功（其中 {skipped} 篇为续跑跳过，未重复消耗调用）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
