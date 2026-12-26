"""CreatorMemory 管理页前端运行时验证（Playwright，真实浏览器执行页面 JS）。

覆盖本轮修复的前端部分：

1. 自述经验明确显示「仅存档，不参与注入」
2. 自述经验**不显示**不适用的升级按钮（且后端同样强制 ⇒ 双保险）
3. 非自述经验**保留**「升级为已确立」按钮
4. 「升级为已确立」按钮请求**携带 assertion_level="established"**
   （此前不传 ⇒ 后端 400 ⇒ 按钮 100% 失败）

⚠️ 全程不连真实 LLM / 真实存储：API 响应由 Playwright 路由拦截提供固定 fixture。
"""

from __future__ import annotations

import json

import pytest

playwright_api = pytest.importorskip("playwright.sync_api")

BASE_URL = "http://127.0.0.1:8123"

CREATOR_ASSERTED_ENTRY = {
    "memory_id": "mem_creator_asserted_001",
    "owner_account_key": "sim_history_creator_001",
    "account_role": "simulated",
    "conclusion": "自述经验：先讲动机能提升追问",
    "scope_note": "仅适用于剧情分析方向",
    "scope_level": "direction",
    "direction_ids": ["dir_plot"],
    "direction_names": ["剧情分析"],
    "status": "confirmed",
    "assertion_level": "observation",
    "is_creator_asserted": True,
    "creator_rationale": "复盘 3 篇同类笔记",
    "confidence": "unknown",
    "confidence_reason": "创作者主动录入，未经证据核验",
    "evidence_refs": [],
    "counter_evidence": [],
    "limitations": ["未经核验"],
    "sources": [],
    "created_at": "2026-12-01T00:00:00Z",
    "updated_at": "2026-12-01T00:00:00Z",
}

NON_CREATOR_ENTRY = {
    "memory_id": "mem_normal_001",
    "owner_account_key": "sim_history_creator_001",
    "account_role": "simulated",
    "conclusion": "非自述经验：分级书单结构能带来具体提问",
    "scope_note": "适用于历史书单推荐",
    "scope_level": "direction",
    "direction_ids": ["dir_plot"],
    "direction_names": ["剧情分析"],
    "status": "confirmed",
    "assertion_level": "assessed",
    "is_creator_asserted": False,
    "creator_rationale": "",
    "confidence": "medium",
    "confidence_reason": "有实验评估",
    "evidence_refs": [],
    "counter_evidence": [],
    "limitations": [],
    "sources": [],
    "created_at": "2026-12-01T00:00:00Z",
    "updated_at": "2026-12-01T00:00:00Z",
}


@pytest.fixture
def page():
    with playwright_api.sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        ctx = browser.new_context()
        pg = ctx.new_page()
        pg.route(
            "**/api/creator-memory/accounts**",
            lambda route: route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(
                    {
                        "accounts": [
                            {"account_id": "sim_history_creator", "label": "内部模拟账号"}
                        ],
                        "current": "sim_history_creator",
                    }
                ),
            ),
        )
        # ⚠️ 列表接口必须**在 goto 之前**拦截 ——
        #    页面加载时就会自动 loadEntries()，晚注册会看到真实数据。
        pg.route("**/api/creator-memory/entries**", _entries_router)
        pg.goto(f"{BASE_URL}/static/creator_memory.html", wait_until="domcontentloaded")
        yield pg
        ctx.close()
        browser.close()


# 当前生效的 fixture 条目（由 _stub_entries 设置）
_STUB_ENTRIES: list = []
_STUB_CAPTURE: dict = {}


def _entries_router(route):
    """经验列表 / 审核请求的统一路由（按 URL 分流）。"""
    url = route.request.url
    if "/review" in url:
        try:
            _STUB_CAPTURE["body"] = route.request.post_data_json
        except Exception:
            _STUB_CAPTURE["body"] = route.request.post_data
        route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps({"ok": True}),
        )
        return
    body = json.dumps(
        {"bound": True, "count": len(_STUB_ENTRIES), "entries": _STUB_ENTRIES}
    )
    route.fulfill(status=200, content_type="application/json", body=body)


def _stub_entries(page, entries, capture=None):
    """设置当前生效的 fixture 条目（路由已在 fixture 里注册好）。"""
    global _STUB_ENTRIES, _STUB_CAPTURE
    _STUB_ENTRIES = entries
    _STUB_CAPTURE = capture if capture is not None else {}


