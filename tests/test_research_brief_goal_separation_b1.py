# -*- coding: utf-8 -*-
"""阶段 B1：creation_goal / research_request 数据契约（离线，不调 LLM）。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.models.schemas import ResearchBrief


def _ready_kwargs(**extra) -> dict:
    base = {
        "status": "ready",
        "assistant_reply": "方向清楚了，可以先找一批摸底笔记。",
        "subject": "《塞尔达传说：王国之泪》",
        "domain": "主机游戏",
        "task_goal": (
            "为小红书创作一篇面向新玩家的《王国之泪》入门介绍，"
            "核实官方发售信息、开发商/发行商、支持平台及官方玩法介绍，"
            "并区分官方可确认内容与无法确认的说法；"
            "不要把玩家猜测当成官方设定。"
        ),
        "search_keywords": ["王国之泪 新手入门", "王国之泪 玩法介绍"],
        "confidence": "high",
    }
    base.update(extra)
    return base


def test_a_mixed_creation_and_research_fields():
    brief = ResearchBrief(
        **_ready_kwargs(
            creation_goal="面向新玩家介绍四项能力及其用途",
            research_request=(
                "核实游戏正式发售时间、开发商、发行商、官方支持平台，"
                "以及官方资料中的四项能力说明"
            ),
        )
    )
    assert "入门介绍" in brief.task_goal
    assert "核实官方发售信息" in brief.task_goal
    assert "不要把玩家猜测当成官方设定" in brief.task_goal
    assert brief.creation_goal.startswith("面向新玩家介绍四项能力")
    assert "核实" in brief.research_request
    assert "四项能力" in brief.research_request
    # 拆分后兼容总线仍完整，未被替换成纯创作句
    assert brief.task_goal != brief.creation_goal


def test_b_debunk_creation_goal_allowed():
    brief = ResearchBrief(
        **_ready_kwargs(
            subject="某游戏谣言核查",
            task_goal=(
                "写一篇辟谣帖，核实『时之神殿直接送滑翔伞』是否属实，"
                "对照官方流程与玩家攻略说法"
            ),
            creation_goal="辨析『时之神殿直接送滑翔伞』这一说法是否属实",
            research_request="核实官方或游戏内关于滑翔伞获取流程的说明",
            search_keywords=["王国之泪 滑翔伞", "时之神殿 攻略"],
        )
    )
    assert "辨析" in brief.creation_goal or "辟谣" in brief.task_goal
    assert "核实" in brief.research_request
    # 含核实/区分语义的辨析创作目标合法存在
    assert brief.creation_goal.strip() != ""


def test_c_pure_research_creation_goal_empty():
    brief = ResearchBrief(
        **_ready_kwargs(
            task_goal="搜集《王国之泪》新玩家在小红书上的真实评价与吐槽",
            creation_goal="",
            research_request="梳理读者最常提到的入门坑点与争议点",
            search_keywords=["王国之泪 新手", "王国之泪 吐槽"],
        )
    )
    assert brief.creation_goal == ""
    assert "读者" in brief.research_request or "坑点" in brief.research_request
    assert brief.task_goal.startswith("搜集")


def test_d_plain_creation_research_request_empty():
    brief = ResearchBrief(
        **_ready_kwargs(
            task_goal="写一篇轻松向的新玩家入门分享，讲清空岛四项能力",
            creation_goal="面向新玩家讲清初始空岛四项能力及其用途",
            research_request="",
            search_keywords=["王国之泪 能力", "究极手"],
        )
    )
    assert brief.creation_goal
    assert brief.research_request == ""


def test_e_legacy_brief_without_new_fields():
    legacy = {
        "status": "ready",
        "assistant_reply": "好，按这个方向找笔记。",
        "subject": "小说《萨宁》",
        "task_goal": "了解读者真实评价",
        "search_keywords": ["萨宁 小说 评价"],
        "confidence": "medium",
    }
    brief = ResearchBrief.model_validate(legacy)
    assert brief.creation_goal == ""
    assert brief.research_request == ""
    assert brief.task_goal == "了解读者真实评价"
    # ready 校验仍只强制旧字段
    with pytest.raises(ValidationError):
        ResearchBrief.model_validate({**legacy, "task_goal": ""})


def test_f_session_persistence_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setenv("XHS_RESEARCH_SESSIONS_DIR", str(tmp_path / "sessions"))
    # session_store 使用模块级路径；若有重置钩子则用之，否则直接写文件验证 model_dump
    dumped = ResearchBrief(
        **_ready_kwargs(
            creation_goal="面向新玩家介绍四项能力及其用途",
            research_request="核实官方四项能力说明与发售资料",
        )
    ).model_dump(mode="json")
    assert dumped["creation_goal"]
    assert dumped["research_request"]

    # 缺省字段 JSON
    raw = {
        "status": "ready",
        "assistant_reply": "ok",
        "subject": "X",
        "task_goal": "调研读者评价",
        "search_keywords": ["X 评价"],
    }
    again = ResearchBrief.model_validate(json.loads(json.dumps(raw)))
    assert again.creation_goal == ""
    assert again.research_request == ""

    # 完整往返
    path = tmp_path / "brief.json"
    path.write_text(json.dumps(dumped, ensure_ascii=False), encoding="utf-8")
    loaded = ResearchBrief.model_validate(
        json.loads(path.read_text(encoding="utf-8"))
    )
    assert loaded.creation_goal == dumped["creation_goal"]
    assert loaded.research_request == dumped["research_request"]
    assert loaded.task_goal == dumped["task_goal"]


def test_prompt_documents_goal_split_without_keyword_ban():
    text = Path("app/prompts/intent_analysis_prompt.txt").read_text(encoding="utf-8")
    assert "creation_goal" in text
    assert "research_request" in text
    assert "允许为空" in text or "必须留空" in text or "可空" in text
    assert "research_targets" in text
    # 不得出现全局动词禁令
    assert "核实、区分、官方、边界不得进入" not in text
    assert "辟谣" in text or "事实辨析" in text


def test_ready_still_requires_task_goal_not_creation_goal():
    """creation_goal 空时只要 task_goal 非空仍可 ready。"""
    brief = ResearchBrief(
        **_ready_kwargs(creation_goal="", research_request="核对发售日")
    )
    assert brief.status == "ready"
    assert brief.creation_goal == ""
