"""一次性实验脚本：CreatorReference 增量创作价值 A/B 对照。

不修改任何生产代码 / API / Prompt 模板。
A 组 = 现有 Writer 流程（无参考档案）
B 组 = 同一流程 + 参考档案创作指导块（仅多这一块，其余逐字一致）

输入：
  data/raw/direct_tasks/dt_a3c8cdb5692842ee9760b3a5.json  （《百年孤独》任务）
  data/raw/_exp_creator_ref/profile.json                        （巳柊参考档案）
输出：
  data/raw/_exp_creator_ref/ab_result.json
  data/raw/_exp_creator_ref/prompt_A.txt / prompt_B.txt
"""

from __future__ import annotations

import json
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from app.models.expression_strategy import ExpressionStrategy
from app.models.schemas import ContentGenerateRequest
from app.services.content_service import generate_contents, render_prompt
from app.services.direct_expression_strategy import format_strategy_constraint_block
from app.services.writing_intent import (
    confirmed_direction_text,
    format_task_context,
    merge_writing_context_blocks,
)

BASE = pathlib.Path("data/raw/_exp_creator_ref")
TASK_FILE = pathlib.Path("data/raw/direct_tasks/dt_a3c8cdb5692842ee9760b3a5.json")
PROFILE_FILE = BASE / "profile.json"


def build_reference_block(profile: dict) -> str:
    """把参考档案的创作指导层转成 Writer 可读的指导块。

    只取 tone_and_style / narrative_patterns / anti_copy 三层（创作指导）。
    不取 research_lens / retrieval_preferences（那是检索用的，与写稿无关）。
    不含参考博主原文、标题或独特表达 —— 只含方法论层面的抽象描述。
    """
    ts = profile.get("tone_and_style") or {}
    np_ = profile.get("narrative_patterns") or {}
    ac = profile.get("anti_copy") or {}

    def lst(v) -> str:
        if isinstance(v, list):
            return "\n".join(f"    - {x}" for x in v if str(x).strip())
        return f"    - {v}" if str(v or "").strip() else ""

    lines = [
        "【参考档案创作指导（辅助参考，非强制约束）】",
        "以下是从一位**同类领域外部创作者**（历史/文学/读书书评方向）的公开作品提炼出的创作方法论。",
        "它只提供**方法层面**的参考：如何组织论证、如何控制语气、如何展开论述。",
        "",
        "⚠️ 使用边界（务必遵守）：",
        "  1. 本块**不得覆盖**上方账号定位、写稿要求、已确认选题与表达策略块；那些优先级更高。",
        "  2. 只能借鉴**写法与组织方法**，不得模仿该创作者的具体选题、书目、结论、措辞或口头表达。",
        "  3. 不得把该创作者的身份、经历、立场写进本篇正文。",
        "  4. 若本块与上方账号定位或写作要求冲突，一律以上方为准。",
        "",
        "▸ 语气与表达特点（参考）",
    ]
    for key, label in (
        ("tone", "语气"),
        ("density", "信息密度"),
        ("emotional_pace", "情绪节奏"),
    ):
        if str(ts.get(key) or "").strip():
            lines.append(f"  - {label}：{ts[key]}")
    if ts.get("traits"):
        lines.append("  - 可辨识的表达特点：")
        lines.append(lst(ts["traits"]))
    if ts.get("taboos"):
        lines.append("  - 该创作者规避的写法：")
        lines.append(lst(ts["taboos"]))

    lines.append("")
    lines.append("▸ 叙事组织方法（参考）")
    for key, label in (
        ("organization", "常见结构"),
        ("argument_flow", "论证推进"),
        ("information_order", "信息顺序"),
    ):
        v = str(np_.get(key) or "").strip()
        if v:
            v = v[len(label) + 1:].strip() if v.startswith(label + "：") else v
            lines.append(f"  - {label}：{v}")
    if np_.get("reusable_structures"):
        lines.append("  - 可复用的结构模板：")
        lines.append(lst(np_["reusable_structures"]))

    lines.append("")
    lines.append("▸ 反仿写约束（必须遵守）")
    lines.append("  - 可借鉴：")
    lines.append(lst(ac.get("may_reuse") or []))
    lines.append("  - 不可照搬：")
    lines.append(lst(ac.get("must_not_copy") or []))

    return "\n".join(lines)


