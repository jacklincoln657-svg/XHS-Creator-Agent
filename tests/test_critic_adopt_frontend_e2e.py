# -*- coding: utf-8 -*-
"""P0 BROWSER_E2E：只验前端「采用改良版」替换链路。审稿接口用确定性 mock，不测 Critic 质量。"""
from __future__ import annotations

import json
import os

import pytest
from playwright.sync_api import sync_playwright

BASE = os.environ.get("XHS_E2E_BASE", "http://127.0.0.1:8012")
STORE_KEY = "xhs_generate_result"
PUBLISH_KEY = "xhs_publish_item"
A_MARKER = "A_ORIGINAL_MARKER"
B_MARKER = "B_REVISED_MARKER"

TEST_PAYLOAD = {
    "create_mode": "direct",
    "images_requested": False,
    "prepared_results": [
        {
            "topic": {"title": "P0采用链路夹具", "reason": "e2e"},
            "content": {
                "title": "原稿标题 " + A_MARKER,
                "body": "原稿正文 " + A_MARKER,
                "hashtags": ["测试"],
                "cta": "",
            },
            "display": {
                "title": "原稿标题 " + A_MARKER,
                "body": "原稿正文 " + A_MARKER,
                "tags": ["测试"],
            },
            "prepare_result": {
                "mcp_args": {
                    "title": "原稿标题 " + A_MARKER,
                    "content": "原稿正文 " + A_MARKER,
                    "tags": ["测试"],
                }
            },
        }
    ],
}

CRITIC_MOCK = {
    "draft_a": {"title": "原稿标题 " + A_MARKER, "body": "原稿正文 " + A_MARKER},
    "draft_b": {"title": "改良标题 " + B_MARKER, "body": "改良正文 " + B_MARKER},
    "critic": {
        "overall": "revise",
        "summary": "P0 mock：强制给出显著不同的 B",
        "issues": [
            {
                "quote": A_MARKER,
                "issue_type": "stiff_citation",
                "severity": "must_fix",
                "reason": "mock",
                "material_support": "",
                "suggested_fix": "换成 B",
            }
        ],
    },
    "revise": {
        "change_summary": "P0 mock 替换为 B",
        "accepted_issue_quotes": [A_MARKER],
        "rejected_issue_quotes": [],
        "skipped": False,
    },
    "revised": True,
    "changed": True,
    "adopted_ready": True,
}


def _server_up() -> bool:
    try:
        import urllib.request

        urllib.request.urlopen(BASE + "/static/generate_results.html", timeout=3)
        return True
    except Exception:
        return False


@pytest.mark.skipif(not _server_up(), reason="8012 未启动，跳过 BROWSER_E2E")
def test_adopt_revised_draft_replaces_current_state():
    captured = {"feishu": None}
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            viewport={"width": 1100, "height": 900},
            permissions=["clipboard-read", "clipboard-write"],
        )
        page = context.new_page()
        page.add_init_script(
            """
            (() => {
              if (sessionStorage.getItem('__P0_SEEDED')) return;
              sessionStorage.setItem('__P0_SEEDED', '1');
              window.__P0_PREV_RESULT = localStorage.getItem(%s);
              window.__P0_PREV_PUBLISH = localStorage.getItem(%s);
              localStorage.setItem(%s, %s);
            })();
            """
            % (
                json.dumps(STORE_KEY),
                json.dumps(PUBLISH_KEY),
                json.dumps(STORE_KEY),
                json.dumps(json.dumps(TEST_PAYLOAD, ensure_ascii=False)),
            )
        )

        def handle_critic(route):
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(CRITIC_MOCK, ensure_ascii=False),
            )

        def handle_feishu(route):
            captured["feishu"] = route.request.post_data
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({"ok": True}),
            )

        page.route("**/content/critic-revise", handle_critic)
        page.route("**/feishu/sync", handle_feishu)
        page.route("**/static/publish.html**", lambda route: route.fulfill(status=200, body="<html>ok</html>"))

        try:
            page.goto(BASE + "/static/generate_results.html", wait_until="domcontentloaded", timeout=30000)
            page.wait_for_selector("button[data-act='critic']", timeout=10000)
            assert A_MARKER in page.locator(".field-val.body").inner_text()
            assert B_MARKER not in page.locator(".field-val.body").inner_text()

            page.click("button[data-act='critic']")
            page.wait_for_selector("button[data-act='adopt']", timeout=10000)
            page.click("button[data-act='adopt']")
            page.wait_for_timeout(400)

            card_body = page.locator(".field-val.body").inner_text()
            card_title = page.locator(".field-val.title").inner_text()
            assert B_MARKER in card_body and B_MARKER in card_title
            assert A_MARKER not in card_body

            stored = page.evaluate("() => localStorage.getItem('xhs_generate_result')")
            stored_obj = json.loads(stored)
            item = stored_obj["prepared_results"][0]
            assert B_MARKER in item["display"]["body"]
            assert B_MARKER in item["content"]["body"]
            assert B_MARKER in item["prepare_result"]["mcp_args"]["content"]
            assert A_MARKER not in item["display"]["body"]

            page.click("button[data-act='copy']")
            page.wait_for_timeout(300)
            clip = page.evaluate("() => navigator.clipboard.readText()")
            assert B_MARKER in clip
            assert A_MARKER not in clip

            page.click("button[data-act='feishu']")
            page.wait_for_timeout(400)
            assert captured["feishu"]
            feishu_body = json.loads(captured["feishu"])
            mcp = feishu_body.get("mcp_args") or {}
            assert B_MARKER in (mcp.get("content") or "")
            assert A_MARKER not in (mcp.get("content") or "")

            page.click("button[data-act='publish']")
            page.wait_for_timeout(400)
            pub = page.evaluate("() => localStorage.getItem('xhs_publish_item')")
            pub_obj = json.loads(pub)
            assert B_MARKER in ((pub_obj.get("display") or {}).get("body") or "")
            assert B_MARKER in ((pub_obj.get("content") or {}).get("body") or "")

            page.goto(BASE + "/static/generate_results.html", wait_until="domcontentloaded", timeout=30000)
            page.wait_for_selector(".field-val.body", timeout=10000)
            again = page.locator(".field-val.body").inner_text()
            assert B_MARKER in again
            assert A_MARKER not in again
        finally:
            page.evaluate(
                """() => {
                  const prevR = window.__P0_PREV_RESULT;
                  const prevP = window.__P0_PREV_PUBLISH;
                  if (prevR == null) localStorage.removeItem('xhs_generate_result');
                  else localStorage.setItem('xhs_generate_result', prevR);
                  if (prevP == null) localStorage.removeItem('xhs_publish_item');
                  else localStorage.setItem('xhs_publish_item', prevP);
                }"""
            )
            context.close()
            browser.close()


