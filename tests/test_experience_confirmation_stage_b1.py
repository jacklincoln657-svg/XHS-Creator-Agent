# -*- coding: utf-8 -*-
"""阶段 B.1：未确认个人经历提示 + 创作者经历注入（UNIT）。"""

from __future__ import annotations

from app.services.experience_confirmation import (
    DIRECT_AUTHENTICITY_BLOCK,
    DIRECT_EXPRESSION_NORMS_BLOCK,
    build_experience_confirmation,
    extract_unverified_experience_sentences,
    format_creator_experience_block,
)


def test_flags_concrete_biography_not_soft_opinion():
    text = (
        "我觉得试用期出错很正常。"
        "你有没有过被群里@到不敢回的时候？"
        "去年我关掉工作室，整个人像被抽了电。"
        "硬啃了三十来个小时，结果比任何3A都让我惦记。"
    )
    hits = extract_unverified_experience_sentences(text)
    joined = "\n".join(hits)
    assert "关掉工作室" in joined
    assert "三十" in joined or "小时" in joined
    assert "我觉得试用期出错很正常" not in joined
    assert "你有没有过" not in joined


def test_creator_experience_suppresses_matching_claims():
    body = "去年我关掉工作室后去朋友店里帮忙，靠早九晚六把起床时间钉住了。"
    creator = "去年我关掉工作室后，去朋友店里帮忙，早九晚六，把起床时间钉住了。"
    hits = extract_unverified_experience_sentences(body, creator_experience=creator)
    assert hits == []


def test_build_confirmation_empty_when_no_claims():
    payload = {
        "results": [
            {
                "topic": {"title": "低谷期先保住节奏"},
                "contents": [
                    {
                        "title": "先别急着变好",
                        "body": "我觉得可以先把起床时间钉住。你有没有过起不来的早晨？有时候坐着发呆也算前进。",
                    }
                ],
            }
        ]
    }
    conf = build_experience_confirmation(payload)
    assert conf["needs_confirmation"] is False
    assert conf["display_text"] == ""
    assert conf["sentences"] == []


def test_build_confirmation_lists_sentences():
    payload = {
        "results": [
            {
                "topic": {"title": "x"},
                "contents": [
                    {
                        "title": "没中文也硬啃了30小时",
                        "body": "前阵子刷到有人提了一嘴。我硬啃了三十来个小时。适合不怕读英文的人。",
                    }
                ],
            }
        ]
    }
    conf = build_experience_confirmation(payload)
    assert conf["needs_confirmation"] is True
    assert "尚未由你确认" in conf["message"]
    assert any("小时" in s for s in conf["sentences"])


def test_creator_experience_block_and_authenticity_present():
    assert "创作者提供的真实经历" in format_creator_experience_block("我去年去打工了")
    assert format_creator_experience_block("  ") == ""
    assert "第一人称与经历边界" in DIRECT_AUTHENTICITY_BLOCK
    assert "允许并鼓励：第一人称" not in DIRECT_AUTHENTICITY_BLOCK
    assert "不默认写成亲历分享" in DIRECT_AUTHENTICITY_BLOCK
    assert "Direct 泛化写作规范" in DIRECT_EXPRESSION_NORMS_BLOCK
    assert "不预设文章体裁" in DIRECT_EXPRESSION_NORMS_BLOCK


def test_flags_toilet_resignation_scene_title():
    payload = {
        "results": [
            {
                "topic": {"title": "x"},
                "contents": [
                    {
                        "title": "试用期第三周，我在厕所隔间里把辞职信打了又删",
                        "body": "你有没有过那种时刻？我觉得可以先做三件小事。",
                    }
                ],
            }
        ]
    }
    conf = build_experience_confirmation(payload)
    assert conf["needs_confirmation"] is True
    assert any("辞职信" in s or "厕所" in s for s in conf["sentences"])
    # 观点句不应单独成为提示
    assert not any("我觉得可以先做三件小事" == s for s in conf["sentences"])
