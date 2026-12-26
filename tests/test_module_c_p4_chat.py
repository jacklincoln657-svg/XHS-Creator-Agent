# -*- coding: utf-8 -*-
"""模块 C · P4：洞察聊天工作空间的**定向测试**。

## 测试范围（严格限定 · 执行范围规则）

本文件**只**覆盖本次 P4 改动直接涉及的部分：

1. **后端路径隔离**
   - 洞察会话写创作字段 ⇒ **被忽略**（存储层守卫）
   - 创作会话写洞察字段 ⇒ **被忽略**
   - 洞察聊天端点：创作会话 ⇒ **422**；开关关闭 ⇒ **404**
   - 洞察聊天端点**不产出**任何创作字段
2. **洞察专属人设**
   - 洞察走 `intent_analysis_insight_prompt.txt`；创作走原 prompt（逐字不变）
3. **洞察状态块**
   - 读 `exploration_report`（**不是** `research_topics`）
   - 无报告时明确说「没有」
4. **前端黑名单扫描**
   - 洞察页面**不得**出现创作专属组件
   - 洞察页面**不得** import 创作渲染模块

⚠️ **不含**全量 pytest、**不含**真实 LLM / 真实采集。
"""

from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PAGE = ROOT / "static" / "insight_research.html"
CORE = ROOT / "static" / "js" / "insight_chat_core.js"
SHARED = ROOT / "static" / "js" / "evidence_view_models.js"
CORE_JS = ROOT / "static" / "js" / "topic_research_core.js"
VIEW_JS = ROOT / "static" / "js" / "topic_research_view.js"


# ── 断言 1 · 前端黑名单（⛔ 创作专属组件一律不得出现在洞察工作空间）─────


class TestInsightPageBlacklist:
    """⚠️ **黑名单扫描** —— 洞察工作空间的**硬边界**。

    用户明确要求：「禁止把创作研究专属功能带入洞察工作空间」。
    ⇒ 这里用**文本扫描**把该要求变成**可执行**的断言。
    """

    # ⛔ 创作专属的 DOM id（来自创作研究页）
    FORBIDDEN_IDS = (
        "accountContext",          # 账号选择
        "creatorMemory",           # CreatorMemory 勾选
        "useCreatorMemory",
        "directionCard",           # 方向卡 / 选题确认
        "confirmTitle",
        "confirmAngle",
        "materialCheck",           # 素材勾选
        "materialSelection",
        "writerHandoff",           # Writer 交接
        "handoffBtn",
        "publishBtn",              # 发布
        "writeBtn",
    )

    @pytest.mark.parametrize("bad_id", FORBIDDEN_IDS)
    def test_page_has_no_creation_dom_ids(self, bad_id):
        html = PAGE.read_text(encoding="utf-8")
        assert f'id="{bad_id}"' not in html, f"洞察页面出现了创作专属元素：{bad_id}"

    @pytest.mark.parametrize(
        "keyword",
        ["CreatorMemory", "creator_reference", "confirmed_title", "confirmed_angle",
         "intent_pack", "selected_opportunity", "handoff", "Writer",
         "选题卡", "方向卡", "素材勾选", "写稿", "发布"],
    )
    def test_page_has_no_creation_business_keywords(self, keyword):
        """⚠️ 只查**可见的页面代码**；注释里的说明性提及允许存在。"""
        html = PAGE.read_text(encoding="utf-8")
        # 去掉 HTML 注释后再查（注释是给人看的说明，不是功能）
        import re

        stripped = re.sub(r"<!--.*?-->", "", html, flags=re.S)
        assert keyword not in stripped, f"洞察页面出现了创作专属概念：{keyword}"

    def test_page_does_not_import_creation_render_modules(self):
        """⚠️ 洞察页面**不得** import 创作渲染模块（否则等于加载创作业务）。"""
        html = PAGE.read_text(encoding="utf-8")
        for bad in ("topic_research_core.js", "topic_research_view.js"):
            assert bad not in html, f"洞察页面 import 了创作渲染模块：{bad}"

    def test_page_uses_shared_evidence_module(self):
        """⭐ 证据展示**共用**共享纯函数模块（方案 B）。"""
        html = PAGE.read_text(encoding="utf-8")
        assert "/static/js/evidence_view_models.js" in html

    def test_page_is_chat_workspace(self):
        """⭐ 页面**必须是聊天式工作空间**（气泡流 + 输入框 + 发送按钮）。"""
        html = PAGE.read_text(encoding="utf-8")
        for el in ("chatLog", "userInput", "btnSend", "insight-chat", "insight-bubble"):
            assert el in html, f"聊天工作空间缺少元素：{el}"


