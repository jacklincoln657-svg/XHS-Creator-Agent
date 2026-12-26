"""Static checks for frontend remediation / phase 3 (no LLM / no crawl)."""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "static"


def _read(name: str) -> str:
    return (STATIC / name).read_text(encoding="utf-8")


def test_generate_default_images_off_and_prepare_gated():
    html = _read("generate.html")
    assert 'id="enableImages"' in html
    assert 'id="enableImages" checked' not in html
    assert "wantImages" in html or "enableImages" in html
    assert "/publish/prepare" in html
    assert "prepare_error" in html
    assert "images_requested" in html
    assert "images_status" in html
    assert "generate_results.html" in html
    assert "create_mode" in html
    assert "handoff_id" in html


def test_generate_direct_batch1_no_global_crawl_reuse():
    """Batch1：Direct 不读旧采集缓存，走 /direct/tasks 意图确认；写稿仅保留 Direct 与 Handoff 两条路径。"""
    html = _read("generate.html")
    assert 'id="directGatePanel"' in html
    assert "/direct/tasks" in html
    assert "startDirectAnalyze" in html
    assert "confirmDirectPlan" in html
    assert "不会</strong>复用本机旧采集缓存" in html or "不会复用本机旧采集缓存" in html
    # Direct 提交不得再直接 runGenerate theme_only
    assert "if (isDirect)" in html
    assert "await startDirectAnalyze()" in html
    # 旧快速创作链与独立 assisted 入口已移除
    assert "chooseAssisted" not in html
    assert "crawl.html" not in html
    assert "crawl_results.html" not in html
    assert 'id="useDemoSample"' not in html
    assert 'id="useStoredMaterials"' not in html
    assert 'id="researchFlowCard"' not in html
    assert 'id="materialReuseCard"' not in html
    assert "xhs_crawl_result" not in html
    assert "xhs_research_draft" not in html
    assert "pending_supplement" not in html
    # 仅两条正式写稿路径：Direct 与选题研究 Handoff
    assert "if (handoffIdFromUrl) return 'assisted'" in html
    assert "return 'direct'" in html
    assert "/agent/run" in html
    assert "assisted_entry" in html
    assert "enable_creation_core" in html
    assert "aligned_intent_context" in html
    assert "selected_opportunity_snapshot" in html
    # Batch2A


def test_generate_handoff_only_assisted_entry():
    """写稿页无独立 assisted 入口；仅 handoff_id 触发 Assisted 写稿，否则为 Direct。"""
    html = _read("generate.html")
    assert "if (handoffIdFromUrl) return 'assisted'" in html
    assert "return 'direct'" in html
    assert "modeChooseCard" not in html
    assert "chooseAssisted" not in html
    assert "isResearchishMode" not in html
    assert "handoff_id" in html
    assert "/creation-handoffs/" in html
    assert "exitHandoffBtn" in html
    assert "create_mode=direct" in html  # exit clears handoff


def test_generate_handoff_blocks_bad_resolve_and_ignores_crawl():
    html = _read("generate.html")
    assert "evidence_resolve_ok" in html or "resolve_ok" in html
    assert "handoffBlocked" in html
    assert "handoffItems" in html
    assert "material_source: 'items'" in html
    assert "不会改用旧缓存或演示样本" in html or "不会改用其他 run" in html
    assert "xhs_crawl_result" not in html


def test_legacy_crawl_pages_removed():
    """旧快速创作链前端页面已删除；采集能力由选题研究/洞察链路承载。"""
    assert not (STATIC / "crawl.html").exists()
    assert not (STATIC / "crawl_results.html").exists()
    for name in ("index.html", "generate.html", "generate_results.html"):
        text = _read(name)
    assert "crawl.html" not in text.replace(
        "及分步采集工作台（crawl.html / crawl_results.html）已于 2026-12-25 删除：", ""
    )
    assert "crawl_results.html" not in text.replace(
        "及分步采集工作台（crawl.html / crawl_results.html）已于 2026-12-25 删除：", ""
    )


def test_generate_results_nav_preserves_mode_and_handoff():
    html = _read("generate_results.html")
    assert "resolveDisplay" in html
    assert "flattenNotes" in html
    assert "agent_result" in html
    assert "复制文案" in html
    assert "prepare_result.mcp_args" in html or "mcp_args" in html
    assert "buildGenerateBackHref" in html
    assert "handoff_id" in html
    assert "create_mode" in html
    assert "generate.html?" in html
    assert "/content/critic-revise" in html
    assert "审稿过一遍" in html
    assert "采用改良版" in html


