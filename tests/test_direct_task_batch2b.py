# -*- coding: utf-8 -*-
"""Batch2B 平行选题内核已退役；行为覆盖见 test_direct_task_stage_a.py。

本文件仅保留前端标记与模块二 import 冒烟，避免与阶段 A 重复维护假 LLM 套件。
"""

from __future__ import annotations

from pathlib import Path


def test_frontend_batch2b_markers():
    html = Path("static/generate.html").read_text(encoding="utf-8")
    assert "prepare-insights" in html
    assert "adjust-angles" in html
    assert "confirm-angle" in html
    assert "directAnglesBox" in html
    assert "确认最终选题" in html


def test_module2_untouched_import():
    from app.api import routes_research_session
    from app.services.research import session_store, handoff_store

    assert routes_research_session.router is not None
    assert session_store is not None
    assert handoff_store is not None
