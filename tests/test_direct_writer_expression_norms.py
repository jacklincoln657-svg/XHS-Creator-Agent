# -*- coding: utf-8 -*-
"""Direct 泛化表达规范：仅注入 Direct Writer，不影响 assisted / B.1 检测逻辑。"""

from __future__ import annotations

from app.models.schemas import NoteItem
from app.services.direct.writer_service import build_agent_request_for_direct_task
from app.services.experience_confirmation import (
    DIRECT_AUTHENTICITY_BLOCK,
    DIRECT_EXPRESSION_NORMS_BLOCK,
)


def _confirmed_rec(**overrides):
    base = {
        "subject": "Steam 冷门游戏",
        "user_goal": "讲清为什么值得玩",
        "content_angle": "单款深讲机制",
        "writing_constraints": "少用绝对词；说明适合谁",
        "creator_experience": "",
        "account_id": None,
        "research_brief": {
            "subject": "Steam 冷门游戏",
            "task_goal": "讲清为什么值得玩",
            "content_angle": "单款深讲机制",
        },
        "angle_snapshot": {
            "title": "冷门环游替代",
            "angle": "机制反差",
            "why": "评论详述路线与生命值",
            "caution": "单条评论",
            "writer_opportunity_block": "【用户选中的内容机会】\n机会：冷门环游",
            "opportunity": {
                "index": 0,
                "title": "冷门环游替代",
                "audience_need": "想找冷门漫游",
                "novelty": "机制深讲",
                "limitations": "单条评论",
                "claim_type": "interpretation",
                "evidence_strength": "medium",
                "evidence": [
                    {
                        "note_id": "n1",
                        "note_title": "旅游感游戏",
                        "kind": "comment",
                        "text": "推荐 80days，要算钱保命，仅英文",
                    }
                ],
            },
        },
    }
    base.update(overrides)
    return base


def test_direct_request_keeps_authenticity_moves_expression_to_global_prompt():
    from pathlib import Path

    notes = [
        NoteItem(
            title="旅游感游戏",
            content="清单帖正文" * 20,
            likes=10,
            url="https://www.xiaohongshu.com/explore/aaaaaaaaaaaaaaaa",
        )
    ]
    req = build_agent_request_for_direct_task(
        _confirmed_rec(),
        notes=notes,
        audience="大学生女性",
        tone="种草推荐",
    )
    ctx = req.aligned_intent_context or ""
    assert "【写稿要求】" in ctx
    assert DIRECT_AUTHENTICITY_BLOCK in ctx
    assert "允许并鼓励：第一人称" not in ctx
    assert "不默认写成亲历分享" in ctx
    # Expression Norms 已并入全局唯一 Writer Prompt，不再注入 aligned
    assert DIRECT_EXPRESSION_NORMS_BLOCK not in ctx
    # Direct 不再指定第二份 Prompt，走全局默认
    assert req.prompt_template_path is None
    global_prompt = Path("app/prompts/content_generation_prompt.txt").read_text(
        encoding="utf-8"
    )
    assert "不预设文章体裁" in global_prompt
    assert "——泛化写作规范——" in global_prompt


def test_expression_norms_not_exported_as_b1_detector_api():
    """B.1 检测逻辑文件仍导出块常量，但块文案变更不得改动检测函数行为契约。"""
    from app.services.experience_confirmation import (
        build_experience_confirmation,
        extract_unverified_experience_sentences,
    )

    body = "我觉得这款机制值得讲。我硬啃了三十来个小时。"
    hits = extract_unverified_experience_sentences(body)
    assert any("小时" in h for h in hits)
    conf = build_experience_confirmation(
        {
            "results": [
                {
                    "topic": {"title": "x"},
                    "contents": [{"title": "t", "body": body}],
                }
            ]
        }
    )
    assert conf["needs_confirmation"] is True
