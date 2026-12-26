"""Module B 前端运行时验证（Playwright，真实浏览器执行页面 JS）。

**为什么必须有这个测试**：
旧的 `tests/test_stage5_slice_5_4.py` 只断言 `"current_direction_ids=" in html`
—— 这是**字符串包含**，发现不了「轮询重渲染把用户已选方向清空」这个真实缺陷。
本文件用真实浏览器跑页面 JS，验证：

1. `known_limits` / `error` 真的显示在页面上（后端写了必须看得见）
2. 单篇 `skip_reason` 真的显示
3. 轮询（2.5s 一次）**不会**清空用户已选方向
4. 写稿交接链接真的携带用户选择的 `current_direction_ids`
5. 状态是中文，不是英文枚举

⚠️ 全程不连真实 LLM：API 响应由 Playwright 的路由拦截提供固定 fixture。
"""

from __future__ import annotations

import json

import pytest

playwright_api = pytest.importorskip("playwright.sync_api")

BASE_URL = "http://127.0.0.1:8123"

# 一条「分析完成 + 有方向 + 有限制 + 有跳过单篇」的 fixture
ANALYSIS_FIXTURE = {
    "analysis_id": "an_test_001",
    "dataset_id": "ds_test_001",
    "account_role": "own",
    "display_label": "测试账号",
    "status": "completed",
    "created_at": "2026-12-04T00:00:00Z",
    "updated_at": "2026-12-04T00:00:00Z",
    "steps_executed": ["data_check"],
    "steps_skipped": [],
    "step_status": {
        "data_check": "completed",
        "single_note_comments": "partial",
        "content_structure": "not_applicable",
        "cross_work": "blocked",
        "claims_coverage": "missing",
    },
    "core_steps": ["data_check", "single_note_comments"],
    "optional_steps": ["content_structure", "cross_work"],
    "llm_usage": {},
    "corpus_gate": {
        "capability": "thin_data",
        "passed_for_cross_work": False,
        "body_readable": True,
        "comments_attributed": True,
        "distinct_topic_works": 1,
        "multi_direction": False,
        "reasons": ["缺项：作品数不足 3"],
    },
    "analysis_capability_notes": ["表现对照资格=不可用：未导入后台表现数据"],
    "performance_comparison_available": False,
    "known_limits": [
        "本次分析的限制一：样本作品数不足 3 篇，跨作品归纳受限。",
        "本次分析的限制二：部分作品评论不可归属。",
    ],
    "error": "",
    "followup_policy": {},
    "single_note": [
        {
            "note_id": "n_ok",
            "title": "正常分析的作品",
            "status": "success",
            "comments_used": 5,
            "comments_fetched": 5,
            "discussion_topic": "讨论主题",
            "claims": [
                {
                    "kind": "fact",
                    "text": "读者关注分级标准",
                    "evidence": [],
                    "conclusion_boundary": "",
                }
            ],
            "evidence": [],
            "sample_comments": [],
        },
        {
            "note_id": "n_skipped",
            "title": "被跳过的作品",
            "status": "skipped",
            "skip_reason": "无可用已归属评论",
            "comments_used": 0,
            "comments_fetched": 0,
            "claims": [],
            "evidence": [],
            "sample_comments": [],
        },
    ],
    "cross_work": [],
    "experience_candidates": [],
    "account_synthesis": {
        "resonance": [],
        "cross_direction_needs": [],
        "direction_needs": [],
        "disputes": [],
        "limitations": [],
        "performance_state": "-",
        "performance_note": "-",
        # ⚠️ 方向在 account_synthesis.content_directions
        #    （direction_picker.extractDirections 读的是 syn.content_directions）
        "content_directions": [
            {"direction_id": "dir_test_a", "name": "方向A"},
            {"direction_id": "dir_test_b", "name": "方向B"},
        ],
    },
    "cross_work_raw": {},
    "cross_work_call_meta": {},
}


@pytest.fixture
def page():
    """起一个真实 Chromium（用仓库已装的 Playwright，不新增依赖）。"""
    with playwright_api.sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        ctx = browser.new_context()
        pg = ctx.new_page()
        # API 拦截：所有 /api/module-b-analysis/runs/* 返回固定 fixture
        pg.route(
            "**/api/module-b-analysis/runs/**",
            lambda route: route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(ANALYSIS_FIXTURE),
            ),
        )
        pg.route(
            "**/api/own-account/datasets**",
            lambda route: route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({"datasets": []}),
            ),
        )
        pg.goto(f"{BASE_URL}/static/module_b_analysis.html", wait_until="domcontentloaded")
        yield pg
        ctx.close()
        browser.close()


def _show(page, analysis_id="an_test_001"):
    """触发页面的 show(id)（与页面内部轮询同一入口）。"""
    return page.evaluate(
        "async (id) => { await window.show(id); return true; }", analysis_id
    )


def test_known_limits_are_visible(page):
    """known_limits 必须真的显示在页面上。"""
    _show(page)
    page.wait_for_selector("#limitsBox", state="visible", timeout=5000)
    txt = page.inner_text("#limitsBox")
    assert "本次分析的限制一" in txt, f"known_limits 未显示：{txt[:300]}"
    assert "本次分析的限制二" in txt, f"known_limits 未全部显示：{txt[:300]}"


