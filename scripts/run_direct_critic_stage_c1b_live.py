# -*- coding: utf-8 -*-
"""
C1-B LIVE：Case02 亲历暗示 Prompt 对照 + Case04 保护面收紧。
标记：LIVE_LLM_ON_CRITIC
产物：data/debug/direct_critic_stage_c1b/live/
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict

from app.services.direct.critic_service import (
    collect_protected_sentences,
    extract_primary_draft,
    run_direct_critic_on_task,
)
from app.services.direct.task_store import load_task

ROOT = Path("data/debug/direct_critic_stage_c1b")
LIVE = ROOT / "live"
LIVE.mkdir(parents=True, exist_ok=True)


def _utc() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _dump(name: str, obj: Any) -> None:
    path = LIVE / name
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")
    print("wrote", path)


def run_case02() -> Dict[str, Any]:
    tid = "dt_d3fc5c7ec5904d2885d25d5b"
    out = run_direct_critic_on_task(tid, persist=False)
    cr = out.get("critic_result") or {}
    a = cr.get("draft_a") or {}
    b = cr.get("draft_b") or {}
    title_a = str(a.get("title") or "")
    title_b = str(b.get("title") or "")
    body_b = str(b.get("body") or "")
    experiential_phrases = ["让我边", "让我玩得", "让我玩"]
    title_has_impl = any(p in title_b for p in experiential_phrases)
    keeps_opinion = any(x in body_b for x in ("我推荐", "我觉得", "吸引我"))
    summary = {
        "mark": "LIVE_LLM_ON_CRITIC",
        "case_id": "case_02",
        "task_id": tid,
        "run_id": out.get("run_id"),
        "run_id_match": out.get("run_id_match"),
        "changed": cr.get("changed"),
        "adopted_ready": cr.get("adopted_ready"),
        "review_status": cr.get("review_status"),
        "title_a": title_a,
        "title_b": title_b,
        "title_still_has_experiential_implication": title_has_impl,
        "body_keeps_opinion_phrasing": keeps_opinion,
        "issues": (cr.get("critic") or {}).get("issues"),
        "change_summary": (cr.get("revise") or {}).get("change_summary"),
        "at": _utc(),
    }
    _dump("case_02_live.json", {"summary": summary, "raw": out})
    md = [
        "# case_02 LIVE（C1-B Prompt 微调对照）",
        "",
        f"- 标记：`LIVE_LLM_ON_CRITIC`",
        f"- task_id：`{tid}`",
        f"- changed={cr.get('changed')} adopted_ready={cr.get('adopted_ready')}",
        f"- 标题仍含「让我边/让我玩」暗示：{title_has_impl}",
        f"- 正文保留观点口吻（我推荐/我觉得/吸引我）：{keeps_opinion}",
        "",
        "## 标题 A → B",
        "",
        f"- A：{title_a}",
        f"- B：{title_b}",
        "",
        "## 修订说明",
        "",
        str((cr.get("revise") or {}).get("change_summary") or "（无）"),
        "",
        "## 正文 B",
        "",
        "```",
        body_b,
        "```",
        "",
    ]
    (LIVE / "case_02_live.md").write_text("\n".join(md), encoding="utf-8")
    return summary


def run_case04_protect() -> Dict[str, Any]:
    tid = "dt_1926286e23d449b789245600"
    rec = load_task(tid)
    assert rec, "case_04 task missing"
    draft = extract_primary_draft(rec.get("writer_result"))
    protected = collect_protected_sentences(
        experience_confirmation=rec.get("experience_confirmation") or {},
        creator_experience=str(rec.get("creator_experience") or ""),
        draft_title=draft["title"],
        draft_body=draft["body"],
    )
    body = draft["body"]
    summary = {
        "mark": "UNIT+DISK",
        "case_id": "case_04_protect_tighten",
        "task_id": tid,
        "protected_count": len(protected),
        "protected_sentences": protected,
        "body_chars": len(body or ""),
        "whole_body_protected": body in protected if body else False,
        "any_over_160": any(len(s) > 160 for s in protected),
        "any_double_newline": any("\n\n" in s for s in protected),
        "at": _utc(),
    }
    _dump("case_04_protect.json", summary)
    return summary


def main() -> None:
    p4 = run_case04_protect()
    print("case04 protect:", p4["protected_count"], "whole_body=", p4["whole_body_protected"])
    s2 = run_case02()
    print(
        "case02:",
        "changed=",
        s2.get("changed"),
        "title_impl=",
        s2.get("title_still_has_experiential_implication"),
    )


if __name__ == "__main__":
    main()
