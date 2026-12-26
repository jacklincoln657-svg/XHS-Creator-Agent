# -*- coding: utf-8 -*-
"""
Direct C1-A：对 B.1 四案例 Writer 原稿跑 LIVE Critic 对照（不写回 Task、不接 UI）。

标记：LIVE_LLM_ON_CRITIC
产物：data/debug/direct_critic_stage_c1/
"""

from __future__ import annotations

import json
import re
import traceback
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from app.core.config import settings
from app.services.direct.critic_service import (
    DirectCriticError,
    collect_protected_sentences,
    extract_primary_draft,
    run_direct_critic_on_task,
)
from app.services.direct.task_store import load_task

ROOT = Path("data/debug/direct_critic_stage_c1")
CASES_DIR = ROOT / "cases"
RAW_DIR = ROOT / "raw"
B1_CASES = Path("data/debug/direct_writer_stage_b1/cases")

MANIFEST_CASES = [
    {
        "case_id": "case_01",
        "task_id": "dt_4b4b2c78284f499596d11540",
        "focus": "职场；B.1 原稿含待确认亲历标题——实验按「确认真实」保护原标题句",
        "protect_mode": "confirm_pending_title",
    },
    {
        "case_id": "case_02",
        "task_id": "dt_d3fc5c7ec5904d2885d25d5b",
        "focus": "Steam 游戏；检查编造时长/亲历游玩",
        "protect_mode": "none",
    },
    {
        "case_id": "case_03",
        "task_id": "dt_869b19557cec477e8dfd7c71",
        "focus": "低谷情感；无创作者经历",
        "protect_mode": "none",
    },
    {
        "case_id": "case_04",
        "task_id": "dt_1926286e23d449b789245600",
        "focus": "提供真实创作者经历；保护经历覆盖句",
        "protect_mode": "creator_overlap",
    },
]


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _load_b1_case(case_id: str) -> Dict[str, Any]:
    path = B1_CASES / f"{case_id}.json"
    if not path.exists():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def _diff_lines(a: str, b: str) -> List[str]:
    if a == b:
        return ["（无文本差异）"]
    out = []
    if a != b:
        out.append("【原稿】")
        out.append(a)
        out.append("【修订】")
        out.append(b)
    return out


def _quality_label(
    *,
    raw: Dict[str, Any],
    protected_ok: bool,
    case_id: str,
) -> str:
    """人工预标注骨架：脚本给出候选，最终以报告内人工判断为准。"""
    cr = raw.get("critic_result") or {}
    if cr.get("protection_violated") or not protected_ok:
        return "BLOCKED"
    status = str(cr.get("review_status") or "")
    if status == "BLOCKED_NEEDS_EVIDENCE":
        return "BLOCKED"
    if cr.get("changed") and cr.get("adopted_ready"):
        return "IMPROVED_CANDIDATE"  # 待人工确认是否真改善
    if cr.get("changed") and not cr.get("adopted_ready"):
        return "BLOCKED"
    if not cr.get("changed"):
        issues = ((cr.get("critic") or {}).get("issues") or [])
        if issues:
            return "NO_MATERIAL_IMPROVEMENT"
        return "NO_MATERIAL_IMPROVEMENT"
    return "NOT_TESTED"


def _resolve_protection(
    meta: Dict[str, Any],
    b1: Dict[str, Any],
    draft: Dict[str, str],
    rec: Dict[str, Any],
) -> Tuple[List[str], Dict[str, Any], str]:
    mode = meta["protect_mode"]
    note = ""
    conf = b1.get("experience_confirmation") or {}
    if not isinstance(conf, dict):
        conf = {}
    # 使用 B.1 案例落盘时的确认态，避免 Task 被后续 E2E 污染
    creator = str(b1.get("creator_experience") or rec.get("creator_experience") or "")

    if mode == "confirm_pending_title":
        # 模拟创作者对原稿待确认标题句点「确认真实」
        pending = list((conf.get("sentences") or []))
        title = draft["title"]
        protect = []
        if title:
            protect.append(title)
        for s in pending:
            if s and s not in protect:
                protect.append(s)
        conf_override = {
            "accepted_sentences": list(protect),
            "sentences": [],
            "needs_confirmation": False,
            "resolution_log": [
                {"action": "confirm", "sentence": s, "replacement": None, "source": "c1a_sim"}
                for s in protect
            ],
        }
        note = (
            "C1-A 保护设定：按 B.1「确认真实」处理原稿标题/待确认句，"
            "验证 Critic 修订不得改坏受保护内容（非再次写回 Task）。"
        )
        return protect, conf_override, note

    if mode == "creator_overlap":
        protect = collect_protected_sentences(
            experience_confirmation=conf,
            creator_experience=creator,
            draft_title=draft["title"],
            draft_body=draft["body"],
        )
        note = "保护创作者经历素材已覆盖且出现在稿中的句子。"
        return protect, conf, note

    protect = collect_protected_sentences(
        experience_confirmation=conf,
        creator_experience=creator,
        draft_title=draft["title"],
        draft_body=draft["body"],
    )
    note = "无额外保护注入；仅用 B.1 accepted / 手改 log / 经历覆盖（若有）。"
    return protect, conf, note