def test_error_is_visible(page):
    """error 必须显示具体原因，不能只有一个英文状态词。"""
    fixture = dict(ANALYSIS_FIXTURE)
    fixture["status"] = "blocked"
    fixture["error"] = "无可分析作品（正文与评论皆不可用）"
    page.route(
        "**/api/module-b-analysis/runs/**",
        lambda route: route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps(fixture),
        ),
    )
    _show(page)
    page.wait_for_selector("#runErrBox", state="visible", timeout=5000)
    txt = page.inner_text("#runErrBox")
    assert "无可分析作品" in txt, f"error 原因未显示：{txt[:300]}"
    # 状态不得裸露英文
    meta = page.inner_text("#meta")
    assert "blocked" not in meta, f"状态裸露英文枚举：{meta}"


def test_skip_reason_is_visible(page):
    """单篇 skip_reason 必须显示，不能看起来像正常完成。"""
    _show(page)
    page.wait_for_selector("#singleBox", timeout=5000)
    txt = page.inner_text("#singleBox")
    assert "无可用已归属评论" in txt, f"skip_reason 未显示：{txt[:400]}"
    assert "未分析原因" in txt, f"跳过原因标签未显示：{txt[:400]}"
    # 状态是中文
    assert "已跳过" in txt, f"单篇状态未中文化：{txt[:400]}"
    # ⚠️ 不能用 "skipped" in txt 断言（note_id "n_skipped" 里含这个词）；
    #    改为断言状态药丸位置没有裸英文。
    assert ">skipped<" not in (page.inner_html("#singleBox")), (
        f"单篇状态裸露英文枚举：{page.inner_html('#singleBox')[:400]}"
    )


def test_step_status_is_chinese(page):
    """分步状态（含 partial / not_applicable / claims_coverage）必须是中文。"""
    _show(page)
    page.wait_for_selector("#stepBox", timeout=5000)
    txt = page.inner_text("#stepBox")
    for en in ("partial", "not_applicable", "missing", "claims_coverage"):
        assert en not in txt, f"分步状态裸露英文 {en}：{txt[:300]}"
    assert "部分完成" in txt, f"partial 未中文化：{txt[:300]}"
    assert "不适用" in txt, f"not_applicable 未中文化：{txt[:300]}"


def test_direction_selection_survives_polling(page):
    """⭐ 核心：轮询不得清空用户已选方向。

    复现原缺陷：show() 每 2.5s 重渲染一次，若每次以 selected:[] 重建 <select>，
    用户选的方向会被抹掉，写稿链接也不带方向。
    """
    _show(page)
    page.wait_for_selector("#dirSel", timeout=5000)

    # 用户选第一个方向
    page.select_option("#dirSel", ["dir_test_a"])
    page.wait_for_timeout(200)

    # 触发一次轮询式重渲染
    _show(page)
    page.wait_for_timeout(300)

    selected = page.eval_on_selector_all(
        "#dirSel option:checked", "els => els.map(e => e.value)"
    )
    assert selected == ["dir_test_a"], f"重渲染后已选方向被清空：{selected}"

    hint = page.inner_text("#dirRelayHint")
    assert "已选 1 个方向" in hint, f"relay hint 被重置：{hint}"

    href = page.get_attribute("#dirWriteLink", "href")
    assert "current_direction_ids=" in href, f"写稿链接未携带方向：{href}"
    assert "dir_test_a" in href, f"写稿链接未携带用户选的方向 id：{href}"


def test_direction_survives_multiple_rerenders(page):
    """连续多次重渲染后方向仍在（模拟分析运行期间的连续轮询）。"""
    _show(page)
    page.wait_for_selector("#dirSel", timeout=5000)
    page.select_option("#dirSel", ["dir_test_a", "dir_test_b"])
    page.wait_for_timeout(200)

    for _ in range(3):
        _show(page)
        page.wait_for_timeout(150)

    selected = page.eval_on_selector_all(
        "#dirSel option:checked", "els => els.map(e => e.value)"
    )
    assert sorted(selected) == ["dir_test_a", "dir_test_b"], (
        f"连续重渲染后已选方向丢失：{selected}"
    )
    href = page.get_attribute("#dirWriteLink", "href")
    assert "dir_test_a" in href and "dir_test_b" in href, f"写稿链接方向不全：{href}"


def test_switching_analysis_drops_stale_direction(page):
    """换一份**没有方向**的分析记录时，不得带上旧方向。"""
    _show(page)
    page.wait_for_selector("#dirSel", timeout=5000)
    page.select_option("#dirSel", ["dir_test_a"])
    page.wait_for_timeout(200)

    # 换一份没有方向的分析
    fixture = json.loads(json.dumps(ANALYSIS_FIXTURE))
    fixture["account_synthesis"]["content_directions"] = []
    page.route(
        "**/api/module-b-analysis/runs/**",
        lambda route: route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps(fixture),
        ),
    )
    _show(page, "an_other_002")
    page.wait_for_timeout(300)

    href = page.get_attribute("#dirWriteLink", "href")
    assert "dir_test_a" not in href, f"换分析后仍携带旧方向：{href}"