def test_generate_account_rail_visible_default_empty():
    """P0：账号 YAML 首屏左侧可见；默认无 YAML；不藏进更多选项。"""
    html = _read("generate.html")
    js = _read("js/account_context.js")
    assert 'id="briefLayout"' in html
    assert 'class="brief-layout"' in html
    assert 'id="accountContext"' in html
    # 账号选择器在 brief 布局内；写稿页首屏采用平铺卡片形态以填满上下文区
    assert "账号身份（可选）" not in html
    assert "variant: 'rail'" in html or 'variant: "rail"' in html
    assert "默认无 YAML" in js
    assert "不自动顶替" in js
    assert "variant === 'rail'" in js
    # 结果页：BLOCKED 不得再与「通过/无需必改」混用
    results = _read("generate_results.html")
    assert "BLOCKED_NEEDS_EVIDENCE" in results
    assert "审稿未通过：证据不足" in results
    assert "审稿通过或无需必改，仍用原版" not in results


def test_stage_b_strategy_review_frontend_branches():
    """阶段 B：新增 NEEDS_STRATEGY_REVIEW 状态在两端前端都有分支处理。"""
    results = _read("generate_results.html")
    assert "NEEDS_STRATEGY_REVIEW" in results
    assert "strategy_error" in results
    assert "execution_deviation" in results
    assert "策略层问题" in results
    assert "策略执行偏离" in results
    assert "创作策略本身需要重新决策" in results

    html = _read("generate.html")
    assert "NEEDS_STRATEGY_REVIEW" in html
    assert "需重新决策策略" in html
    assert "创作策略本身需要重新决策" in html


def test_generate_direct_batch1_no_global_crawl_reuse():
    """Batch1：Direct 不读 xhs_crawl_result，走 /direct/tasks 意图确认。"""
    html = _read("generate.html")
    assert 'id="directGatePanel"' in html
    assert "/direct/tasks" in html
    assert "startDirectAnalyze" in html
    assert "confirmDirectPlan" in html
    assert "if (isDirect) return false" not in html
    assert "shouldUseStoredMaterials" not in html
    assert "Direct 须先完成研究计划确认" in html
    assert "不会</strong>复用本机旧采集缓存" in html or "不会复用本机旧采集缓存" in html
    # Direct 提交不得再直接 runGenerate theme_only
    assert "if (isDirect)" in html
    assert "await startDirectAnalyze()" in html
    # Batch2A
    assert "research-status" in html
    assert "restoreDirectTaskIfAny" in html
    assert 'id="directResultsBox"' in html
    # Batch2B
    assert "prepare-insights" in html
    assert "adjust-angles" in html
    assert "confirm-angle" in html
    assert 'id="directAnglesBox"' in html
    assert "确认最终选题" in html


def test_index_dual_core_entries_only():
    """双创作入口：开始创作（独立 Writer）+ 选题对齐（均能出帖）。

    ⚠️ 模块 C（P1 · 方案 B）：「选题对齐」现在**先经过模式选择页**
    （`module_c_mode.html`），因为**研究路径必须在会话创建前确定**（决策 13）。
    ⇒ 入口不再直连 `topic_research.html`。
    """
    html = _read("index.html")
    assert 'id="homeQuickCreate"' in html
    assert 'id="homeAlignCreate"' in html
    # ⚠️ 「选题对齐」入口 ⇒ 模式选择页（路径选择点）
    assert 'href="/static/module_c_mode.html"' in html
    assert "开始创作" in html
    assert "选题对齐" in html
    pos_quick = html.find('id="homeQuickCreate"')
    pos_align = html.find('id="homeAlignCreate"')
    pos_details = html.find("<details")
    assert pos_quick != -1 and pos_align != -1 and pos_details != -1
    assert pos_quick < pos_details and pos_align < pos_details
    core = html[:pos_details]
    # 「开始创作」必须直达 Writer（create_mode=direct），不得先走研究/采集流程
    assert 'href="/static/generate.html?create_mode=direct"' in core
    assert "crawl.html?mode=research" not in core
    # 旧快速创作链前端已删除，仅保留 Direct 与选题研究 Handoff 两条正式路径
    assert "crawl.html?mode=research" not in html
    assert "details" in html and "advanced" in html