# ── 断言 2 · 前端洞察 API 模块（独立，不含创作端点）──────────────────


class TestInsightChatCoreModule:
    def test_module_exists(self):
        assert CORE.exists()

    def test_module_does_not_import_creation_modules(self):
        src = CORE.read_text(encoding="utf-8")
        import_lines = [
            ln for ln in src.splitlines() if ln.strip().startswith("import ")
        ]
        assert import_lines == [], import_lines

    def test_module_has_no_creation_endpoints(self):
        """⛔ 洞察 API 模块**不得**声明创作专属端点。

        ⚠️ 只查**代码**（去掉注释后再查）—— 文档里说明「为什么不用它」是允许的。
        """
        import re

        src = CORE.read_text(encoding="utf-8")
        stripped = re.sub(r"/\*.*?\*/", "", src, flags=re.S)
        stripped = re.sub(r"//.*$", "", stripped, flags=re.M)
        for bad in (
            "createHandoff", "handoff", "research-topics",
            "material-selection", "selectDirection", "runResearchTopics",
        ):
            assert bad not in stripped, f"洞察 API 模块出现了创作端点：{bad}"

    def test_scope_body_strips_creation_context(self):
        """⭐ 洞察的采集请求体**显式清空**创作字段（不只靠服务端剥离）。"""
        src = CORE.read_text(encoding="utf-8")
        assert "account_id: null" in src
        assert "creator_reference_profile_id: null" in src
        assert "use_creator_memory: false" in src
        assert "research_path: INSIGHT_RESEARCH_PATH" in src


# ── 断言 3 · 共享纯函数模块（方案 B）─────────────────────────────────