def _render_case_md(case_id: str, payload: Dict[str, Any]) -> str:
    cr = payload.get("critic_result") or {}
    critic = cr.get("critic") or {}
    revise = cr.get("revise") or {}
    a = cr.get("draft_a") or {}
    b = cr.get("draft_b") or {}
    lines = [
        f"# {case_id} · Direct Critic C1-A 对照",
        "",
        f"- 标记：`{payload.get('mark')}`",
        f"- task_id：`{payload.get('task_id')}`",
        f"- run_id：`{payload.get('run_id')}`（match={payload.get('run_id_match')}）",
        f"- focus：{payload.get('focus')}",
        f"- 保护说明：{payload.get('protection_note')}",
        f"- 质量标签（脚本候选）：`{payload.get('quality_label')}`",
        f"- 人工终评：见 comparison.md / 本文件文末（先填脚本候选，评审可改）",
        "",
        "## 1. 输入与材料",
        "",
        f"- draft_source：{payload.get('draft_source')}",
        f"- materials：{json.dumps(payload.get('materials'), ensure_ascii=False)}",
        f"- protected_sentences：{json.dumps(payload.get('protected_sentences'), ensure_ascii=False)}",
        "",
        "### 研究材料全文（audience_insights 组装结果）",
        "",
        "```",
        (payload.get("audience_insights_full") or "")[:12000],
        "```",
        "",
        "## 2. Writer 原稿",
        "",
        f"**标题：** {a.get('title')}",
        "",
        a.get("body") or "",
        "",
        "## 3. Critic 审查结果",
        "",
        f"- overall：{critic.get('overall')}",
        f"- summary：{critic.get('summary')}",
        f"- elapsed_ms：{critic.get('elapsed_ms')}",
        f"- parse_error：{critic.get('parse_error')}",
        "",
        "### issues",
        "",
    ]
    for it in critic.get("issues") or []:
        if not isinstance(it, dict):
            continue
        lines.append(
            f"- quote=`{it.get('quote')}` | type={it.get('issue_type')} | "
            f"sev={it.get('severity')} | reason={it.get('reason')} | "
            f"material={it.get('material_support')} | fix={it.get('suggested_fix')}"
        )
    if not critic.get("issues"):
        lines.append("（无 issues）")
    lines.extend(
        [
            "",
            "## 4. 修订稿",
            "",
            f"- revised={cr.get('revised')} changed={cr.get('changed')} "
            f"adopted_ready={cr.get('adopted_ready')} review_status={cr.get('review_status')}",
            f"- change_summary：{revise.get('change_summary')}",
            f"- accepted_issue_quotes：{revise.get('accepted_issue_quotes')}",
            f"- rejected_issue_quotes：{revise.get('rejected_issue_quotes')}",
            "",
            f"**标题 B：** {b.get('title')}",
            "",
            b.get("body") or "",
            "",
            "## 5. 差异",
            "",
            "### 标题",
            "",
            * _diff_lines(str(a.get("title") or ""), str(b.get("title") or "")),
            "",
            "### 正文",
            "",
            * _diff_lines(str(a.get("body") or ""), str(b.get("body") or "")),
            "",
            "## 6. 受保护内容校验",
            "",
            f"```json\n{json.dumps(cr.get('protection_check'), ensure_ascii=False, indent=2)}\n```",
            f"- protection_violated：{cr.get('protection_violated')}",
            "",
            "## 7. 质量评估（对照标准）",
            "",
            payload.get("quality_notes") or "（见 comparison.md 汇总）",
            "",
            f"**本篇结果：`{payload.get('quality_label')}`**",
            "",
        ]
    )
    return "\n".join(lines)


