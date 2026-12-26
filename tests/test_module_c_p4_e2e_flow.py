# -*- coding: utf-8 -*-
"""模块 C · P4：**真实业务入口**端到端集成测试（stub 外部 LLM / 外部采集）。

## 这份测试要证明什么（且只证明这些）

**验收标准（收紧为一句）**：

> 一个用户从空白页面开始提出探索问题，系统能够完成采集并生成一份有证据的社区洞察报告；
> 用户可以围绕报告继续追问，刷新页面后还能恢复这段探索。

## ⛔ 硬约束（来自 P4 修复指令）

1. **禁止手工构造已经包含 `exploration_report` 的 session** ——
   报告必须由真实编排链路生成。
   ⇒ 本文件**不**调用 `patch_session({"exploration_report": ...})`。
2. **不能绕过真实 API 和业务编排入口** ——
   全部经由 `TestClient` 打真实路由。
3. **只把外部动作替换为可控实现** ——
   - 外部 LLM（意图分析 + 洞察综合）⇒ stub
   - 外部采集（Playwright / OpenCLI / 小红书）⇒ stub `XHSCrawler`
   ⚠️ **不** stub 整个路由、**不** stub `submit_crawl_run_from_preview`、
      **不** stub 任务创建 / 状态机 / 材料同步 / 报告编排。

## 注入点说明（为什么 stub `XHSCrawler` 是"只替换外部采集动作"）

```
POST /local-crawl/runs
  └─ submit_crawl_run_from_preview(...)          ← 真实
       └─ _schedule_run(...)                     ← 真实（任务创建 + 状态机）
            └─ _execute_run(...)                  ← 真实
                 └─ XHSCrawler(...).crawl()      ← ★ 只有这一层被替换
```

⇒ 保留：路由、参数校验、preview 消费、指纹校验、run 创建、状态流转、
结果落盘、Bundle 写入、材料同步、报告编排、消息落盘。
⇒ 只绕过：外网 HTTP / Playwright 抓取。

⚠️ 替身**必须写 NoteBundle** —— Bundle 是采集的**产物**
（真实链路里由 `XHSCrawler` 内部 `upsert_from_fetch` 写），
不写它则 `load_bundle` 读不到材料 ⇒ 报告必然为空。
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Dict, List

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


# ── 测试数据（**夹具**，不是"手工构造报告"）────────────────────────────────

#: 两篇笔记的正文 + 评论（供证据摘录逐字回溯）
#:
#: ⚠️ **note_id 必须是小红书真实形态**（16 位以上纯字母数字）。
#:    `extract_note_id` 用 `_NOTE_ID_RE = (?:explore|discovery/item|search_result)/([a-zA-Z0-9]+)`
#:    ⇒ URL 里的下划线会**截断** id（`e2e_note_01` → `e2e`），
#:    纯 id 也会走 hash 兜底 ⇒ Bundle 路径与 material_refs 对不上。
#:    ⇒ 这里用**真实形态**的 id（避免夹具本身制造假故障）。
_FIXTURE_NOTES = [
    {
        "note_id": "65a1b2c3d4e5f601",
        "title": "独居第三年的出租屋",
        "content": "搬进这间出租屋的第一年，我以为最难的是钱。后来才发现，最难的是安静。"
                   "楼下每晚十点准时装修，我连电话都听不清。",
        "author": "小林",
        "comments": [
            "固定做饭时间之后，我的作息反而变规律了。",
            "隔音真的是大问题，我买过隔音棉，但只能挡住一部分。",
        ],
        "likes": 120,
        "collects": 30,
        "comments_count": 2,
    },
    {
        "note_id": "65a1b2c3d4e5f602",
        "title": "生病那两天没人问",
        "content": "发烧到三十九度那天，我一个人躺在出租屋，第一次认真想过要不要回老家。",
        "author": "阿远",
        "comments": [
            "独居生病最怕的是没人知道，我后来让同事知道我住哪。",
        ],
        "likes": 80,
        "collects": 12,
        "comments_count": 1,
    },
]


def _install_storage(monkeypatch, tmp_path):
    """隔离存储目录（会话 / run / preview / Bundle）。

    ⚠️ 同时**关闭下游素材准入门槛**：本文件的夹具只有 1-2 条评论，
    门槛本身由 `test_insight_corpus.py` 专测。
    """
    from app.services.research import handoff_store, insight_corpus, session_store
    from app.services.research.preview_store import PREVIEWS_DIR
    from app.services.research.run_store import RUNS_DIR

    sdir = tmp_path / "sessions"
    hdir = tmp_path / "handoffs"
    rdir = tmp_path / "runs"
    ndir = tmp_path / "notes"
    pdir = tmp_path / "previews"
    for d in (sdir, hdir, rdir, ndir, pdir):
        d.mkdir()

    monkeypatch.setattr(session_store, "SESSIONS_DIR", sdir)
    monkeypatch.setattr(handoff_store, "HANDOFFS_DIR", hdir)
    monkeypatch.setattr("app.services.research.run_store.RUNS_DIR", rdir)
    monkeypatch.setattr(insight_corpus, "MIN_NOTE_COMMENTS", 0)
    monkeypatch.setattr("app.services.note_bundle_store.NOTES_DIR", ndir)
    monkeypatch.setattr("app.services.research.preview_store.PREVIEWS_DIR", pdir)
    return {"sessions": sdir, "notes": ndir}


def _install_fake_crawler(monkeypatch):
    """替换**最底层**的外网采集（`XHSCrawler`）—— 其余全部走真实链路。

    ⚠️ 替身做两件事：
    1. 返回 `SearchCrawlResponse`（带 items）
    2. **写 NoteBundle**（采集的产物；不写则材料加载必然失败）
    """

    class _FakeCrawler:
        def __init__(self, request, run_id=None, on_progress=None):
            self.request = request
            self.run_id = run_id
            self.on_progress = on_progress

        async def crawl(self):
            from app.models.schemas import NoteItem, SearchCrawlResponse
            from app.services.note_bundle_store import upsert_from_fetch
            from app.services.research.run_store import write_insight_comments

            items: List[NoteItem] = []
            for n in _FIXTURE_NOTES:
                url = "https://www.xiaohongshu.com/explore/%s" % n["note_id"]
                upsert_from_fetch(
                    url=url,
                    title=n["title"],
                    raw_content=n["content"],
                    likes=n["likes"],
                    collects=n["collects"],
                    comments_count=n["comments_count"],
                    author=n["author"],
                    keyword_used=(self.request.keywords or ["测试"])[0],
                    comments=list(n["comments"]),
                    note_id=n["note_id"],
                    metrics_known=True,
                )
                items.append(
                    NoteItem(
                        title=n["title"],
                        content=n["content"],
                        likes=n["likes"],
                        favorites=n["collects"],
                        comments=n["comments_count"],
                        author=n["author"],
                        url=url,
                        keyword_used=(self.request.keywords or ["测试"])[0],
                    )
                )
            # ⚠️ 真实采集同时产出 run 侧车（`insight_comments.json`），
            #    而 A/B 两层统一从 `load_insight_corpus(run_id)` 读素材。
            #    只写 NoteBundle 不写侧车 ⇒ 材料为空，与真实链路不符。
            write_insight_comments(
                self.run_id,
                {
                    "run_id": self.run_id,
                    "params": {
                        "first_collect": 50,
                        "per_note_cap": 150,
                        "global_cap": 1000,
                    },
                    "notes": [
                        {
                            "note_id": n["note_id"],
                            "url": "https://www.xiaohongshu.com/explore/%s"
                            % n["note_id"],
                            "title": n["title"],
                            "source_keyword": (self.request.keywords or ["测试"])[0],
                            "entry": "keep",
                            "comments": list(n["comments"]),
                            "stop_reason": "no_more",
                            "collected": len(n["comments"]),
                            "body": n["content"],
                        }
                        for n in _FIXTURE_NOTES
                    ],
                    "settlement": {"kept": len(_FIXTURE_NOTES)},
                },
            )
            if self.on_progress is not None:
                self.on_progress(
                    "deep_fetch",
                    recalled=len(items),
                    preranked=len(items),
                    deep_fetched=len(items),
                )
            return SearchCrawlResponse(
                target_count=len(self.request.keywords or []),
                count=len(items),
                used_keywords=list(self.request.keywords or []),
                items=items,
                recalled=len(items),
                preranked=len(items),
                deep_fetched=len(items),
                effective_search_keywords=list(self.request.keywords or []),
                # ⚠️ `research_status="ok"` ⇒ run 终态映射为 `succeeded`
                #    （`_map_final_status`：code=="ok" 且 count>0 ⇒ succeeded）。
                research_status="ok",
            )

    monkeypatch.setattr(
        "app.services.research.run_executor.XHSCrawler", _FakeCrawler
    )
    return _FakeCrawler


def _count_crawls(monkeypatch, crawler_cls) -> Dict[str, int]:
    """给采集替身套一层**计数**，用于断言「只采集了一次」。

    ⚠️ 为什么不直接断言 `items == 2` ——
    两次采集产出的夹具内容**完全相同** ⇒ 数量断言无法区分
    「采了一次」与「采了两次」⇒ **重复采集会被掩盖**。
    ⇒ 必须**数调用次数**。
    """
    counter: Dict[str, int] = {"n": 0}
    orig = crawler_cls.crawl

    async def counted(self):
        counter["n"] += 1
        return await orig(self)

    crawler_cls.crawl = counted
    return counter


def _install_stub_llm(monkeypatch):
    """stub **外部 LLM**（意图分析 + 洞察综合）。

    ⚠️ 只替换 LLM 调用本身；brief 的**校验/门禁/落盘**全部走真实代码。
    """

    class _StubIntent:
        """意图分析的 LLM ⇒ 返回一份 ready 的洞察 brief。

        ⚠️ **必须是 Runnable** —— `analyze_intent` 用 `prompt | llm | parser` 组链。
        """

        def __init__(self):
            from langchain_core.messages import AIMessage

            self._msg = AIMessage(
                content=(
                    '{"status":"ready","assistant_reply":"我按「独居青年的真实困扰」来摸一轮。",'
                    '"subject":"独居青年的居住困扰","domain":"居住",'
                    '"task_goal":"了解独居青年在居住上的真实困扰与分歧",'
                    '"creation_goal":"","search_keywords":["独居 出租屋 隔音"],'
                    '"material_mode":"new_crawl","clarifying_question":"",'
                    '"research_request":"了解独居青年的真实困扰"}'
                )
            )

        def invoke(self, _x, *a, **kw):
            return self._msg

    from langchain_core.runnables import RunnableLambda

    monkeypatch.setattr(
        "app.services.intent_analyzer.build_intent_llm",
        lambda *a, **kw: RunnableLambda(
            lambda _x: _StubIntent().invoke(_x)
        ),
    )

    class _StubSynthesisLLM:
        """洞察综合的 LLM ⇒ 返回一份带**逐字摘录**的发现。"""

        def __init__(self):
            from langchain_core.messages import AIMessage

            self._msg = AIMessage(
                content=(
                    '{"findings":[{'
                    '"title":"隔音是首要困扰",'
                    '"observation":"在本次材料的多篇笔记中，用户反复提到隔音差是独居生活的主要困扰。",'
                    '"why":"笔记 65a1b2c3d4e5f601 正文提到楼下每晚装修，'
                    '笔记 65a1b2c3d4e5f602 的评论也提到生病时没人知道。",'
                    '"kind":"observation",'
                    '"note_ids":["65a1b2c3d4e5f601","65a1b2c3d4e5f602"],'
                    '"supporting_evidence":[{'
                    '"evidence_id":"ev_01","note_id":"65a1b2c3d4e5f601","kind":"body",'
                    '"excerpt":"楼下每晚十点准时装修，我连电话都听不清。","comment_id":null}],'
                    '"counter_evidence":[],'
                    '"claims":[{"text":"用户反复提到隔音差是独居生活的主要困扰",'
                    '"evidence_refs":["ev_01"],"polarity":"neutral"}],'
                    '"limitations":"仅覆盖 2 篇笔记的评论。"}],'
                    '"further_explorations":["可进一步了解独居者的应急支持方式"],'
                    '"creator_insights":[],'
                    '"insufficient_reason":""}'
                )
            )

        def invoke(self, _x, *a, **kw):
            return self._msg

    monkeypatch.setattr(
        "app.services.research.research_topics_service._build_llm",
        lambda *a, **kw: _StubSynthesisLLM(),
    )


def _install_stub_chat_llm(monkeypatch):
    """stub 洞察对话的 LLM。"""

    class _StubChat:
        def __init__(self):
            from langchain_core.messages import AIMessage

            self._msg = AIMessage(
                content=(
                    '{"assistant_reply":"隔音确实是首要困扰，材料里两篇笔记都提到了。",'
                    '"need_supplement":false,"supplement_keywords":[],'
                    '"supplement_reason":""}'
                )
            )

        def invoke(self, _x, *a, **kw):
            return self._msg

    from langchain_core.runnables import RunnableLambda

    monkeypatch.setattr(
        "app.services.research.insight_chat_service._build_llm",
        lambda *a, **kw: RunnableLambda(lambda _x: _StubChat().invoke(_x)),
    )


@pytest.fixture()
def insight_env(monkeypatch, tmp_path):
    """完整洞察环境（存储隔离 + 外部动作 stubbed）。"""
    dirs = _install_storage(monkeypatch, tmp_path)
    crawler_cls = _install_fake_crawler(monkeypatch)
    counter = _count_crawls(monkeypatch, crawler_cls)
    _install_stub_llm(monkeypatch)
    _install_stub_chat_llm(monkeypatch)

    from fastapi.testclient import TestClient

    from app.main import app

    yield {"client": TestClient(app), "dirs": dirs, "crawls": counter}


# ── 端到端：完整链路 ─────────────────────────────────────────────────────


def test_full_insight_journey(insight_env):
    """⭐ **完整链路**：提出问题 → 采集 → 报告 → 追问 → 刷新恢复。

    这是本次验收的**核心断言** —— 走真实 API 入口，不手工造报告。
    """
    client = insight_env["client"]

    # ── 1. 用户提出探索问题（全新会话）─────────────────────────────
    r = client.post(
        "/research-sessions/insight",
        json={"user_goal_raw": "我想了解独居青年的真实困扰"},
    )
    assert r.status_code == 200, r.text
    sid = r.json()["research_session_id"]
    assert r.json()["research_path"] == "insight"

    # ⛔ 洞察会话不落 account_id（账号定位是创作语义）
    assert not r.json().get("account_id")

    # ── 2. 意图分析（外部 LLM stub；门禁/校验走真实代码）────────────
    body = {
        "user_query": "我想了解独居青年的真实困扰",
        "research_path": "insight",
        "target_count": 5,
        "account_id": None,
        "use_creator_memory": False,
    }
    r = client.post("/local-crawl/previews", json=body)
    assert r.status_code == 200, r.text
    preview = r.json()
    assert preview["status"] == "pending"
    assert preview["research_brief"]["status"] == "ready"

    # ── 3. **brief 落盘到服务端**（A3 的核心；不落 ⇒ 报告永远出不来）──
    brief_to_save = dict(preview["research_brief"])
    brief_to_save["creation_goal"] = ""
    r = client.patch(
        f"/research-sessions/{sid}",
        json={
            "research_brief": brief_to_save,
            "stage": "brief_ready",
            "crawl_preview": {
                "preview_id": preview["preview_id"],
                "scope_fingerprint": preview["scope_fingerprint"],
                "composed_query": preview.get("composed_query") or "",
                "effective_keywords": preview.get("effective_keywords") or [],
                "scope_body": body,
                "expires_at": preview.get("expires_at"),
            },
        },
    )
    assert r.status_code == 200, r.text

    from app.services.research import session_store

    rec = session_store.load_session(sid)
    assert rec["research_brief"]["status"] == "ready"
    # ⛔ creation_goal 必须为空
    assert rec["research_brief"].get("creation_goal") == ""
    assert rec["stage"] == "brief_ready"

    # ── 4. GET 会话 ⇒ **heal 不得冲掉 stage**（A0 的核心）──────────
    r = client.get(f"/research-sessions/{sid}")
    assert r.status_code == 200, r.text
    body_got = r.json()
    assert body_got["stage"] == "brief_ready", "A0: heal 冲掉了 stage"
    assert body_got.get("crawl_preview"), "A0: heal 清掉了 crawl_preview"

    # ── 5. 发起采集（真实路由；只 stub XHSCrawler）─────────────────
    r = client.post(
        "/local-crawl/runs",
        json={
            "preview_id": preview["preview_id"],
            "scope_fingerprint": preview["scope_fingerprint"],
            "research_path": "insight",
            "user_query": "我想了解独居青年的真实困扰",
            "scope_body": body,
        },
    )
    assert r.status_code == 200, r.text
    run_id = r.json()["run_id"]
    assert run_id

    # ⚠️ `active_run_id` 必须落盘 ⇒ 否则编排层会**自己再采集一次**
    r = client.patch(
        f"/research-sessions/{sid}",
        json={"active_run_id": run_id, "stage": "running"},
    )
    assert r.status_code == 200, r.text

    # ── 6. 等待 run 终态（真实状态机）───────────────────────────────
    import time

    # ⚠️ 终态集合：`succeeded` / `partial` 都是**成功结束**
    #    （`_map_final_status`：`partial` = 证据不足但跑完了，不是崩溃）。
    _TERMINAL = ("succeeded", "partial", "failed", "interrupted")
    deadline = time.time() + 30
    final = None
    while time.time() < deadline:
        rr = client.get(f"/local-crawl/runs/{run_id}")
        if rr.status_code == 200:
            final = rr.json()
            if final.get("status") in _TERMINAL:
                break
        time.sleep(0.05)
    assert final is not None and final.get("status") in ("succeeded", "partial"), final
    # ⛔ 不能是失败
    assert final.get("status") != "failed", final
    # ⛔ 必须真的有产物（items）
    assert final.get("count", 0) >= 2, final

    # ── 7. 执行洞察研究（**真实编排**：同步材料 + 综合 + 落盘）──────
    # ⚠️ **真实前端流程**（`finishRun`）：先调 `/sync-run-materials` 路由
    #    （把 run 的入选笔记并入 session.material_refs），再调 `/insight-research`。
    r = client.post(
        f"/research-sessions/{sid}/sync-run-materials",
        json={"run_id": run_id, "merge": True, "crawl_phase": "exploratory"},
    )
    assert r.status_code == 200, r.text
    sync_body = r.json()
    assert len(sync_body.get("items") or []) == 2, sync_body

    r = client.post(f"/research-sessions/{sid}/insight-research", json={})
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["status"] == "ok", out
    # ⚠️ 旧报告已退出：响应里不再有 `exploration_report` 字段。
    #    新报告（`report_layer.json`）的内容验证由
    #    `tests/test_insight_report_flow_integration.py` 负责（那里有完整 A/B/C 输入）。
    assert "exploration_report" not in out, out

    # ⭐⭐ **只采集了一次**（模块 C · P4 核对）：
    #    `sync-run-materials` 会清掉 `active_run_id` ⇒ 编排层若不识别
    #    「材料已同步」就会**再采一次**（浪费一次外网抓取 + 一次意图 LLM）。
    #    ⚠️ 不能用 `items == 2` 判断 —— 两次采集产物相同 ⇒ 数量断言会掩盖重复采集。
    assert insight_env["crawls"]["n"] == 1, (
        f"重复采集了 {insight_env['crawls']['n']} 次"
    )
    assert (out.get("agent_trace") or {}).get("run_reused") is True, out.get("agent_trace")

    # ⭐ 阶段推进到 evidence_ready（A1）
    rec = session_store.load_session(sid)
    assert rec["stage"] == "evidence_ready", rec["stage"]
    # ⚠️ 旧报告容器**不再写入**（历史 JSON 保留，但新流程不产生它）。
    assert not rec.get("exploration_report"), "旧报告仍在写"

    # ── 8. 围绕报告继续追问 ────────────────────────────────────────
    r = client.post(
        f"/research-sessions/{sid}/insight-chat",
        json={"message": "为什么是隔音"},
    )
    assert r.status_code == 200, r.text
    chat = r.json()
    assert chat["assistant_reply"]
    # ⛔ 补采不落 pending（A6）
    rec = session_store.load_session(sid)
    assert not rec.get("insight_supplement")

    # ── 9. 刷新页面后恢复（重新 GET 会话）───────────────────────────
    r = client.get(f"/research-sessions/{sid}")
    assert r.status_code == 200, r.text
    restored = r.json()
    assert restored["research_session_id"] == sid
    assert restored["stage"] == "evidence_ready"
    # ⚠️ 刷新后旧报告容器仍为空（没有回填、没有兼容写回）。
    assert not restored.get("exploration_report")

    # ✅ 用户原话 + 助手回复都落盘了（不是只在前端内存）
    roles = [m.get("role") for m in (restored.get("messages") or [])]
    assert roles.count("user") >= 1
    assert roles.count("assistant") >= 1
    # ✅ 首条用户消息**只保存一次**
    user_texts = [
        m.get("content") for m in (restored.get("messages") or [])
        if m.get("role") == "user"
    ]
    assert user_texts.count("我想了解独居青年的真实困扰") == 1


def test_insight_research_does_not_recrawl_after_sync(insight_env):
    """⭐⭐ **回归**：sync 之后调 `/insight-research` **不得重复采集**。

    ## 缺陷背景（模块 C · P4 核对发现）

    `/research-sessions/{id}/sync-run-materials` 合并完材料后会**清掉**
    `active_run_id`。前端真实流程是 **先 sync、后 `/insight-research`** ⇒
    编排层读到 `active_run_id` 为空 ⇒ 误判「还没采过」⇒ **再采一次**
    （多一次外网抓取 + 多一次意图分析 LLM）。

    ⚠️ 原 E2E **无法发现**它 —— 两次采集的夹具产物完全相同，
    `items == 2` 的断言对「采了一次」和「采了两次」都成立。
    ⇒ 本测试**数调用次数**。
    """
    client = insight_env["client"]

    r = client.post(
        "/research-sessions/insight",
        json={"user_goal_raw": "我想了解独居青年的真实困扰"},
    )
    sid = r.json()["research_session_id"]
    body = {
        "user_query": "我想了解独居青年的真实困扰",
        "research_path": "insight",
        "target_count": 5,
        "account_id": None,
        "use_creator_memory": False,
    }
    preview = client.post("/local-crawl/previews", json=body).json()
    brief = dict(preview["research_brief"])
    brief["creation_goal"] = ""
    client.patch(
        f"/research-sessions/{sid}",
        json={
            "research_brief": brief,
            "stage": "brief_ready",
            "crawl_preview": {
                "preview_id": preview["preview_id"],
                "scope_fingerprint": preview["scope_fingerprint"],
                "composed_query": preview.get("composed_query") or "",
                "effective_keywords": preview.get("effective_keywords") or [],
                "scope_body": body,
                "expires_at": preview.get("expires_at"),
            },
        },
    )
    r = client.post(
        "/local-crawl/runs",
        json={
            "preview_id": preview["preview_id"],
            "scope_fingerprint": preview["scope_fingerprint"],
            "research_path": "insight",
            "user_query": "我想了解独居青年的真实困扰",
            "scope_body": body,
        },
    )
    run_id = r.json()["run_id"]
    client.patch(
        f"/research-sessions/{sid}",
        json={"active_run_id": run_id, "stage": "running"},
    )

    import time

    for _ in range(600):
        rr = client.get(f"/local-crawl/runs/{run_id}")
        if rr.json().get("status") in ("succeeded", "partial", "failed", "interrupted"):
            break
        time.sleep(0.05)
    assert insight_env["crawls"]["n"] == 1, insight_env["crawls"]

    # sync 会清掉 `active_run_id`（这正是缺陷的触发条件）
    client.post(
        f"/research-sessions/{sid}/sync-run-materials",
        json={"run_id": run_id, "merge": True, "crawl_phase": "exploratory"},
    )

    out = client.post(f"/research-sessions/{sid}/insight-research", json={}).json()
    assert out["status"] == "ok", out
    # ⭐ 采集次数**没有增加**
    assert insight_env["crawls"]["n"] == 1, (
        f"insight-research 又采集了一次（共 {insight_env['crawls']['n']} 次）"
    )
    assert (out.get("agent_trace") or {}).get("run_reused") is True


def test_insight_chat_context_has_no_creation_semantics(insight_env):
    """⭐ 聊天上下文**不含**创作语义（A4 的核心）。"""
    client = insight_env["client"]
    from app.services.research import insight_chat_service, session_store

    r = client.post(
        "/research-sessions/insight", json={"user_goal_raw": "独居困扰"}
    )
    sid = r.json()["research_session_id"]

    # 造一份"污染过"的会话：写入创作字段（服务端守卫会拦，但我们要验证
    # **上下文装配**本身不读它们）
    session_store.patch_session(
        sid,
        {
            "research_brief": {
                "status": "ready", "assistant_reply": "好", "subject": "独居",
                "domain": "居住", "task_goal": "了解独居困扰",
                "creation_goal": "写一篇独居题材", "search_keywords": ["独居"],
            },
            "stage": "brief_ready",
        },
    )
    # 直接改落盘文件绕过守卫（构造"最坏情况"）
    path = insight_env["dirs"]["sessions"] / (sid + ".json")
    data = session_store.load_session(sid)
    data["intent_pack"] = {
        "confirmed_title": "创作题材", "confirmed_angle": "写稿角度",
        "targeted_keywords": ["写稿词"],
    }
    data["selected_opportunity"] = {"title": "选题一"}
    path.write_text(
        __import__("json").dumps(data, ensure_ascii=False), encoding="utf-8"
    )

    captured: Dict[str, Any] = {}
    orig = insight_chat_service.run_insight_chat

    def _spy(**kwargs):
        captured["session"] = kwargs["session"]
        return orig(**kwargs)

    from app.services.research import insight_chat_service as svc

    svc.run_insight_chat = _spy
    try:
        client.post(
            f"/research-sessions/{sid}/insight-chat", json={"message": "隔音呢"}
        )
    finally:
        svc.run_insight_chat = orig

    from app.services.research.insight_context import assemble_insight_context

    ctx = assemble_insight_context(captured["session"], exclude_user_text="隔音呢")
    assert "创作目标" not in ctx
    assert "题材：" not in ctx
    assert "角度：" not in ctx
    assert "创作题材" not in ctx
    assert "写稿角度" not in ctx
    assert "选题一" not in ctx
    # ⛔ 不得出现创作容器的状态
    assert "research_topics" not in ctx
    assert "尚无研究发现" not in ctx


def test_creation_path_not_polluted_by_insight_run(insight_env):
    """⭐ 创作路径**零影响**（洞察端点拒绝创作会话）。"""
    client = insight_env["client"]

    r = client.post("/research-sessions", json={"user_goal_raw": "创作任务"})
    assert r.status_code == 200, r.text
    cid = r.json()["research_session_id"]
    assert r.json()["research_path"] == "creation"

    # 创作会话调洞察端点 ⇒ 422
    r = client.post(f"/research-sessions/{cid}/insight-research", json={})
    assert r.status_code == 422, r.text

    r = client.post(f"/research-sessions/{cid}/insight-chat", json={"message": "你好"})
    assert r.status_code == 422, r.text

    # 创作会话**没有**洞察报告容器
    from app.services.research import session_store

    rec = session_store.load_session(cid)
    assert not rec.get("exploration_report")
    assert rec.get("research_path") == "creation"


def test_insight_history_only_returns_insight_sessions(insight_env):
    """⭐ 洞察历史**只含**洞察会话（A7）。"""
    client = insight_env["client"]

    client.post("/research-sessions/insight", json={"user_goal_raw": "洞察一"})
    client.post("/research-sessions/insight", json={"user_goal_raw": "洞察二"})
    client.post("/research-sessions", json={"user_goal_raw": "创作一"})

    r = client.get("/research-sessions/insight-history")
    assert r.status_code == 200, r.text
    rows = r.json()
    assert len(rows) == 2, rows
    for row in rows:
        assert row["user_goal_raw"].startswith("洞察")

    # ⚠️ 创作侧的列表端点**行为不变**（仍返回全部）
    r = client.get("/research-sessions")
    assert r.status_code == 200, r.text
    assert len(r.json()) == 3