def test_mode_page_offers_both_paths():
    """⚠️ 模块 C：模式选择页必须

    - 同时呈现两个路径（创作研究 / 用户与内容洞察）；
    - 两条路径都可点（洞察入口已开放）；
    - 明确写出「模式不可切换，需开新会话」（决策 13）。
    """
    html = _read("module_c_mode.html")
    assert "module_c_mode.js" in html
    assert "研究模式在创建任务时确定，之后不可切换" in html

    js = _read("js/module_c_mode.js")
    assert "OPEN_RESEARCH_PATHS" in js
    assert "OPEN_RESEARCH_PATHS = Object.freeze(['creation', 'insight'])" in js
    # 两个路径都在
    assert "'insight'" in js
    assert "open: true" in js


def test_insight_workspace_is_a_separate_page():
    """⚠️ 模块 C（P1 + P4）：洞察工作空间必须是**独立页面**（不塞进 4439 行的原页）。

    ⚠️ **P4 更新**：P1 时洞察页是「静态表单」，有一个禁用的 `startBtn`。
    P4 把它改成了**聊天式工作空间**（composer + 消息流）⇒
    「禁用按钮」这个契约元素已不存在。

    ⇒ 入口已开放后的契约是：
    1. 页面不再有「尚未对用户开放」横幅；
    2. **入口**可点 —— 在 `module_c_mode.js` 的 `OPEN_RESEARCH_PATHS`
       （含 `creation` 与 `insight`）+ `insight.open === true`；
    3. 服务端不再有功能开关 ⇒ 端点不因配置返回 404。
    """
    html = _read("insight_research.html")
    assert "用户与内容洞察" in html
    # ⚠️ 已开放 ⇒ 不再标注未开放横幅
    assert "尚未对用户开放" not in html
    # ⚠️ P4：聊天式工作空间的基本骨架
    assert 'id="btnSend"' in html
    assert 'id="chatLog"' in html
    assert 'id="userInput"' in html
    # 不得复用创作研究的页面
    assert "topic_research.html" not in html


def test_topic_research_creates_session_with_creation_path():
    """⚠️ 模块 C（P1）：创作研究建会话时**显式**带上 `research_path: 'creation'`。

    这是决策 1 允许的「必要兼容性接线」——
    业务流程与用户可见行为不变，只是把路径写明。
    """
    html = _read("topic_research.html")
    assert "research_path: 'creation'" in html


def test_topic_research_handoff_cta_to_generate():
    html = _read("topic_research.html")
    assert "btnGoCreate" in html
    assert "create_mode=assisted" in html
    assert "handoff_id=" in html
    assert "去写稿" in html
    assert "解析失败" in html
    assert "不会进入写稿" in html or "不会跳转" in html
    assert "data-chat-action=\"targeted-crawl\"" in html
    assert "data-chat-action=\"skip-to-write\"" in html
    assert "materialChat" in html or "material-chat" in html
    assert "aligned_intent_context" in _read("generate.html")
    assert "conversation_context" in html


def test_generate_delivery_diag_missing_status_not_ok():
    """缺失 delivery_diag_status 不得视觉等同 ok；三入口共用 formatDirectWriteDoneStatus。"""
    html = _read("generate.html")
    assert "function formatDirectWriteDoneStatus" in html
    assert "材料覆盖诊断结果不可用，本次无法判断是否存在交付缺口或证据冲突。" in html
    assert "材料覆盖诊断状态未识别，不能据此判断交付是否兑现。" in html
    assert "创作方向与交付承诺的冲突仍未解决" in html
    assert "存在尚未解决的证据缺口（诊断提示，未拦截写稿）" in html
    # 三个写稿完成入口均走同一格式化函数
    assert html.count("formatDirectWriteDoneStatus(") >= 3


def test_direct_results_url_id_source_and_legacy_storage_boundary():
    """Direct 结果页：URL 是正常流程任务 ID 来源；sessionStorage 仅兼容；操作走服务端。"""
    gen = _read("generate.html")
    assert "direct_task_id=" in gen
    assert "create_mode=direct" in gen
    assert "directWriterDraft" not in gen
    assert "directCriticBox" not in gen

    results = _read("generate_results.html")
    assert "params.get('direct_task_id')" in results
    assert "sessionStorage.getItem('xhs_direct_task_id')" in results
    assert "initDirectResults(directTaskId)" in results
    assert "'/write-result'" in results
    assert "'/critic-result'" in results
    assert "'/critic-revise'" in results
    assert "'/critic-adopt'" in results
    assert "'/critic-keep'" in results
    assert "未找到生成数据" in results
    assert "任务读取失败" in results
