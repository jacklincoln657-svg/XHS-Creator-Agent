# -*- coding: utf-8 -*-
"""阶段四：统一 Writer 核 —— 全仓只存一份完整正文 Prompt。

覆盖：
- 全局基线 content_generation_prompt.txt 是唯一正文 Prompt
- 实验 Prompt 文件与孤儿文件已删除
- Direct / assisted / content API / MCP 都不再硬编码第二份 Prompt 路径
- 泛化写作规范已进入全局基线
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from app.models.schemas import (
    AgentRunRequest,
    ContentGenerateRequest,
    ContentGenerateResponse,
    NoteItem,
    TopicGenerateResponse,
    TopicItem,
)
from app.services import content_service as cs
from app.services import debug_artifacts
from app.services import agent_service as ag
from app.services.content_service import (
    DEFAULT_CONTENT_PROMPT_PATH,
    generate_contents,
    load_prompt_template,
    resolve_prompt_template_path,
)
from app.services.direct.writer_service import build_agent_request_for_direct_task
from app.services.experience_confirmation import DIRECT_EXPRESSION_NORMS_BLOCK


def _confirmed_rec():
    return {
        "subject": "测试主题",
        "user_goal": "分享",
        "content_angle": "角度",
        "writing_constraints": "不要编造经历",
        "creator_experience": "",
        "account_id": None,
        "angle_snapshot": {
            "title": "选题",
            "angle": "切入",
            "why": "理由",
            "caution": "",
            "writer_opportunity_block": "【用户选中的内容机会】\n机会：选题",
            "opportunity": {
                "index": 0,
                "title": "选题",
                "audience_need": "需求",
                "novelty": "新",
                "limitations": "",
                "claim_type": "interpretation",
                "evidence_strength": "medium",
                "evidence": [],
            },
        },
    }


def _note() -> NoteItem:
    return NoteItem(
        title="n",
        content="x" * 40,
        likes=1,
        url="https://www.xiaohongshu.com/explore/aaaaaaaaaaaaaaaa",
    )


def test_default_resolve_and_load_uses_global_prompt():
    p = resolve_prompt_template_path(None)
    assert p == Path(DEFAULT_CONTENT_PROMPT_PATH).resolve()
    assert p == resolve_prompt_template_path("")
    text = load_prompt_template()
    assert "身份怎么定" in text


def test_global_prompt_carries_generalized_writing_norms():
    """阶段三验证有效的泛化原则必须已进入唯一全局基线。"""
    text = load_prompt_template()
    assert "——泛化写作规范——" in text
    assert "不预设文章体裁" in text
    assert "不默认写成亲历分享体" in text
    assert "叙述立场（亲历者 / 观察者 / 分析者 / 整理者等）" in text
    assert "content_type 优先对齐策略 genre" in text


def test_global_prompt_has_advice_genre_melt_rule():
    """Bucket B：建议/共鸣体融化机械枚举；教程豁免。"""
    text = load_prompt_template()
    assert "特定体裁：建议 / 共鸣 / 陪伴类" in text
    assert "一件xx…一件xx" in text or "一件xx" in text
    assert "严禁为拉近距离伪造第一人称亲历" in text
    assert "硬核科普、操作教程、信息整理/盘点类任务" in text


def test_global_prompt_has_material_identity_isolation():
    """材料可借鉴、经历不能继承。"""
    text = load_prompt_template()
    assert "材料可借鉴，经历不能继承" in text
    assert "第三方亲历" in text
    assert "允许虚构≠伪造来源" in text or "允许虚构自己的叙事" in text


def test_no_second_full_writer_prompt_in_repo():
    """无第二份完整正文 Prompt：实验文件与孤儿文件均已删除。"""
    prompts_dir = Path("app/prompts")
    assert not (prompts_dir / "content_generation_prompt_direct_exp.txt").exists()
    assert not (prompts_dir / "direct_content_generation_prompt.txt").exists()
    # 仓库中不得存在第二份「身份怎么定」开头的正文 Prompt
    offenders = [
        p.name
        for p in prompts_dir.glob("*.txt")
        if "身份怎么定" in p.read_text(encoding="utf-8")
    ]
    assert offenders == ["content_generation_prompt.txt"], offenders


def test_baseline_template_lives_outside_prompts_dir():
    """A/B 基线模板不得放进 app/prompts/（保持「唯一正文 Prompt」契约）。

    离线验证通过 `generate_contents_with_template` 直接注入模板文本，
    而不是把基线文件混进生产 Prompt 目录。
    """
    prompts_dir = Path("app/prompts")
    assert not (prompts_dir / "content_generation_prompt_baseline_s2.txt").exists()
    baseline = Path("data/debug/baseline/writer_prompt_baseline.txt")
    if baseline.exists():
        assert "身份怎么定" in baseline.read_text(encoding="utf-8")
    # 注入式入口必须存在，且生产入口仍走路径校验
    src = Path("app/services/content_service.py").read_text(encoding="utf-8")
    assert "def generate_contents_with_template(" in src
    assert "prompt_template_path must be under app/prompts/" in src


def test_experiment_path_constant_removed():    assert not hasattr(cs, "DIRECT_CONTENT_PROMPT_EXPERIMENT_PATH")


def test_illegal_paths_rejected():
    with pytest.raises(ValueError, match="app/prompts"):
        resolve_prompt_template_path("app/services/content_service.py")
    with pytest.raises(ValueError, match="app/prompts"):
        resolve_prompt_template_path("../secrets.txt")
    with pytest.raises(FileNotFoundError, match="no fallback"):
        resolve_prompt_template_path("app/prompts/does_not_exist_prompt.txt")


def test_generate_contents_passes_path_to_loader(monkeypatch):
    seen = {}

    def fake_load(path=None):
        seen["path"] = path
        raise RuntimeError("stop_after_load")

    monkeypatch.setattr(cs, "load_prompt_template", fake_load)

    with pytest.raises(RuntimeError, match="stop_after_load"):
        generate_contents(
            ContentGenerateRequest(
                topic="主题",
                reason="理由",
                count=1,
                prompt_template_path=DEFAULT_CONTENT_PROMPT_PATH,
            )
        )
    assert seen["path"] == DEFAULT_CONTENT_PROMPT_PATH

    with pytest.raises(RuntimeError, match="stop_after_load"):
        generate_contents(ContentGenerateRequest(topic="主题", reason="理由", count=1))
    assert seen["path"] is None


def test_direct_builder_uses_global_prompt_and_skips_expression_inject():
    req = build_agent_request_for_direct_task(_confirmed_rec(), notes=[_note()])
    assert req.prompt_template_path is None
    ctx = req.aligned_intent_context or ""
    assert "第一人称与经历边界" in ctx
    assert "【写稿要求】" in ctx
    assert DIRECT_EXPRESSION_NORMS_BLOCK not in ctx
    assert "【Direct 泛化写作规范】" not in ctx


def test_assisted_and_content_api_default_path_none():
    agent_req = AgentRunRequest(audience="大学生女性", tone="真实分享")
    assert agent_req.prompt_template_path is None
    content_req = ContentGenerateRequest(
        topic="t", reason="r", audience="a", tone="真实分享", count=1
    )
    assert content_req.prompt_template_path is None


def test_no_entrypoint_hardcodes_a_second_prompt_path():
    """Direct / assisted / content API / MCP 均不得硬编码非默认 Prompt 路径。"""
    dws = Path("app/services/direct/writer_service.py").read_text(encoding="utf-8")
    assert "DIRECT_CONTENT_PROMPT_EXPERIMENT_PATH" not in dws
    assert "content_generation_prompt_direct_exp" not in dws
    for rel in ("app/api/routes_agent.py", "app/api/routes_content.py", "mcp_server.py"):
        src = Path(rel).read_text(encoding="utf-8")
        assert "DIRECT_CONTENT_PROMPT_EXPERIMENT_PATH" not in src
        assert "content_generation_prompt_direct_exp" not in src
    # 通用机制保留：AgentRunRequest 仍可透传可选路径
    src = Path("app/services/agent_service.py").read_text(encoding="utf-8")
    assert 'getattr(request, "prompt_template_path", None)' in src


def test_pipeline_passes_path_into_generate_contents(monkeypatch):
    """透传机制仍可用：AgentRunRequest.prompt_template_path → ContentGenerateRequest。"""
    captured = {}

    def fake_contents(req: ContentGenerateRequest):
        captured["path"] = req.prompt_template_path
        return ContentGenerateResponse(contents=[])

    class _Analysis:
        summary = "s"
        top_keywords = []
        top_tags = []
        title_patterns = []
        insight_points = []

    class _Ammo:
        prompt_block = ""
        items = []

    monkeypatch.setattr(ag, "generate_contents", fake_contents)
    monkeypatch.setattr(ag, "analyze_notes", lambda _notes: _Analysis())
    monkeypatch.setattr(
        ag,
        "generate_topics",
        lambda _req: TopicGenerateResponse(topics=[TopicItem(title="题", reason="因")]),
    )
    monkeypatch.setattr(ag, "build_writing_ammo", lambda **kw: _Ammo())
    monkeypatch.setattr(debug_artifacts, "save_stage", lambda *a, **k: None)
    monkeypatch.setattr(debug_artifacts, "new_run_id", lambda *_a, **_k: "test_run")

    note = _note()
    req = AgentRunRequest(
        audience="大学生女性",
        tone="真实分享",
        topic_count=1,
        content_count_per_topic=1,
        material_source="items",
        items=[note],
        research_subject="主题",
        task_goal="目标",
        prompt_template_path=DEFAULT_CONTENT_PROMPT_PATH,
    )
    asyncio.run(ag.run_agent_pipeline(req))
    assert captured.get("path") == DEFAULT_CONTENT_PROMPT_PATH

    captured.clear()
    req2 = AgentRunRequest(
        audience="大学生女性",
        tone="真实分享",
        topic_count=1,
        content_count_per_topic=1,
        material_source="items",
        items=[note],
        research_subject="主题",
        task_goal="目标",
    )
    asyncio.run(ag.run_agent_pipeline(req2))
    assert captured.get("path") is None
