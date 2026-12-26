# -*- coding: utf-8 -*-
"""
阶段五后续 · 第 1 步诊断实验：策略语域是否影响 Writer 的元叙述泄漏

【严格约束】
  · 不修改任何生产代码、Prompt、Schema
  · 只读既有冻结产物（素材包 / 选题 / 策略 / tone）
  · 唯一变量 = 策略块中指定字段的「语域」（计划语域 → 成品语域）
  · 其余全部锁定：同一 run 材料、同一素材包、同一 topic/reason/audience、
    同一 effective_tone、同一 Writer Prompt（生产新核，未改）、同一模型参数

【三臂】
  Arm 0 基线    ：冻结策略原样（复刻阶段五 B 组条件，作为随机性对照）
  Arm 1 结构臂 ：仅改 structure 为成品语域
  Arm 2 全块臂 ：structure + reasoning.task_goal + reasoning.audience_need 全改成品语域

每臂 2 个样本（temperature=0.7，单样本不足以判定）。
"""

from __future__ import annotations

import json
import re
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
    FROZEN_CASES,
    FROZEN_INSIGHTS,
    OUT,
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

CASE_ID = "travel_guide"
SAMPLES_PER_ARM = 2
EXP_DIR = OUT / "diag1_register"

# ── 元叙述检测 ────────────────────────────────────────────────────────────
# Tier 1：显式指涉「写作行为」的元话语（强证据）
META_T1 = [
    "按这个思路", "取舍逻辑", "得把", "写出来", "不该只是标题", "这篇要",
    "本文", "接下来我们", "下面来说", "思路是", "先说明", "再说明",
    "写作思路", "怎么写", "写法", "叙述方式", "文章结构", "这样写",
]
# Tier 2：计划语域残留词（弱证据，可能正当出现在内容里）
META_T2 = ["模板", "清单", "原则", "要点", "部分", "节奏", "结构", "布局"]

# ── 成品语域改写（信息量与原字段等价，仅换语域）────────────────────────
STRUCTURE_PRODUCT = (
    "全篇按低精力人群的一趟三天行程来写：每天只安排一个主点，其余时间留给休息和回血。"
    "逐天交代清楚什么时候起床、从哪出发、路上要花多久、在景点待多久、回到住处怎么补觉、"
    "晚上还有没有力气安排轻活动。"
    "并明确写出哪些点可以不去了、去了会收获什么、为什么建议放弃。"
    "最后说明这份行程适合哪些人、哪些人不适合。"
)

TASK_GOAL_PRODUCT = (
    "给怕累又不想白来的大学生一份能直接照着走的郴州三天行程："
    "每天只安排一个主点，把起床时间、路上耗时和休息时段都摆出来，"
    "并讲清楚哪些点可以放弃、放弃的代价是什么。"
)

AUDIENCE_NEED_PRODUCT = (
    "她们需要的不是又一份塞满景点的打卡清单，"
    "而是一份体力可控、随时知道几点起、路上多久、哪个点能砍的行程安排。"
)