BLOCKED_MOCK = {
    "draft_a": {"title": "原稿标题 " + A_MARKER, "body": "原稿正文 " + A_MARKER},
    "draft_b": {"title": "原稿标题 " + A_MARKER, "body": "原稿正文 " + A_MARKER},
    "critic": {
        "overall": "revise",
        "summary": "对照表未完成且证据不足",
        "issues": [
            {
                "quote": A_MARKER,
                "issue_type": "completeness",
                "severity": "must_fix",
                "reason": "缺少对照结构",
                "material_support": "不足",
                "suggested_fix": "先补材料",
            }
        ],
    },
    "revise": {
        "change_summary": "核心交付所需证据不足，未生成可采用的改良稿。",
        "accepted_issue_quotes": [],
        "rejected_issue_quotes": [],
        "skipped": True,
    },
    "revised": False,
    "changed": False,
    "adopted_ready": False,
    "review_status": "BLOCKED_NEEDS_EVIDENCE",
    "completeness": {
        "applies": True,
        "core_met": False,
        "evidence_sufficient": False,
        "missing_requirements": ["缺少对照表/对照结构"],
        "missing_evidence": ["材料未出现「纸人」"],
    },
}


@pytest.mark.skipif(not _server_up(), reason="8012 未启动，跳过 BROWSER_E2E")
def test_blocked_review_hides_adopt_and_keeps_original():
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(viewport={"width": 1100, "height": 900})
        page = context.new_page()
        page.add_init_script(
            """
            (() => {
              if (sessionStorage.getItem('__P0_SEEDED')) return;
              sessionStorage.setItem('__P0_SEEDED', '1');
              window.__P0_PREV_RESULT = localStorage.getItem(%s);
              localStorage.setItem(%s, %s);
            })();
            """
            % (
                json.dumps(STORE_KEY),
                json.dumps(STORE_KEY),
                json.dumps(json.dumps(TEST_PAYLOAD, ensure_ascii=False)),
            )
        )
        page.route(
            "**/content/critic-revise",
            lambda route: route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(BLOCKED_MOCK, ensure_ascii=False),
            ),
        )
        try:
            page.goto(BASE + "/static/generate_results.html", wait_until="domcontentloaded", timeout=30000)
            page.wait_for_selector("button[data-act='critic']", timeout=10000)
            page.click("button[data-act='critic']")
            page.wait_for_selector(".critic-box.show", timeout=10000)
            assert page.locator("button[data-act='adopt']").count() == 0
            status = page.locator(".critic-box.show").get_attribute("data-review-status")
            assert status == "BLOCKED_NEEDS_EVIDENCE"
            body = page.locator(".field-val.body").inner_text()
            assert A_MARKER in body
            assert B_MARKER not in body
            stored = json.loads(page.evaluate("() => localStorage.getItem('xhs_generate_result')"))
            assert A_MARKER in stored["prepared_results"][0]["display"]["body"]
        finally:
            page.evaluate(
                """() => {
                  const prevR = window.__P0_PREV_RESULT;
                  if (prevR == null) localStorage.removeItem('xhs_generate_result');
                  else localStorage.setItem('xhs_generate_result', prevR);
                }"""
            )
            context.close()
            browser.close()
