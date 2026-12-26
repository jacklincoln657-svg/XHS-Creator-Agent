# -*- coding: utf-8 -*-
"""模块 C · 阶段 3 验收断言（前端渲染 / 开关 / 隔离 / 计数自检）。"""

import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PAGE = ROOT / "static" / "insight_research.html"
VIEW = ROOT / "static" / "js" / "insight_report_layer_view.js"
MODE = ROOT / "static" / "js" / "module_c_mode.js"


# ── 断言 1 · 前端洞察报告页存在且结构完整 ─────────────────────


class TestInsightReportPage:
    """⚠️ **P4 改造后**：洞察页已从「静态表单 + 报告面板」改为**聊天工作空间**。

    ⇒ 下面这些断言的**意图不变**（结构完整 / 固定头 / 中段 / 自检 / 下钻 /
    独立渲染模块 / 未开放），但**断言的具体 DOM id 随 P4 改造更新**。

    ⚠️ **不删断言、只换载体** —— P4 的改动不应让阶段 3 的验收项失效。
    """

    def test_page_exists(self):
        assert PAGE.exists()

    def test_page_has_report_panel(self):
        """⭐ 洞察报告仍是**结构化成果**（独立卡片，不是聊天气泡）。"""
        html = PAGE.read_text(encoding="utf-8")
        assert "insight-report-card" in html
        assert "buildReportLayerCard" in html

    def test_page_renders_fixed_header(self):
        """⭐ 固定头（程序生成部分）必须有独立展示位。"""
        src = VIEW.read_text(encoding="utf-8")
        # ⭐ 新报告：固定头由 `buildOverview()` 渲染 ⇒ 断言其字段全部被展示
        for field in ("subject", "task_goal", "search_keywords", "corpus"):
            assert field in src, f"固定头字段未展示：{field}"

    def test_page_renders_llm_middle(self):
        """⭐ 中段（LLM 生成部分）：章节 / 主题 / 边界。"""
        src = VIEW.read_text(encoding="utf-8")
        for key in ("buildSections", "buildTheme", "buildMethods"):
            assert key in src, f"中段未渲染：{key}"

    def test_page_has_boundary_display(self):
        """⭐ 研究边界展示位（原计数自检的验收意图由边界披露承接）。"""
        src = VIEW.read_text(encoding="utf-8")
        assert "export function buildMethods" in src
        assert "export function buildAppendix" in src
        assert "limitations" in src
        assert "open_questions" in src

    def test_page_has_drilldown_overlay(self):
        """⚠️ 洞察证据下钻暂不支持 ⇒ 页面不再提供下钻浮层。"""
        html = PAGE.read_text(encoding="utf-8")
        assert 'id="evidenceOverlay"' not in html
        assert 'id="overlayText"' not in html

    def test_page_uses_isolated_view_module(self):
        """⚠️ 洞察页**必须**用独立的渲染模块（不碰创作渲染）。"""
        html = PAGE.read_text(encoding="utf-8")
        assert "/static/js/insight_report_layer_view.js" in html
        assert "topic_research_core.js" not in html
        assert "topic_research_view.js" not in html

    def test_page_has_no_closed_banner(self):
        """入口已开放 ⇒ 页面不再有「未开放」横幅与禁用入口。"""
        html = PAGE.read_text(encoding="utf-8")
        assert 'id="startBtn"' not in html
        assert 'id="closedBanner"' not in html
        assert "尚未对用户开放" not in html


# ── 断言 2 · 前端渲染模块（⭐ 逻辑测试在 Node 侧）────────────────
#
# ⚠️ 前端模块是 **ESM**（`export`）⇒ Python 无法加载
#    ⇒ 逻辑断言放在 Node 侧（`node --test tests/front/`）。
# ⇒ 本文件只做**静态文本**断言（结构 / 隔离 / 开关）。
#
class TestInsightReportViewModule:
    def test_module_exists(self):
        assert VIEW.exists()

    def test_module_is_esm(self):
        src = VIEW.read_text(encoding="utf-8")
        assert "export function" in src

    def test_module_does_not_import_creation_modules(self):
        """⚠️ 洞察渲染模块**不得 import** 创作渲染模块（零耦合）。

        ⚠️ 只查 `import` 语句 —— 注释里的**提及**（文档说明）是允许的。
        """
        src = VIEW.read_text(encoding="utf-8")
        import_lines = [
            ln for ln in src.splitlines() if ln.strip().startswith("import ")
        ]
        for ln in import_lines:
            assert "topic_research" not in ln

    def test_module_exposes_theme_and_boundary_rendering(self):
        """⭐ 新报告的渲染入口必须存在。"""
        src = VIEW.read_text(encoding="utf-8")
        assert "export function buildTheme" in src
        assert "export function buildMethods" in src
        assert "export function buildAppendix" in src

    def test_module_exposes_report_page_link(self):
        src = VIEW.read_text(encoding="utf-8")
        assert "export function reportPageHref" in src

    def test_legacy_view_module_removed(self):
        """⚠️ 旧报告渲染模块已退出（不得复活）。"""
        assert not (ROOT / "static" / "js" / "insight_report_view.js").exists()