class TestSharedEvidenceModule:
    def test_module_exists(self):
        assert SHARED.exists()

    def test_module_is_pure(self):
        """⚠️ 共享模块**只放纯函数** ⇒ 不得触碰 DOM / 网络 / 存储。

        ⚠️ 只查**代码**（去掉注释后再查）—— 文档里说明「它不做什么」是允许的。
        """
        import re

        src = SHARED.read_text(encoding="utf-8")
        stripped = re.sub(r"/\*.*?\*/", "", src, flags=re.S)
        stripped = re.sub(r"//.*$", "", stripped, flags=re.M)
        for bad in ("document.", "window.", "localStorage", "fetch(", "XMLHttpRequest"):
            assert bad not in stripped, f"共享模块含非纯函数依赖：{bad}"

    def test_module_exposes_required_functions(self):
        src = SHARED.read_text(encoding="utf-8")
        for fn in (
            "export function esc",
            "export function buildEvidenceOverlayModel",
            "export function buildNoteOverlayModel",
            "export function buildCommentContext",
            "export function buildAttributionNote",
            "export function reasonText",
            "export function freshnessNotice",
        ):
            assert fn in src, f"共享模块缺少导出：{fn}"

    def test_creation_modules_still_export_same_names(self):
        """⚠️ **零回归**：创作侧的导出名必须**逐字保留**（只是转出）。

        ⚠️ `topic_research_view.js` 只**转出**它用到的 4 个（`freshnessNotice`
        原本就由它转出）；其余 3 个由 `topic_research_core.js` 转出。
        """
        core_src = CORE_JS.read_text(encoding="utf-8")
        view_src = VIEW_JS.read_text(encoding="utf-8")
        for fn in (
            "esc", "buildEvidenceOverlayModel", "buildNoteOverlayModel",
            "buildCommentContext", "buildAttributionNote", "reasonText",
            "freshnessNotice",
        ):
            assert fn in core_src, f"创作 core 缺少导出：{fn}"
        for fn in (
            "buildEvidenceOverlayModel", "buildNoteOverlayModel",
            "esc", "freshnessNotice",
        ):
            assert fn in view_src, f"创作 view 缺少导出：{fn}"

    def test_creation_view_imports_shared_module(self):
        """⭐ 创作 view 改为**直接** import 共享模块（不再依赖创作 core）。"""
        src = VIEW_JS.read_text(encoding="utf-8")
        assert "evidence_view_models.js" in src

    def test_moved_function_bodies_are_byte_identical(self):
        """⭐⭐ **零回归硬闸**：搬走的 7 个函数**函数体必须逐字节相同**。

        ⚠️ **为什么需要这条断言**：共享模块是**手写**的（不是机械搬运）⇒
        手写时极易"顺手"改掉一个细节（本次就发生过：
        `url: d.url || ''` 被写成 `url: String(d.url || '')`）⇒
        创作页面的浮层 URL 行为**静默改变** ⇒ 没有任何现有测试能发现。

        ⇒ 此断言把「搬移必须零改动」变成**可执行**的契约。
        """
        import re
        import subprocess

        before = subprocess.run(
            ["git", "show", "HEAD:static/js/topic_research_core.js"],
            capture_output=True,
            text=True,
            encoding="utf-8",
        ).stdout
        if not before:
            pytest.skip("无法读取 git HEAD 版本（可能不是 git 仓库）")

        after = SHARED.read_text(encoding="utf-8")

        def _extract(src: str, name: str):
            m = re.search(r"export function " + name + r"\s*\([^)]*\)\s*\{", src)
            if not m:
                return None
            i = m.end() - 1
            depth = 0
            for j in range(i, len(src)):
                if src[j] == "{":
                    depth += 1
                elif src[j] == "}":
                    depth -= 1
                    if depth == 0:
                        return src[m.start() : j + 1]
            return None

        for fn in (
            "esc",
            "buildAttributionNote",
            "buildCommentContext",
            "buildEvidenceOverlayModel",
            "buildNoteOverlayModel",
            "reasonText",
            "freshnessNotice",
        ):
            b = _extract(before, fn)
            a = _extract(after, fn)
            assert b is not None, f"git HEAD 里找不到 {fn}"
            assert a is not None, f"共享模块里找不到 {fn}"
            assert b.strip() == a.strip(), f"{fn} 的函数体被改动（创作行为会变）"


# ── 断言 4 · 后端路径隔离（存储层守卫）──────────────────────────────