def test_creator_asserted_entry_shows_archive_only_label(page):
    """自述经验必须明确显示「仅存档，不参与注入」。"""
    _stub_entries(page, [CREATOR_ASSERTED_ENTRY])
    page.evaluate("async () => { await window.loadEntries(); }")
    page.wait_for_selector("#list .mem-card", timeout=5000)
    txt = page.inner_text("#list")
    assert "仅存档，不参与注入" in txt, f"自述经验未标注仅存档：{txt[:400]}"
    assert "Writer 不可用" not in txt, f"自述经验不应显示通用不可用标签：{txt[:300]}"


def test_creator_asserted_entry_hides_upgrade_button(page):
    """纯自述经验（无实验来源）隐藏不适用的升级按钮。

    ⚠️ 后端也强制（creator_memory_review.set_assertion），这里是 UI 侧的额外保障。
    """
    _stub_entries(page, [CREATOR_ASSERTED_ENTRY])
    page.evaluate("async () => { await window.loadEntries(); }")
    page.wait_for_selector("#list .mem-card", timeout=5000)

    buttons = page.eval_on_selector_all(
        "#list button[data-act='set_assertion']",
        "els => els.map(e => ({id: e.dataset.id, level: e.dataset.level, disabled: e.disabled}))",
    )
    for b in buttons:
        if b["id"] == CREATOR_ASSERTED_ENTRY["memory_id"]:
            # 该条自述经验不应出现可用的升级按钮
            assert b["disabled"], "自述经验仍显示可用的升级按钮"


def test_creator_asserted_with_experiment_source_keeps_upgrade_button(page):
    """自述来源**已积累实验来源**时，保留「升级为已确立」按钮。

    ⚠️ 判据是**证据基础**而非「最初来自哪里」：
      established 的既有 eligibility 要求「≥2 个独立且已评估的实验来源」，
      积累到真实评估证据后，升级仍属正当 ⇒ 前端不应一刀切隐藏。
    """
    entry = json.loads(json.dumps(CREATOR_ASSERTED_ENTRY))
    entry["sources"] = [
        {
            "source_kind": "experiment",
            "source_id": "exp_1",
            "experiment_status": "evaluated",
            "experiment_conclusion": "effective",
            "direction_ids": ["dir_plot"],
            "followup_note_ids": ["f1"],
        }
    ]
    _stub_entries(page, [entry])
    page.evaluate("async () => { await window.loadEntries(); }")
    page.wait_for_selector("#list .mem-card", timeout=5000)

    buttons = page.eval_on_selector_all(
        "#list button[data-act='set_assertion']",
        "els => els.map(e => ({id: e.dataset.id, level: e.dataset.level, disabled: e.disabled}))",
    )
    mine = [b for b in buttons if b["id"] == entry["memory_id"]]
    assert mine, "有实验来源的自述经验，升级按钮被误删"
    assert not mine[0]["disabled"], "有实验来源的自述经验，升级按钮被误禁用"


def test_non_creator_entry_keeps_upgrade_button(page):
    """非自述经验**保留**「升级为已确立」按钮（不得一刀切隐藏）。"""
    _stub_entries(page, [NON_CREATOR_ENTRY])
    page.evaluate("async () => { await window.loadEntries(); }")
    page.wait_for_selector("#list .mem-card", timeout=5000)

    buttons = page.eval_on_selector_all(
        "#list button[data-act='set_assertion']",
        "els => els.map(e => ({id: e.dataset.id, level: e.dataset.level, disabled: e.disabled}))",
    )
    mine = [b for b in buttons if b["id"] == NON_CREATOR_ENTRY["memory_id"]]
    assert mine, "非自述经验的升级按钮被误删"
    assert not mine[0]["disabled"], "非自述经验的升级按钮被禁用"


def test_upgrade_button_sends_assertion_level(page):
    """⭐ 核心：「升级为已确立」必须携带 assertion_level="established"。

    ⚠️ 此前前端只发 {action, review_note, reviewed_by}，
    后端 review.py 拿到 None ⇒ 「非法断言强度：None」⇒ 必然 400。
    """
    captured = {}
    _stub_entries(page, [NON_CREATOR_ENTRY], capture=captured)

    page.evaluate("async () => { await window.loadEntries(); }")
    page.wait_for_selector("#list .mem-card", timeout=5000)

    page.click(
        f"#list button[data-act='set_assertion'][data-id='{NON_CREATOR_ENTRY['memory_id']}']"
    )
    page.wait_for_timeout(600)

    body = captured.get("body")
    assert body, "未捕获到审核请求"
    if isinstance(body, str):
        body = json.loads(body)
    assert body.get("action") == "set_assertion", f"动作不对：{body}"
    assert body.get("assertion_level") == "established", (
        f"升级请求缺少 assertion_level（会 400）：{body}"
    )