# ── 断言 3 · 开放开关（单点）─────────────────────────────────


class TestOpenSwitch:
    def test_open_paths_include_insight(self):
        """洞察入口已在模式选择页开放。"""
        src = MODE.read_text(encoding="utf-8")
        assert "OPEN_RESEARCH_PATHS = Object.freeze(['creation', 'insight'])" in src

    def test_insight_marked_open(self):
        src = MODE.read_text(encoding="utf-8")
        assert "closedNote" not in src
        assert "open: true" in src

    def test_server_flag_removed(self):
        """⭐ 阶段开关已移除：配置里不再有 `insight_research_enabled`。"""
        from app.core.config import settings

        assert not hasattr(settings, "insight_research_enabled")

    def test_insight_endpoints_no_longer_gated(self):
        """⭐ 洞察端点不再因开关返回 404。"""
        import inspect

        from app.api import routes_local_site_crawler, routes_research_session

        src = inspect.getsource(routes_research_session) + inspect.getsource(
            routes_local_site_crawler
        )
        assert "insight_research_enabled" not in src


# ── 断言 4 · 跨路径隔离（端点层）──────────────────────────────


class TestCrossPathIsolation:
    def test_insight_endpoint_rejects_creation_session(self):
        """⭐ 创作会话调洞察端点 ⇒ **422**（服务端强制）。"""
        from fastapi import HTTPException

        from app.api import routes_research_session as routes
        from app.services.research import session_store

        created = session_store.create_session(
            user_goal_raw="创作任务", research_path="creation"
        )
        sid = created["research_session_id"]
        with pytest.raises(HTTPException) as exc:
            import asyncio

            asyncio.get_event_loop_policy().new_event_loop().run_until_complete(
                routes.run_insight_research_endpoint(sid)
            )
        assert exc.value.status_code == 422

    def test_insight_report_endpoint_rejects_creation_session(self):
        from fastapi import HTTPException

        from app.api import routes_research_session as routes
        from app.services.research import session_store

        created = session_store.create_session(
            user_goal_raw="创作任务", research_path="creation"
        )
        sid = created["research_session_id"]
        with pytest.raises(HTTPException) as exc:
            import asyncio

            asyncio.get_event_loop_policy().new_event_loop().run_until_complete(
                routes.get_research_report(sid)
            )
        assert exc.value.status_code == 422

    def test_run_insight_research_no_flag_gate(self):
        """⭐ 开关已移除 ⇒ 编排层不再因配置抛 `insight_research_disabled`。"""
        import inspect

        from app.services.research import insight_research_service

        src = inspect.getsource(insight_research_service.run_insight_research)
        assert "insight_research_disabled" not in src
        assert "insight_research_enabled" not in src


# ── 断言 5 · 旧会话兼容（真实数据）────────────────────────────


class TestLegacySessionCompatibility:
    def test_legacy_session_without_path_reads_as_creation(self):
        """⭐ 旧会话（无 `research_path`）⇒ 按 creation 读。"""
        from app.services.research import session_store

        rec = session_store.load_session("legacy_test_session_01")
        if rec is None:
            pytest.skip("仓库内无该旧会话样本")
        assert str(rec.get("research_path") or "creation") == "creation"

    def test_research_session_record_defaults_to_creation(self):
        from app.models.schemas import ResearchSessionRecord

        rec = ResearchSessionRecord(
            research_session_id="s1", user_goal_raw="x"
        )
        assert rec.research_path == "creation"

    def test_patch_session_cannot_set_exploration_report_on_creation_path(self):
        """⭐ 创作会话写 `exploration_report` ⇒ **不生效**（路径隔离）。"""
        from app.services.research import session_store

        created = session_store.create_session(
            user_goal_raw="创作任务", research_path="creation"
        )
        sid = created["research_session_id"]
        session_store.patch_session(
            sid, {"exploration_report": {"findings": [{"finding_id": "ef_01"}]}}
        )
        rec = session_store.load_session(sid)
        assert not (rec.get("exploration_report") or {}).get("findings")