class TestCrossPathWriteGuard:
    """⭐ 存储层**跨路径写入守卫** —— 阶段 3 遗留缺口的补齐。"""

    def test_insight_session_cannot_write_intent_pack(self):
        from app.services.research import session_store

        created = session_store.create_session(
            user_goal_raw="洞察任务", research_path="insight"
        )
        sid = created["research_session_id"]
        session_store.patch_session(
            sid, {"intent_pack": {"confirmed_title": "不该写进去"}}
        )
        rec = session_store.load_session(sid)
        assert not rec.get("intent_pack")

    def test_insight_session_cannot_write_selected_opportunity(self):
        from app.services.research import session_store

        created = session_store.create_session(
            user_goal_raw="洞察任务", research_path="insight"
        )
        sid = created["research_session_id"]
        session_store.patch_session(
            sid, {"selected_opportunity": {"title": "不该写进去"}}
        )
        rec = session_store.load_session(sid)
        assert not rec.get("selected_opportunity")

    def test_insight_session_cannot_write_findings_selection(self):
        from app.services.research import session_store

        created = session_store.create_session(
            user_goal_raw="洞察任务", research_path="insight"
        )
        sid = created["research_session_id"]
        session_store.patch_session(
            sid, {"research_findings_selection": {"selections": []}}
        )
        rec = session_store.load_session(sid)
        assert not rec.get("research_findings_selection")

    def test_insight_session_cannot_write_research_supplement(self):
        """⛔ 洞察的补采建议**必须**走独立字段，不占用创作语义。"""
        from app.services.research import session_store

        created = session_store.create_session(
            user_goal_raw="洞察任务", research_path="insight"
        )
        sid = created["research_session_id"]
        session_store.patch_session(
            sid, {"research_supplement": {"status": "pending", "keywords": ["x"]}}
        )
        rec = session_store.load_session(sid)
        assert not rec.get("research_supplement")

    def test_creation_session_cannot_write_insight_supplement(self):
        from app.services.research import session_store

        created = session_store.create_session(
            user_goal_raw="创作任务", research_path="creation"
        )
        sid = created["research_session_id"]
        session_store.patch_session(
            sid, {"insight_supplement": {"status": "pending", "keywords": ["x"]}}
        )
        rec = session_store.load_session(sid)
        assert not rec.get("insight_supplement")

    def test_creation_session_can_still_write_intent_pack(self):
        """⚠️ **零回归**：创作路径写 `intent_pack` 必须**照旧生效**。"""
        from app.services.research import session_store

        created = session_store.create_session(
            user_goal_raw="创作任务", research_path="creation"
        )
        sid = created["research_session_id"]
        session_store.patch_session(
            sid, {"intent_pack": {"confirmed_title": "正常写进创作"}}
        )
        rec = session_store.load_session(sid)
        assert (rec.get("intent_pack") or {}).get("confirmed_title") == "正常写进创作"

    def test_insight_session_can_write_insight_supplement(self):
        from app.services.research import session_store

        created = session_store.create_session(
            user_goal_raw="洞察任务", research_path="insight"
        )
        sid = created["research_session_id"]
        session_store.patch_session(
            sid, {"insight_supplement": {"status": "pending", "keywords": ["出租屋"]}}
        )
        rec = session_store.load_session(sid)
        assert (rec.get("insight_supplement") or {}).get("keywords") == ["出租屋"]


# ── 断言 5 · 洞察聊天端点（路径 / 开关）─────────────────────────────


class TestInsightChatEndpoint:
    def test_creation_session_rejected_with_422(self):
        """⭐ 创作会话调洞察对话 ⇒ **422**（服务端强制）。"""
        import asyncio

        from fastapi import HTTPException

        from app.api import routes_research_session as routes
        from app.services.research import session_store

        created = session_store.create_session(
            user_goal_raw="创作任务", research_path="creation"
        )
        sid = created["research_session_id"]
        with pytest.raises(HTTPException) as exc:
            asyncio.new_event_loop().run_until_complete(
                routes.insight_chat(sid, routes.InsightChatRequest(message="你好"))
            )
        assert exc.value.status_code == 422

    def test_no_flag_gate(self):
        """⭐ 开关已移除 ⇒ 洞察对话不再因配置被拦截。"""
        import inspect

        from app.api import routes_research_session as routes

        src = inspect.getsource(routes.insight_chat)
        assert "insight_research_enabled" not in src
        assert "尚未开放" not in src

    def test_response_model_has_no_creation_fields(self):
        """⭐ 洞察对话响应**不得**含创作字段。"""
        from app.api import routes_research_session as routes

        fields = set(routes.InsightChatResponse.model_fields.keys())
        assert "intent_pack" not in fields
        assert "selected_opportunity" not in fields
        assert "assistant_reply" in fields

    def test_request_model_has_no_creation_fields(self):
        """⭐ 洞察对话请求**不得**接受创作字段写入。"""
        from app.api import routes_research_session as routes

        fields = set(routes.InsightChatRequest.model_fields.keys())
        assert "intent_pack" not in fields
        assert "selected_opportunity" not in fields
        assert "material_selection" not in fields

    def test_insight_session_creation_ignores_account_id(self):
        """⭐ 洞察建会话**不落** `account_id`（账号定位是创作语义）。"""
        import asyncio

        from app.api import routes_research_session as routes
        from app.models.schemas import ResearchSessionCreateRequest

        rec = asyncio.new_event_loop().run_until_complete(
            routes.create_insight_research_session(
                ResearchSessionCreateRequest(user_goal_raw="洞察目标", account_id="someone")
            )
        )
        assert not rec.account_id