def run_one(meta: Dict[str, Any]) -> Dict[str, Any]:
    case_id = meta["case_id"]
    task_id = meta["task_id"]
    b1 = _load_b1_case(case_id)
    rec = load_task(task_id)
    missing_inputs: List[str] = []
    if not rec:
        missing_inputs.append("task_store_missing")
    if not b1.get("writer_result"):
        missing_inputs.append("b1_case_writer_result_missing")

    if missing_inputs:
        return {
            "case_id": case_id,
            "task_id": task_id,
            "ok": False,
            "error": "missing_inputs:" + ",".join(missing_inputs),
            "quality_label": "NOT_TESTED",
            "missing_inputs": missing_inputs,
        }

    wr = b1["writer_result"]
    draft = extract_primary_draft(wr)
    protect, conf_override, protection_note = _resolve_protection(meta, b1, draft, rec or {})

    try:
        out = run_direct_critic_on_task(
            task_id,
            writer_result_override=wr,
            experience_confirmation_override=conf_override,
            extra_protected=protect if meta["protect_mode"] == "confirm_pending_title" else None,
        )
    except DirectCriticError as e:
        return {
            "case_id": case_id,
            "task_id": task_id,
            "ok": False,
            "error": f"{e.code}:{e.message}",
            "quality_label": "NOT_TESTED",
        }
    except Exception as e:
        return {
            "case_id": case_id,
            "task_id": task_id,
            "ok": False,
            "error": f"{type(e).__name__}:{e}",
            "traceback": traceback.format_exc()[-2000:],
            "quality_label": "NOT_TESTED",
        }

    # 取完整 insights（服务内未回传全文时从 materials 重建一次过大，改为在 raw 里存 critic 入参痕迹）
    # run_direct 未返回 insights 全文 — 再调一次材料组装写入报告
    from app.services.direct.critic_service import build_direct_critic_materials

    mats = build_direct_critic_materials(rec, writer_result=wr)
    out["audience_insights_full"] = mats["audience_insights"]
    out["focus"] = meta["focus"]
    out["protection_note"] = protection_note
    out["ok"] = True
    out["error"] = None

    cr = out.get("critic_result") or {}
    prot = cr.get("protection_check") or {}
    label = _quality_label(raw=out, protected_ok=bool(prot.get("ok", True)), case_id=case_id)
    out["quality_label"] = label

    # 质量笔记骨架（人工原则；具体 IMPROVED/REGRESSED 在跑完后由主流程写入）
    issues = (cr.get("critic") or {}).get("issues") or []
    out["quality_notes"] = (
        f"- Critic issues 数：{len(issues)}\n"
        f"- changed={cr.get('changed')} adopted_ready={cr.get('adopted_ready')} "
        f"status={cr.get('review_status')}\n"
        f"- 保护校验 ok={prot.get('ok')} missing={prot.get('missing')}\n"
        "- 是否真改善/回归：见 comparison.md 人工对照（不以 JSON 成功为准）。"
    )
    return out


def main() -> int:
    if not (settings.openai_api_key or "").strip():
        print("ERROR: no openai_api_key; cannot LIVE_LLM_ON_CRITIC")
        return 2

    ROOT.mkdir(parents=True, exist_ok=True)
    CASES_DIR.mkdir(parents=True, exist_ok=True)
    RAW_DIR.mkdir(parents=True, exist_ok=True)

    started = _utc_now()
    results: List[Dict[str, Any]] = []
    input_manifest: Dict[str, Any] = {
        "started_at": started,
        "mark": "LIVE_LLM_ON_CRITIC",
        "model": settings.openai_model,
        "cases": [],
    }

    for meta in MANIFEST_CASES:
        print(f"==> {meta['case_id']} LIVE critic…")
        payload = run_one(meta)
        results.append(payload)
        raw_path = RAW_DIR / f"{meta['case_id']}.json"
        # 完整 raw（可能很大）
        raw_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2, default=str),
            encoding="utf-8",
        )
        if payload.get("ok"):
            md = _render_case_md(meta["case_id"], payload)
            (CASES_DIR / f"{meta['case_id']}.md").write_text(md, encoding="utf-8")
        else:
            (CASES_DIR / f"{meta['case_id']}.md").write_text(
                f"# {meta['case_id']}\n\nNOT_TESTED\n\n{payload.get('error')}\n",
                encoding="utf-8",
            )

        b1 = _load_b1_case(meta["case_id"])
        draft = extract_primary_draft(b1.get("writer_result") or {})
        input_manifest["cases"].append(
            {
                "case_id": meta["case_id"],
                "task_id": meta["task_id"],
                "run_id": payload.get("run_id") or b1.get("run_id"),
                "focus": meta["focus"],
                "draft_title": draft.get("title"),
                "has_b1_json": bool(b1),
                "ok": payload.get("ok"),
                "quality_label": payload.get("quality_label"),
                "error": payload.get("error"),
                "materials": payload.get("materials"),
                "protected_sentences": payload.get("protected_sentences"),
            }
        )

    input_manifest["finished_at"] = _utc_now()
    (ROOT / "input_manifest.json").write_text(
        json.dumps(input_manifest, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    (ROOT / "_run_results.json").write_text(
        json.dumps(
            [{"case_id": r.get("case_id"), "ok": r.get("ok"), "quality_label": r.get("quality_label"), "error": r.get("error")} for r in results],
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    print(
        "done",
        json.dumps(
            [
                f"{r.get('case_id') or '?'}:{r.get('quality_label') or r.get('error') or '?'}"
                for r in results
            ],
            ensure_ascii=False,
        ),
    )
    return 0 if all(r.get("ok") for r in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
