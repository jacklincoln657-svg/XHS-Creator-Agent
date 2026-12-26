"""S8 批次 4.5 · 方案 A：第一轮成果承接（G-1）。

⚠️ **G-1 的真正机理**（本次查明的）：
    「结束研究」按钮**只在成果视图的操作条里**
    ⇒ 第一轮 `has_result=false` ⇒ 成果入口隐藏 ⇒ **进不去成果视图**
    ⇒ **点不到「结束研究」** ⇒ **死锁** ⇒ 用户「结束研究后空手而归」。

⇒ 方案 A 的最小修复：
    ① 动作条里给第一轮加「结束研究」（复用 `closeResearch()`）
    ② 成果入口判据：第一轮 + 已结束 ⇒ 可见
    ③ `s6Results.render()` 第一轮分支：渲染「方向 + 摸底材料摘要」
    ④ 材料卡可点开追溯（复用 `openNoteById`）

⚠️ **不新造报告系统** —— 复用 `s6Results` 浮层 + 现有 `noteCardHtml`。
"""

import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

HTML = (ROOT / "static/topic_research.html").read_text(encoding="utf-8")
CORE = (ROOT / "static/js/topic_research_core.js").read_text(encoding="utf-8")


# ── ① 死锁已解：动作条有「结束研究」入口 ──────────────────────────────

def test_action_bar_has_close_research_button():
    assert 'data-chat-action="close-research"' in HTML


def test_close_research_handler_exists():
    assert "act === 'close-research'" in HTML
    assert "closeResearch();" in HTML


def test_core_exposes_show_close_research():
    assert "showCloseResearch" in CORE


def test_show_close_research_conditions():
    """⚠️ 判据必须是「第一轮 + 有材料 + 还没结束过」。"""
    i = CORE.find("const showCloseResearch")
    assert i > 0
    seg = CORE[i : i + 400]
    assert "firstRound === true" in seg
    assert "hasMaterials" in seg
    assert "!closedAt" in seg


# ── ② 成果入口：第一轮结束后可见 ──────────────────────────────────────

def test_results_entry_visible_after_first_round_closed():
    assert "firstRoundEnded" in HTML
    assert "research_closed_at" in HTML


def test_results_entry_hidden_before_close():
    """⚠️ 第一轮**没结束**时入口**仍然隐藏**（不改变既有行为）。"""
    i = HTML.find("const firstRoundEnded")
    assert i > 0
    seg = HTML[i : i + 400]
    assert "isFirstRound(session) === true && !!closedAt0" in seg


# ── ③ 第一轮成果视图渲染 ──────────────────────────────────────────────

def test_first_round_results_renderer_exists():
    assert "buildFirstRoundResultsHtml" in HTML


def test_first_round_renderer_shows_direction():
    """⚠️ 必须展示「已敲定方向」（验收②）。"""
    i = HTML.find("function buildFirstRoundResultsHtml")
    seg = HTML[i : i + 3000]
    assert "confirmed_title" in seg
    assert "confirmed_angle" in seg
    assert "你敲定的方向" in seg


def test_first_round_renderer_shows_materials():
    """⚠️ 必须展示「摸底材料」（验收②）。"""
    i = HTML.find("function buildFirstRoundResultsHtml")
    seg = HTML[i : i + 3000]
    assert "noteCardHtml" in seg
    assert "摸底材料" in seg


def test_first_round_renderer_does_not_show_findings():
    """⚠️ 第一轮**没有正式结论** ⇒ 不得展示 Findings。"""
    i = HTML.find("function buildFirstRoundResultsHtml")
    seg = HTML[i : i + 3000]
    assert "buildFindingsHtml" not in seg
    assert "buildFindingsModel" not in seg


def test_first_round_branch_in_s6_results_render():
    """⚠️ `s6Results.render()` 必须走第一轮分支（而不是空态）。"""
    i = HTML.find("if (!topic || !topic.has_result) {")
    # ⚠️ 窗口 800 太窄：第一轮分支现在**还要**插操作条（方案 A 修正）
    #    ⇒ `buildFirstRoundResultsHtml` 被推出了窗口。放宽到 2000。
    seg = HTML[i : i + 2000]
    assert "buildFirstRoundResultsHtml" in seg
    assert "isFirstRound(session) === true" in seg


def test_first_round_results_view_has_action_bar():
    """⚠️ **S8 批次 4.5 · 方案 A 修正（2026-12-01）**：
    第一轮成果视图**必须**有操作条（结束研究 / 重新打开）。

    ## 为什么

    第一轮按设计没有正式 Findings ⇒ 若没有操作条：
    - 用户**没法「结束研究」**（批次 4 出口① 在第一轮失效）
    - 已结束研究后**没法「重新打开会话继续研究」**（出口② 失效）
    ⇒ 与方案 A「结束研究后能回看成果」的初衷**自相矛盾**。
    """
    assert "function buildResultsActionBar()" in HTML
    i = HTML.find("if (isFirstRound(session) === true) {")
    assert i != -1, "第一轮分支不存在"
    seg = HTML[i : i + 1200]
    assert "buildResultsActionBar" in seg, "第一轮分支**未**使用操作条"


def test_action_bar_shared_by_both_rounds():
    """⚠️ 操作条**只有一份实现**（第二轮也复用）⇒ 不会两处漂移。"""
    assert HTML.count("buildResultsActionBar()") >= 3  # 定义 + 两处调用
    # ⚠️ 第二轮**不得**再内联一份操作条（否则会漂移）
    i = HTML.find("const bar = buildResultsActionBar();")
    assert i != -1
    seg = HTML[i : i + 400]
    assert "closeBtn2" not in seg, "第二轮仍内联旧操作条"


# ── ④ 材料可点开追溯（验收③）──────────────────────────────────────────

def test_first_round_material_clicks_bound():
    assert "bindFirstRoundMaterialClicks" in HTML
    assert "openNoteById" in HTML


def test_first_round_materials_are_clickable_not_compact():
    """⚠️ `noteCardHtml(it, i, false)` ⇒ **非 compact** ⇒ 可点开。"""
    i = HTML.find("function buildFirstRoundResultsHtml")
    seg = HTML[i : i + 3000]
    assert "noteCardHtml(it, i, false)" in seg


def test_material_click_skips_checkbox_and_links():
    """⚠️ 复选框 / 链接不触发浮层（与材料面板同口径）。"""
    i = HTML.find("function bindFirstRoundMaterialClicks")
    seg = HTML[i : i + 900]
    assert "closest('input')" in seg
    assert "closest('a')" in seg


# ── ⑤ 不得新建报告系统（方案 A 的硬约束）──────────────────────────────

def test_no_new_overlay_created():
    """⚠️ 复用 `s6Results` ⇒ **不得**新建浮层容器。"""
    assert "s6ResultsOverlay" in HTML
    # ⚠️ 不应出现第二个成果浮层
    assert HTML.count('id="s6ResultsOverlay"') == 1


def test_close_research_reuses_existing_function():
    """⚠️ 复用 `closeResearch()`（只写时间戳，不改结果）。"""
    i = HTML.find("async function closeResearch")
    seg = HTML[i : i + 700]
    assert "research_closed_at" in seg
    # ⚠️ 不得在这里改研究结果
    assert "research_topics" not in seg
