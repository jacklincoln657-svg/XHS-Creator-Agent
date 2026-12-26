"""CreatorReference 采集限流保护（定向测试，不启动 Playwright / 真实 LLM）。

覆盖：
1. 风控关键词命中 → 立即停止剩余采集，走既有补样流程
2. 连续失败达阈值 → 熔断停止
3. 正常采集 → 相邻两次调用间隔 ≥ 5s
4. 单篇超时 → 该篇失败，不阻塞整轮
5. 墙钟预算触顶 → 停止剩余采集
6. 未触发保护时行为与改动前一致（仍能产出 awaiting_confirmation）
7. 风控关键词复用既有实现（不另建一套）
"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

import pytest

from app.services import creator_reference_store as store
from app.services import creator_reference_service as svc
from app.services.creator_reference_limits import (
    CREF_CONSEC_FAIL_LIMIT,
    CREF_FETCH_GAP_SEC,
    CREF_NOTE_TIMEOUT_SEC,
)

NID_BASE = "64abc123def4567890abcde"
PROFILE_URL = "https://www.xiaohongshu.com/user/profile/abcabcabcabcabca"


def _patch_dirs(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "JOBS_DIR", tmp_path / "jobs")
    monkeypatch.setattr(store, "PROFILES_DIR", tmp_path / "profiles")
    monkeypatch.setattr(
        "app.services.note_bundle_store.NOTES_DIR", tmp_path / "notes"
    )
    import app.services.style_analyst as style_analyst

    monkeypatch.setattr(style_analyst.settings, "openai_api_key", "")


def _notes(n: int):
    return [
        {
            "url": f"https://www.xiaohongshu.com/explore/{NID_BASE}{i}",
            "note_id": f"{NID_BASE}{i}",
        }
        for i in range(n)
    ]


async def _fake_home(url, **kw):
    return {
        "homepage_url": url,
        "creator_id": "abcabcabcabcabca",
        "creator_name": "博主甲",
        "homepage_visit": "opened",
        "list_extract": "extracted",
        "scroll_rounds_used": 2,
        "notes": _notes(12),
        "error": None,
    }


async def _empty_async(*a, **k):
    return []


def _ok_detail(url):
    nid = url.rsplit("/", 1)[-1]
    return {
        "success": True,
        "title": f"标题{nid[-3:]}",
        "content": "这是一段足够长的正文内容，用于通过正文可用性校验，不应为空。",
        "likes": 1,
        "collects": 1,
        "comments_count": 0,
        "author": "博主甲",
        "publish_time": None,
        "url": url,
        "error": None,
    }


def _fail_detail(url, error="抓取失败"):
    return {
        "success": False,
        "title": "",
        "content": "",
        "likes": 0,
        "collects": 0,
        "comments_count": 0,
        "author": None,
        "publish_time": None,
        "url": url,
        "error": error,
    }


async def _wait_job(job_id: str, timeout: float = 20.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        job = store.load_job(job_id)
        if job and job.status not in ("queued", "running"):
            return job
        await asyncio.sleep(0.05)
    raise TimeoutError(store.load_job(job_id))


# ─────────────── 1. 风控命中 → 立即停止 ───────────────


def test_risk_control_stops_remaining_collection(tmp_path, monkeypatch):
    """命中风控 → 剩余篇目不再采集，且走既有补样流程。"""
    _patch_dirs(tmp_path, monkeypatch)
    calls = []

    async def fake_fetch(url):
        calls.append(url)
        if len(calls) == 3:
            return _fail_detail(
                url, "Xiaohongshu security block: request blocked by risk control."
            )
        return _ok_detail(url)

    monkeypatch.setattr(svc, "try_fetch_comments", _empty_async)
    monkeypatch.setattr(svc, "recall_homepage_notes", _fake_home)
    monkeypatch.setattr(svc, "fetch_note_via_playwright", fake_fetch)
    # 间隔调小，测试不真等 5s；间隔语义单独断言
    monkeypatch.setattr(svc, "CREF_FETCH_GAP_SEC", 0.01)

    async def _run():
        job = svc.create_job(PROFILE_URL, min_body_notes=5)
        return await _wait_job(job.job_id)

    final = asyncio.run(_run())

    # 命中风控后不再继续采集（总调用数应等于触发点，不超过）
    assert len(calls) == 3
    # 走既有补样流程，不新增状态
    assert final.status == "awaiting_url_supplement"
    # 必须如实记录原因，不能伪装成成功
    assert "风控" in (final.error or "")
    assert "风控" in (final.collection.coverage_notes or "")


def test_risk_control_not_misreported_as_success(tmp_path, monkeypatch):
    """风控触发时不得落到 awaiting_confirmation / succeeded。"""
    _patch_dirs(tmp_path, monkeypatch)

    async def fake_fetch(url):
        return _fail_detail(url, "blocked by risk control")

    monkeypatch.setattr(svc, "try_fetch_comments", _empty_async)
    monkeypatch.setattr(svc, "recall_homepage_notes", _fake_home)
    monkeypatch.setattr(svc, "fetch_note_via_playwright", fake_fetch)
    monkeypatch.setattr(svc, "CREF_FETCH_GAP_SEC", 0.01)

    async def _run():
        job = svc.create_job(PROFILE_URL, min_body_notes=5)
        return await _wait_job(job.job_id)

    final = asyncio.run(_run())
    assert final.status not in ("awaiting_confirmation", "succeeded")
    assert final.status == "awaiting_url_supplement"


# ─────────────── 2. 连续失败熔断 ───────────────


def test_consecutive_failures_trigger_circuit_breaker(tmp_path, monkeypatch):
    """连续失败达阈值 → 停止剩余采集。"""
    _patch_dirs(tmp_path, monkeypatch)
    calls = []

    async def fake_fetch(url):
        calls.append(url)
        return _fail_detail(url, "页面打开失败")

    monkeypatch.setattr(svc, "try_fetch_comments", _empty_async)
    monkeypatch.setattr(svc, "recall_homepage_notes", _fake_home)
    monkeypatch.setattr(svc, "fetch_note_via_playwright", fake_fetch)
    monkeypatch.setattr(svc, "CREF_FETCH_GAP_SEC", 0.01)

    async def _run():
        job = svc.create_job(PROFILE_URL, min_body_notes=5)
        return await _wait_job(job.job_id)

    final = asyncio.run(_run())

    assert len(calls) == CREF_CONSEC_FAIL_LIMIT
    assert final.status == "awaiting_url_supplement"
    assert "限流" in (final.error or "") or "失败" in (final.error or "")


def test_success_resets_consecutive_failure_counter(tmp_path, monkeypatch):
    """中间成功一次 → 连续失败计数重置，不误熔断。"""
    _patch_dirs(tmp_path, monkeypatch)
    calls = []

    async def fake_fetch(url):
        calls.append(url)
        # 失败、成功、失败、成功… 交替，不该触发连续失败熔断
        if len(calls) % 2 == 1:
            return _fail_detail(url)
        return _ok_detail(url)

    monkeypatch.setattr(svc, "try_fetch_comments", _empty_async)
    monkeypatch.setattr(svc, "recall_homepage_notes", _fake_home)
    monkeypatch.setattr(svc, "fetch_note_via_playwright", fake_fetch)
    monkeypatch.setattr(svc, "CREF_FETCH_GAP_SEC", 0.01)

    async def _run():
        job = svc.create_job(PROFILE_URL, min_body_notes=5)
        return await _wait_job(job.job_id)

    asyncio.run(_run())
    # 12 篇全部尝试过（交替成功/失败，未触发熔断 —— 熔断要求"连续"失败）
    assert len(calls) == 12


# ─────────────── 3. 请求间隔 ───────────────


def test_fetch_interval_is_applied(tmp_path, monkeypatch):
    """相邻两次抓取之间必须有间隔（≥ CREF_FETCH_GAP_SEC）。"""
    _patch_dirs(tmp_path, monkeypatch)
    stamps = []

    async def fake_fetch(url):
        stamps.append(time.monotonic())
        return _ok_detail(url)

    monkeypatch.setattr(svc, "try_fetch_comments", _empty_async)
    monkeypatch.setattr(svc, "recall_homepage_notes", _fake_home)
    monkeypatch.setattr(svc, "fetch_note_via_playwright", fake_fetch)
    # 用真实间隔常量，但只采 3 篇（3 × 5s ≈ 10s，测试可接受）
    monkeypatch.setattr(svc, "CREF_FETCH_GAP_SEC", CREF_FETCH_GAP_SEC)

    async def _run():
        job = svc.create_job(PROFILE_URL, min_body_notes=3)
        # 只让前 3 篇进入深读
        return await _wait_job(job.job_id)

    async def _home3(url, **kw):
        h = await _fake_home(url, **kw)
        h["notes"] = _notes(3)
        return h

    monkeypatch.setattr(svc, "recall_homepage_notes", _home3)

    asyncio.run(_run())

    assert len(stamps) == 3
    # 首篇不等待，其后每篇间隔 ≥ 5s
    for i in range(1, len(stamps)):
        gap = stamps[i] - stamps[i - 1]
        assert gap >= CREF_FETCH_GAP_SEC - 0.5, f"间隔 {gap:.2f}s < {CREF_FETCH_GAP_SEC}s"


def test_gap_constant_is_five_seconds():
    """间隔取值必须是 5.0（实测验证成功的值，不改成 3.0）。"""
    assert CREF_FETCH_GAP_SEC == 5.0


# ─────────────── 4. 单篇超时 ───────────────


def test_single_note_timeout_does_not_block_round(tmp_path, monkeypatch):
    """单篇卡死 → 超时算该篇失败，剩余篇目继续。"""
    _patch_dirs(tmp_path, monkeypatch)
    calls = []

    async def fake_fetch(url):
        calls.append(url)
        if len(calls) == 1:
            # 永远挂住 → 触发单篇超时
            await asyncio.sleep(999)
        return _ok_detail(url)

    monkeypatch.setattr(svc, "try_fetch_comments", _empty_async)
    monkeypatch.setattr(svc, "recall_homepage_notes", _fake_home)
    monkeypatch.setattr(svc, "fetch_note_via_playwright", fake_fetch)
    monkeypatch.setattr(svc, "CREF_FETCH_GAP_SEC", 0.01)
    monkeypatch.setattr(svc, "CREF_NOTE_TIMEOUT_SEC", 0.3)

    async def _run():
        job = svc.create_job(PROFILE_URL, min_body_notes=3)
        return await _wait_job(job.job_id)

    final = asyncio.run(_run())

    # 超时那篇之后仍继续采集了后面的篇目
    assert len(calls) > 1
    assert final.status in ("awaiting_confirmation", "awaiting_url_supplement")


# ─────────────── 5. 墙钟预算 ───────────────


def test_wall_budget_stops_remaining(tmp_path, monkeypatch):
    """墙钟预算触顶 → 停止剩余采集并如实记录。"""
    _patch_dirs(tmp_path, monkeypatch)
    calls = []

    async def fake_fetch(url):
        calls.append(url)
        await asyncio.sleep(0.05)
        return _ok_detail(url)

    monkeypatch.setattr(svc, "try_fetch_comments", _empty_async)
    monkeypatch.setattr(svc, "recall_homepage_notes", _fake_home)
    monkeypatch.setattr(svc, "fetch_note_via_playwright", fake_fetch)
    monkeypatch.setattr(svc, "CREF_FETCH_GAP_SEC", 0.01)
    monkeypatch.setattr(svc, "CREF_TOTAL_WALL_SEC", 0.12)

    async def _run():
        job = svc.create_job(PROFILE_URL, min_body_notes=2)
        return await _wait_job(job.job_id)

    final = asyncio.run(_run())

    assert len(calls) < 12
    assert final.status == "awaiting_url_supplement"
    assert "墙钟" in (final.error or "")


# ─────────────── 6. 无保护触发时行为不变 ───────────────


def test_normal_collection_unaffected(tmp_path, monkeypatch):
    """未触发保护 → 行为与改动前一致，仍产出 awaiting_confirmation。"""
    _patch_dirs(tmp_path, monkeypatch)

    async def fake_fetch(url):
        return _ok_detail(url)

    monkeypatch.setattr(svc, "try_fetch_comments", _empty_async)
    monkeypatch.setattr(svc, "recall_homepage_notes", _fake_home)
    monkeypatch.setattr(svc, "fetch_note_via_playwright", fake_fetch)
    monkeypatch.setattr(svc, "CREF_FETCH_GAP_SEC", 0.01)

    async def _run():
        job = svc.create_job(PROFILE_URL, min_body_notes=5)
        return await _wait_job(job.job_id)

    final = asyncio.run(_run())
    assert final.status == "awaiting_confirmation"
    assert final.collection.body_ok == 12
    assert final.collection.body_fail == 0


# ─────────────── 7. 复用既有风控关键词，不另建一套 ───────────────


def test_risk_markers_reused_from_existing_implementation():
    """风控判定必须复用既有实现，不得出现第二套关键词表。"""
    from app.services.research.opencli_limits import OPENCLI_RISK_CONTROL_ERROR_MARKERS

    assert svc._is_risk_control("blocked by risk control") is True
    assert svc._is_risk_control("风控拦截") is True
    assert svc._is_risk_control("captcha") is True
    assert svc._is_risk_control("访问频繁") is True
    assert svc._is_risk_control("正常内容") is False
    assert svc._is_risk_control("") is False
    assert svc._is_risk_control(None) is False
    # 关键词来源是既有常量：代码里不得出现第二份关键词表
    src = Path("app/services/creator_reference_service.py").read_text(encoding="utf-8")
    code_only = "\n".join(
        ln for ln in src.splitlines() if not ln.strip().startswith("#")
    )
    # docstring 里提及常量名是允许的（说明来源），但不能有第二份列表字面量
    assert code_only.count("OPENCLI_RISK_CONTROL_ERROR_MARKERS") <= 1
    assert "is_session_failure" in code_only
    assert len(OPENCLI_RISK_CONTROL_ERROR_MARKERS) > 0
    # 不得出现第二套关键词字面量
    for marker in ("security block", "too many requests", "访问频繁", "xsec_token"):
        assert f'"{marker}"' not in code_only, f"出现第二份关键词字面量: {marker}"


def test_every_note_has_its_own_context():
    """每篇独立 context 是有意保留的设计 —— 不得改成复用同一个 context。"""
    src = Path("app/services/creator_reference_homepage.py").read_text(encoding="utf-8")
    # fetch_note_via_playwright 保持原签名（不接收外部 context）
    assert "async def fetch_note_via_playwright(note_url: str)" in src
    # 每次调用新建 adapter（即独立 context）
    assert "PlaywrightRecallAdapter()" in src