def main() -> int:
    dry_run = "--dry-run" in sys.argv
    task = json.loads(TASK_FILE.read_text(encoding="utf-8"))
    profile = json.loads(PROFILE_FILE.read_text(encoding="utf-8"))
    trace = task["writer_input_trace"]
    angle = task["angle_snapshot"]
    brief = task.get("research_brief") or {}

    # ── 与生产一致的输入（全部来自既有落盘数据，不重新生成）──
    subject = task.get("subject") or ""
    task_goal = brief.get("task_goal") or ""
    creation_goal = brief.get("creation_goal") or ""
    content_angle = task.get("content_angle") or angle.get("angle") or ""
    writing_constraints = task.get("writing_constraints") or ""
    research_request = brief.get("research_request") or ""
    audience = trace.get("audience") or ""
    tone = trace.get("tone") or ""
    insights = task["writer_result"].get("audience_insights") or ""
    aligned_intent = trace.get("aligned_intent_context") or ""
    topic_title = angle.get("title") or ""
    topic_reason = angle.get("angle") or ""

    # 表达策略：复用既有落盘的结构决策（不再调用 LLM 重算，保证 A/B 唯一变量）
    strategy = trace.get("expression_strategy") or {}
    strategy_raw = strategy.get("raw_response") or ""
    strategy_obj = json.loads(strategy_raw) if strategy_raw else {}

    print("topic:", topic_title)
    print("strategy keys:", list(strategy_obj.keys())[:6])

    # ── 组装 task_context（与 direct_writer_service 同一路径）──
    intent_block = format_task_context(
        research_subject=subject,
        task_goal=task_goal,
        content_angle=content_angle,
        creation_goal=creation_goal,
        research_request=research_request,
        writing_constraints=writing_constraints,
        inferred_execution_goal="",
    )
    if aligned_intent:
        intent_block = merge_writing_context_blocks(aligned_intent, intent_block)

    from app.services.direct_expression_strategy import ExpressionStrategy as _ES

    es = _ES(**strategy_obj)
    strategy_block = format_strategy_constraint_block(
        es,
        has_creator_experience=False,
        allow_fictional_experience=False,
    )
    base_task_context = merge_writing_context_blocks(intent_block, strategy_block)

    # ── A / B 唯一差异 ──
    ref_block = build_reference_block(profile)
    ctx_a = base_task_context
    ctx_b = merge_writing_context_blocks(base_task_context, ref_block)

    common = dict(
        topic=topic_title,
        reason=topic_reason,
        audience=audience,
        tone=tone or "由表达策略与任务决定",
        count=1,
        audience_insights=insights,
    )
    req_a = ContentGenerateRequest(task_context=ctx_a, **common)
    req_b = ContentGenerateRequest(task_context=ctx_b, **common)

    print("=== A 组（无参考档案） ===")
    pa = render_prompt(req_a)
    (BASE / "prompt_A.txt").write_text(pa, encoding="utf-8")
    print("--- 注入块清单 A ---")
    print(pa.split("Human:")[-1][:0] or "", end="")
    print("prompt_A chars:", len(pa))
    if dry_run:
        print("--- REF BLOCK PREVIEW ---")
        print(ref_block)
        print("--- DRY RUN: 未调用 LLM ---")
        return 0
    res_a = generate_contents(req_a)
    print("A title:", (res_a.contents[0].title if res_a.contents else "")[:60])

    print("=== B 组（含参考档案） ===")
    pb = render_prompt(req_b)
    (BASE / "prompt_B.txt").write_text(pb, encoding="utf-8")
    print("prompt_B chars:", len(pb))
    res_b = generate_contents(req_b)
    print("B title:", (res_b.contents[0].title if res_b.contents else "")[:60])

    def dump(res):
        c = res.contents[0] if res.contents else None
        if not c:
            return {}
        return {
            "title": c.title,
            "body": c.body,
            "hashtags": list(c.hashtags or []),
            "cta": c.cta,
            "image_suggestion": c.image_suggestion,
            "content_type": c.content_type,
        }

    out = {
        "task_file": str(TASK_FILE),
        "topic": topic_title,
        "profile_id": profile.get("profile_id"),
        "profile_name": profile.get("profile_name"),
        "prompt_chars_A": len(pa),
        "prompt_chars_B": len(pb),
        "A": dump(res_a),
        "B": dump(res_b),
    }
    (BASE / "ab_result.json").write_text(
        json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8"
    )
    print("SAVED ->", BASE / "ab_result.json")
    return 0


if __name__ == "__main__":
    sys.exit(main())