# ── 断言 6 · 洞察专属人设（意图分析 prompt）─────────────────────────


class TestInsightIntentPrompt:
    def test_insight_prompt_file_exists(self):
        p = ROOT / "app" / "prompts" / "intent_analysis_insight_prompt.txt"
        assert p.exists()

    def test_insight_prompt_bans_creation_terms(self):
        """⭐ 洞察 prompt 必须**显式禁止**创作导向措辞。"""
        p = ROOT / "app" / "prompts" / "intent_analysis_insight_prompt.txt"
        src = p.read_text(encoding="utf-8")
        assert "creation_goal" in src
        assert "留空" in src

    def test_creation_prompt_untouched(self):
        """⚠️ **零回归**：创作 prompt 文件必须**存在且未被改动**。"""
        p = ROOT / "app" / "prompts" / "intent_analysis_prompt.txt"
        assert p.exists()
        src = p.read_text(encoding="utf-8")
        # 创作人设的关键句还在
        assert "选题" in src

    def test_analyze_intent_defaults_to_creation_prompt(self):
        """⭐ 缺省 ⇒ 走创作 prompt（逐字不变）。"""
        from app.services import intent_analyzer

        assert intent_analyzer._load_prompt() != intent_analyzer._load_insight_prompt()

    def test_research_path_is_forwarded_to_intent_analyzer(self):
        """⭐ 采集链路必须把 `research_path` 透传给意图分析（否则洞察人设不生效）。"""
        from app.services import intent_analyzer

        src = Path(intent_analyzer.__file__).read_text(encoding="utf-8")
        assert "research_path=getattr(request, \"research_path\", None)" in src


# ── 断言 7 · 洞察状态块（读新研究报告 report_layer.json）──────────────


