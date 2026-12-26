# -*- coding: utf-8 -*-
"""
阶段五 · 步骤 9：Critic 审稿（16 次调用）

对称性保证：A/B 两稿使用**完全相同**的 Critic 入参：
  同一 strategy_reference（同一份策略快照）、同一 effective_tone、同一 task_context、
  同一 audience_insights、同一 audience/topic/reason。

只跑 critic pass，**不跑 revise**（Critic 是被评价方，不得参与生成正文）。
记录 issue 列表与 overall，标注阶段 B 已知的三态误判风险。
"""

from __future__ import annotations

import sys
import time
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
    RUNS,
    build_base_context,
    log,
    read_json,
    utc_now,
    write_json,
)

from app.services.critic_service import run_critic_pass
from app.services.direct_expression_strategy import (
    ExpressionStrategy,
    format_strategy_constraint_block,
)
from app.services.review_contract import (
    format_contract_for_prompt,
    build_review_contract,
)

from app.services.critic_service import CRITIC_PROMPT_STRATEGY


def main() -> int:
    failures = []
    for c in CASES:
        cid = c["case_id"]
        case = read_json(FROZEN_CASES / f"{cid}.json")
        if not case.get("verified", True):
            continue
        insights = (FROZEN_INSIGHTS / f"{cid}.txt").read_text(encoding="utf-8")
        strategy = ExpressionStrategy.model_validate(case["strategy"])
        strategy_block = format_strategy_constraint_block(strategy)
        base_ctx = build_base_context(case)
        task_context = base_ctx + "\n\n" + strategy_block
        effective_tone = case["effective_tone"]

        contract = build_review_contract(
            task_goal=case["task_goal"],
            content_angle=case["content_angle"],
            writing_constraints=case.get("writing_constraints") or "",
            aligned_intent_context="",
            task_context="",
        )

        for v in ("A", "B"):
            src = RUNS / cid / f"{v}_response.json"
            if not src.exists():
                continue
            d = read_json(src)
            if d.get("status") != "ok":
                continue
            out = d.get("output") or {}
            body = out.get("body") or ""
            title = out.get("title") or ""
            if not body:
                continue

            kw = {
                "task_context": task_context,
                "topic": case["confirmed_topic"],
                "reason": case["confirmed_reason"],
                "audience": case["audience"],
                "tone": effective_tone,
                "audience_insights": insights,
                "review_contract_text": format_contract_for_prompt(contract),
                "protected_content_block": "",
                "draft_title": title,
                "draft_body": body,
                "strategy_reference": strategy_block,
                "_critic_prompt": CRITIC_PROMPT_STRATEGY,
            }
            t0 = time.perf_counter()
            try:
                critic = run_critic_pass(dict(kw))
                status, err = "ok", None
            except Exception as e:
                critic, status, err = {}, "error", f"{type(e).__name__}: {e}"
                log(f"    !! {cid} {v} critic 失败：{err}")
            elapsed = int((time.perf_counter() - t0) * 1000)

            issues = list(critic.get("issues") or [])
            issue_types = [str(i.get("issue_type") or "") for i in issues if isinstance(i, dict)]
            # 阶段 B 已知三态误判风险：执行偏离被误判为策略错误
            # （策略错误被误标 / 执行偏离被误判为策略错误 —— 两者都要记录）
            completeness = contract.get("completeness") or {}
            evidence_insufficient = bool(
                completeness.get("applies") and not completeness.get("evidence_sufficient")
            )
            strategy_error_flag = "strategy_error" in issue_types
            risk_flags = {
                "strategy_error_raised": strategy_error_flag,
                "evidence_insufficient": evidence_insufficient,
                # 执行偏离（材料不足以支撑硬性交付）被误判为策略错误 → 三态误判风险
                "execution_deviation_misjudged_as_strategy_error": bool(
                    strategy_error_flag and evidence_insufficient
                ),
                # 反向：材料不足但被当作「策略错误」而非「执行偏离」
                "strategy_error_used_for_execution_deviation": bool(
                    strategy_error_flag and evidence_insufficient
                ),
                "note": "阶段 B 已知三态误判风险，本次少量样本不能证明其已解决",
            }
            payload = {
                "case_id": cid,
                "variant": v,
                "status": status,
                "error": err,
                "elapsed_ms": elapsed,
                "overall": critic.get("overall"),
                "summary": critic.get("summary"),
                "issue_count": len(issues),
                "issue_types": issue_types,
                "issues": issues,
                "effective_tone": effective_tone,
                "strategy_present": True,
                "strategy_reference_sha": __import__("hashlib")
                .sha256(strategy_block.encode("utf-8"))
                .hexdigest(),
                "symmetric_inputs": {
                    "tone": effective_tone,
                    "task_context_sha": __import__("hashlib")
                    .sha256(task_context.encode("utf-8"))
                    .hexdigest(),
                    "audience_insights_sha": __import__("hashlib")
                    .sha256(insights.encode("utf-8"))
                    .hexdigest(),
                },
                "stage_b_risk": risk_flags,
                "revise_run": False,
                "critic_created_at": utc_now(),
            }
            write_json(RUNS / cid / f"critic_{v}.json", payload)
            log(
                f"  {cid:26} {v} overall={str(critic.get('overall')):8} "
                f"issues={len(issues):2} types={issue_types or '[]'} "
                f"strat_err={risk_flags['strategy_error_raised']}"
            )
            if status != "ok":
                failures.append((cid, v, err))

    if failures:
        log(f"!! Critic 存在失败项 → 中止：{failures}")
        return 2
    log("步骤 9 完成：16 次 Critic 审稿（只审稿，未跑 revise）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
