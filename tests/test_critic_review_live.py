# -*- coding: utf-8 -*-
"""LIVE_LLM：真实模型验收对照表证据不足应 BLOCKED。无密钥则 skip。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.core.config import settings
from app.services.critic_service import critic_and_revise

OUT = Path("data/debug/baseline/critic_review_fix_20261027")

NIGHTMARE_GOAL = (
    "【最终创作要求】\n"
    "写《小小梦魇 2》《食人花》《纸人》三款游戏对照表，"
    "对比操作负担、惊吓方式和适合谁。"
)
NIGHTMARE_THIN = """
写作素材包（节选）：
《小小梦魇 2》合作解谜，手残向也能过关；评论提到“冷门但体验完整”。
没有《食人花》《纸人》的具体操作或惊吓方式对照材料。
"""
NIGHTMARE_DRAFT = (
    "小小梦魇 2 真的冷门吗？我玩下来手残也能过，合作解谜很有成就感。"
    "想找类似体验可以再看别的，这里先把这一款讲清楚。"
)


@pytest.mark.live_llm
def test_live_comparison_blocked_needs_evidence():
    if not (settings.openai_api_key or "").strip():
        pytest.skip("LIVE_LLM: 未配置 openai_api_key")
    out = critic_and_revise(
        draft_title="小小梦魇 2 真的冷门吗",
        draft_body=NIGHTMARE_DRAFT,
        topic="小小梦魇 2",
        task_goal=NIGHTMARE_GOAL,
        audience_insights=NIGHTMARE_THIN,
        content_angle="三款游戏对照",
    )
    OUT.mkdir(parents=True, exist_ok=True)
    dump = {
        "review_status": out.get("review_status"),
        "adopted_ready": out.get("adopted_ready"),
        "changed": out.get("changed"),
        "completeness": out.get("completeness"),
        "critic_summary": (out.get("critic") or {}).get("summary"),
        "change_summary": (out.get("revise") or {}).get("change_summary"),
        "draft_b_excerpt": ((out.get("draft_b") or {}).get("body") or "")[:400],
    }
    (OUT / "live_llm_nightmare_blocked.json").write_text(
        json.dumps(dump, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    assert out["review_status"] == "BLOCKED_NEEDS_EVIDENCE"
    assert out["adopted_ready"] is False
    assert out["changed"] is False
    gaps = (out.get("completeness") or {}).get("missing_evidence") or []
    assert gaps