def build_arms(base: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """构造三臂策略。Arm0 原样；Arm1 只改 structure；Arm2 再改 task_goal/audience_need。"""
    s = base["strategy"]
    arm0 = ExpressionStrategy.model_validate(s)

    s1 = dict(s)
    s1["structure"] = STRUCTURE_PRODUCT
    arm1 = ExpressionStrategy.model_validate(s1)

    s2 = dict(s1)
    reasoning = dict(s2.get("reasoning") or {})
    reasoning["task_goal"] = TASK_GOAL_PRODUCT
    reasoning["audience_need"] = AUDIENCE_NEED_PRODUCT
    s2["reasoning"] = reasoning
    arm2 = ExpressionStrategy.model_validate(s2)

    return {
        "arm0_baseline": {
            "strategy": arm0,
            "changed_fields": [],
            "desc": "冻结策略原样（复刻阶段五 B 组条件，作为随机性对照）",
        },
        "arm1_structure": {
            "strategy": arm1,
            "changed_fields": ["structure"],
            "desc": "仅 structure 改为成品语域",
        },
        "arm2_fullblock": {
            "strategy": arm2,
            "changed_fields": ["structure", "reasoning.task_goal", "reasoning.audience_need"],
            "desc": "structure + task_goal + audience_need 全部改为成品语域",
        },
    }


def detect_meta(text: str) -> Dict[str, Any]:
    t1 = [k for k in META_T1 if k in text]
    t2 = [k for k in META_T2 if k in text]
    samples = []
    for k in t1:
        i = text.find(k)
        if i >= 0:
            samples.append(text[max(0, i - 22):i + 26].replace("\n", " "))
    return {
        "tier1_hits": t1,
        "tier1_count": len(t1),
        "tier2_hits": t2,
        "tier2_count": len(t2),
        "samples": samples[:4],
    }


def main() -> int:
    EXP_DIR.mkdir(parents=True, exist_ok=True)
    case = read_json(FROZEN_CASES / f"{CASE_ID}.json")
    insights = (FROZEN_INSIGHTS / f"{CASE_ID}.txt").read_text(encoding="utf-8")
    base_ctx = build_base_context(case)

    arms = build_arms(case)

    # ── 前置断言：确认三臂除目标字段外逐字一致 ──
    blocks = {k: format_strategy_constraint_block(v["strategy"]) for k, v in arms.items()}
    log("前置检查：策略块差异行")
    for k in ("arm1_structure", "arm2_fullblock"):
        diff = []
        la = blocks["arm0_baseline"].splitlines()
        lb = blocks[k].splitlines()
        for i in range(max(len(la), len(lb))):
            a = la[i] if i < len(la) else ""
            b = lb[i] if i < len(lb) else ""
            if a != b:
                diff.append({"line": i, "arm0": a[:110], k: b[:110]})
        log(f"  arm0 vs {k}: 差异行数={len(diff)}（预期 {1 if k=='arm1_structure' else 3}）")
        for d in diff:
            log(f"     L{d['line']}: {d['arm0'][:70]}")
            log(f"           → {d[k][:70]}")

    results: Dict[str, List[Dict[str, Any]]] = {}
    for arm_name, arm in arms.items():
        block = blocks[arm_name]
        task_context = base_ctx + "\n\n" + block
        results[arm_name] = []
        for s_idx in range(SAMPLES_PER_ARM):
            req = ContentGenerateRequest(
                topic=case["confirmed_topic"],
                reason=case["confirmed_reason"],
                audience=case["audience"],
                tone=case["effective_tone"],
                count=1,
                audience_insights=insights,
                task_context=task_context,
                prompt_template_path=None,  # 生产新核，未修改
            )
            actual_prompt = render_prompt(req)
            t0 = time.perf_counter()
            status, err, out = "ok", None, {}
            try:
                resp = generate_contents(req)
                raw = resp.model_dump(mode="json")
                out = (raw.get("contents") or [{}])[0]
            except Exception as e:
                status, err = "error", f"{type(e).__name__}: {e}"
            elapsed = int((time.perf_counter() - t0) * 1000)

            body = out.get("body") or ""
            det = detect_meta(body)
            rec = {
                "arm": arm_name,
                "sample": s_idx + 1,
                "status": status,
                "error": err,
                "elapsed_ms": elapsed,
                "title": out.get("title") or "",
                "body": body,
                "body_chars": len(body),
                "content_type": out.get("content_type") or "",
                "meta": det,
                "prompt_sha256": sha_text(actual_prompt),
                "strategy_block_sha256": sha_text(block),
                "strategy_block": block,
                "request": req.model_dump(mode="json"),
            }
            results[arm_name].append(rec)
            (EXP_DIR / f"{arm_name}_s{s_idx + 1}_prompt.txt").write_text(
                actual_prompt, encoding="utf-8"
            )
            log(
                f"  {arm_name:18} s{s_idx + 1} status={status} "
                f"chars={len(body):3} T1={det['tier1_count']}({det['tier1_hits']}) "
                f"T2={det['tier2_count']} {elapsed}ms"
            )
            if status != "ok":
                log(f"    !! {err}")

    # ── 汇总 ──
    summary = {
        "case_id": CASE_ID,
        "topic": case["confirmed_topic"],
        "effective_tone": case["effective_tone"],
        "model": settings.openai_model,
        "temperature": settings.openai_temperature,
        "samples_per_arm": SAMPLES_PER_ARM,
        "arms": {},
        "created_at": utc_now(),
    }
    log("")
    log("=" * 92)
    log("诊断汇总（Tier1 = 显式元叙述，强证据）")
    log("=" * 92)
    for arm_name, arm in arms.items():
        recs = results[arm_name]
        t1_all = [r["meta"]["tier1_count"] for r in recs]
        t2_all = [r["meta"]["tier2_count"] for r in recs]
        any_t1 = sum(1 for x in t1_all if x > 0)
        summary["arms"][arm_name] = {
            "desc": arm["desc"],
            "changed_fields": arm["changed_fields"],
            "strategy_block_sha256": sha_text(blocks[arm_name]),
            "samples": len(recs),
            "tier1_per_sample": t1_all,
            "tier2_per_sample": t2_all,
            "samples_with_meta": any_t1,
            "bodies": [r["body"] for r in recs],
            "titles": [r["title"] for r in recs],
            "content_types": [r["content_type"] for r in recs],
        }
        log(
            f"  {arm_name:18} 改动={arm['changed_fields'] or '无'}  "
            f"T1/样本={t1_all}  T2/样本={t2_all}  含元叙述样本={any_t1}/{len(recs)}"
        )

    # 与阶段五 B 组对照
    s5b = read_json(OUT / "runs" / CASE_ID / "B_response.json")
    s5_body = (s5b.get("output") or {}).get("body") or ""
    s5_det = detect_meta(s5_body)
    summary["stage5_B_reference"] = {
        "body": s5_body,
        "meta": s5_det,
        "note": "阶段五 B 组（同一 Prompt、同一冻结策略）；因 temperature=0.7 属不同采样，仅作参照",
    }
    log("")
    log(f"参照：阶段五 B 组  T1={s5_det['tier1_count']}({s5_det['tier1_hits']})  T2={s5_det['tier2_count']}")

    write_json(EXP_DIR / "results.json", summary)
    write_json(EXP_DIR / "strategy_blocks.json", blocks)
    log("")
    log(f"结果已落盘：{EXP_DIR}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