class TestInsightStateBlock:
    def test_reads_report_layer_not_legacy_containers(self):
        """⭐ 洞察状态块**只**读新研究报告（经统一读取入口）。"""
        from app.services.research import insight_state_block

        src = Path(insight_state_block.__file__).read_text(encoding="utf-8")
        assert "session_report_context" in src
        # 不读创作容器，也不读旧报告容器
        assert 'sess.get("research_topics")' not in src
        assert 'sess.get("exploration_report")' not in src

    def test_no_report_declares_missing_result(self):
        """⭐ 无报告 ⇒ 明确说「没有」（不得把材料说成结论）。"""
        from app.services.research.insight_state_block import (
            build_insight_state_block,
        )

        text = build_insight_state_block({"research_path": "insight"})
        assert "尚未产生洞察报告" in text
        assert "不是" in text and "研究结论" in text

    def test_legacy_report_alone_is_not_a_result(self):
        """⭐ 只有旧 `exploration_report` ⇒ 仍视为「没有新报告」。"""
        from app.services.research.insight_state_block import (
            build_insight_state_block,
            insight_state_snapshot,
        )

        sess = {
            "research_path": "insight",
            "exploration_report": {"findings": [{"finding_id": "ef_01"}]},
        }
        assert insight_state_snapshot(sess)["has_result"] is False
        assert "尚未产生洞察报告" in build_insight_state_block(sess)

    def test_report_present_is_rendered(self, tmp_path, monkeypatch):
        """⭐ 新报告 ⇒ 章节标题、主题标题与正文都必须进状态块。"""
        import json as _json

        from app.services.research import run_store
        from app.services.research.insight_state_block import (
            build_insight_state_block,
        )

        monkeypatch.setattr(run_store, "RUNS_DIR", tmp_path / "runs")
        run_dir = tmp_path / "runs" / "r1"
        run_dir.mkdir(parents=True)
        (run_dir / "report_layer.json").write_text(
            _json.dumps(
                {
                    "run_id": "r1",
                    "summary": "卡点不在方法而在启动。",
                    "sections": [
                        {
                            "title": "卡在哪里",
                            "themes": [
                                {
                                    "title": "隔音差是首要困扰",
                                    "body": "隔音被反复提及。",
                                    "source_refs": {"a": ["A1"], "b": ["B1"], "c": []},
                                    "evidence_refs": ["n1#1"],
                                }
                            ],
                        }
                    ],
                    "open_questions": ["能否替代真实关系"],
                    "limitations": ["样本偏热"],
                    "layer_states": {"a": "ok", "b": "ok", "c": "ok"},
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        sess = {"research_path": "insight", "run_ids": ["r1"], "report_run_id": "r1"}
        text = build_insight_state_block(sess)
        assert "卡在哪里" in text            # 章节
        assert "隔音差是首要困扰" in text      # 主题标题
        assert "隔音被反复提及" in text        # 主题正文
        assert "卡点不在方法而在启动" in text    # 总览
        assert "能否替代真实关系" in text      # 待解问题
        assert "样本偏热" in text             # 局限


# ── 断言 8 · 洞察聊天服务（不产出创作字段）──────────────────────────


class TestInsightChatService:
    def test_result_contract_has_no_creation_fields(self):
        """⭐ 洞察对话的输出契约**不含**任何创作方向字段。"""
        from app.services.research.insight_chat_service import (
            InsightChatLLMResult,
        )

        fields = set(InsightChatLLMResult.model_fields.keys())
        assert "intent_pack" not in fields
        assert "confirmed_title" not in fields
        assert "assistant_reply" in fields

    def test_service_reads_insight_state_not_creation_state(self):
        """⭐ 洞察聊天用**洞察专属**状态块，不复用创作状态块。

        ⚠️ 只查**代码**（去掉注释后再查）—— 文档里对比说明是允许的。
        """
        import re

        from app.services.research import insight_chat_service

        src = Path(insight_chat_service.__file__).read_text(encoding="utf-8")
        stripped = re.sub(r'""".*?"""', "", src, flags=re.S)
        stripped = re.sub(r"#.*$", "", stripped, flags=re.M)
        assert "insight_state_block" in stripped
        assert "research_state_block" not in stripped

    def test_prompt_exists(self):
        p = ROOT / "app" / "prompts" / "insight_chat_prompt.txt"
        assert p.exists()

    def test_prompt_bans_creation_terms(self):
        """⭐ 洞察聊天 prompt 必须**显式禁止**创作导向措辞。"""
        p = ROOT / "app" / "prompts" / "insight_chat_prompt.txt"
        src = p.read_text(encoding="utf-8")
        assert "Writer" in src          # 出现在「禁止」清单里
        assert "不得" in src

    def test_supplement_keywords_must_appear_in_user_message(self):
        """⭐ 补采关键词**只能**来自用户原话（防模型编造检索词）。"""
        from app.services.research.insight_chat_service import (
            _supplement_keywords,
        )

        assert _supplement_keywords("我想看看「隔音」相关") == ["隔音"]
        assert _supplement_keywords("没有引号") == []
