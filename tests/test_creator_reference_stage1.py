"""阶段 1：账号创作参考（不启动 Playwright / 真实 LLM）。"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.models.schemas import CollectionEvidence, CreatorReferenceJob, CreatorSampleRef
from app.services import creator_reference_store as store
from app.services import creator_reference_service as svc
from app.services.creator_reference_urls import (
    UrlNotAllowed,
    extract_note_urls_from_hrefs,
    parse_homepage_url,
    parse_note_url,
)
from app.services.style_analyst import build_profile, heuristic_draft


def test_homepage_url_allowlist():
    url, uid = parse_homepage_url(
        "https://www.xiaohongshu.com/user/profile/5c5a4abc000000001234abcd?xhsshare=copy"
    )
    assert uid == "5c5a4abc000000001234abcd"
    assert "xhsshare" not in url
    with pytest.raises(UrlNotAllowed):
        parse_homepage_url("https://example.com/user/profile/abc")
    with pytest.raises(UrlNotAllowed):
        parse_homepage_url("https://www.xiaohongshu.com/explore/aaaaaaaaaaaaaaaa")
    with pytest.raises(UrlNotAllowed):
        parse_homepage_url("javascript:alert(1)")


def test_note_url_allowlist_and_href_extract():
    url, nid = parse_note_url(
        "https://www.xiaohongshu.com/explore/64abc123def4567890abcdef?xsec_token=tok&xhsshare=1"
    )
    assert nid == "64abc123def4567890abcdef"
    assert "xsec_token=tok" in url
    assert "xhsshare" not in url
    rows = extract_note_urls_from_hrefs(
        [
            "/explore/64abc123def4567890abcdef",
            "https://evil.example/explore/64abc123def4567890abcdef",
            "/search_result?keyword=foo",
            "https://www.xiaohongshu.com/discovery/item/64abc123def4567890abcdee",
            "/explore/64abc123def4567890abcdef",
            "/user/profile/6748a164000000001d02d70a/64abc123def4567890abcdef?xsec_token=tok&xsec_source=pc_user",
        ]
    )
    assert [r["note_id"] for r in rows] == [
        "64abc123def4567890abcdef",
        "64abc123def4567890abcdee",
    ]
    assert "xsec_token=tok" in rows[0]["url"]


def test_store_job_and_profile_versions(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "JOBS_DIR", tmp_path / "jobs")
    monkeypatch.setattr(store, "PROFILES_DIR", tmp_path / "profiles")
    job = CreatorReferenceJob(
        job_id="j1",
        homepage_url="https://www.xiaohongshu.com/user/profile/abcabcabcabcabca",
        status="queued",
    )
    store.save_job(job)
    loaded = store.load_job("j1")
    assert loaded and loaded.status == "queued"
    samples = [
        CreatorSampleRef(
            note_id="n1",
            url="https://www.xiaohongshu.com/explore/64abc123def4567890abcdef",
            source="homepage_list",
            body_ok=True,
            title="标题A",
        )
    ]
    profile = build_profile(
        profile_id="p1",
        homepage_url=job.homepage_url,
        creator_id="abcabcabcabcabca",
        creator_name="测试博主",
        samples=samples,
        collection=CollectionEvidence(body_ok=1, homepage_visit="opened", list_extract="extracted"),
        bodies={"n1": "这是一段机制解释正文"},
        profile_name="我的参考卡",
        use_llm=False,
    )
    store.save_profile(profile)
    again = store.load_profile("p1")
    assert again.profile_name == "我的参考卡"
    assert again.creator_name == "测试博主"
    bumped = store.save_profile(
        again.model_copy(update={"profile_name": "改名卡"}), bump_version=True
    )
    assert bumped.version == 2
    assert store.load_profile("p1", version=1).profile_name == "我的参考卡"


def test_heuristic_lenses_and_anti_copy():
    samples = [
        CreatorSampleRef(
            note_id=f"n{i}",
            url=f"https://www.xiaohongshu.com/explore/{'a'*20}{i}",
            title=f"选题{i}",
            source="homepage_list",
            body_ok=True,
        )
        for i in range(3)
    ]
    d = heuristic_draft(samples)
    profile = build_profile(
        profile_id="p2",
        homepage_url="https://www.xiaohongshu.com/user/profile/abcabcabcabcabca",
        creator_id="abcabcabcabcabca",
        creator_name=None,
        samples=samples,
        collection=CollectionEvidence(body_ok=3),
        use_llm=False,
    )
    assert {x.priority for x in profile.research_lens} >= {
        "default_primary",
        "default_secondary",
        "default_avoid",
    }
    assert "原文句子" in "".join(profile.anti_copy.must_not_copy)
    assert profile.discussion_signals.limitations
    assert d.overall_confidence in ("unknown", "low")


def _patch_dirs(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "JOBS_DIR", tmp_path / "jobs")
    monkeypatch.setattr(store, "PROFILES_DIR", tmp_path / "profiles")
    monkeypatch.setattr(
        "app.services.note_bundle_store.NOTES_DIR", tmp_path / "notes"
    )
    import app.services.style_analyst as style_analyst

    monkeypatch.setattr(style_analyst.settings, "openai_api_key", "")


async def _wait_job(job_id: str, timeout: float = 8.0) -> CreatorReferenceJob:
    deadline = time.time() + timeout
    while time.time() < deadline:
        job = store.load_job(job_id)
        if job and job.status not in ("queued", "running"):
            return job
        await asyncio.sleep(0.05)
    raise TimeoutError(store.load_job(job_id))


async def _empty_async(*a, **k):
    return []


def test_job_empty_homepage_asks_supplement(tmp_path, monkeypatch):
    _patch_dirs(tmp_path, monkeypatch)

    async def fake_home(url, **kw):
        return {
            "homepage_url": url,
            "creator_id": "abcabcabcabcabca",
            "creator_name": "博主甲",
            "homepage_visit": "opened",
            "list_extract": "empty",
            "scroll_rounds_used": 2,
            "notes": [],
            "error": "没有抽到笔记链接",
        }

    monkeypatch.setattr(svc, "recall_homepage_notes", fake_home)

    async def _run():
        job = svc.create_job(
            "https://www.xiaohongshu.com/user/profile/abcabcabcabcabca",
            min_body_notes=5,
        )
        final = await _wait_job(job.job_id)
        assert final.status == "awaiting_url_supplement"
        assert final.homepage_visit == "opened"
        assert final.list_extract == "empty"

    asyncio.run(_run())


def test_job_enough_samples_to_draft(tmp_path, monkeypatch):
    _patch_dirs(tmp_path, monkeypatch)
    nid_base = "64abc123def4567890abcde"
    notes = [
        {
            "url": f"https://www.xiaohongshu.com/explore/{nid_base}{i}",
            "note_id": f"{nid_base}{i}",
        }
        for i in range(5)
    ]

    async def fake_home(url, **kw):
        return {
            "homepage_url": url,
            "creator_id": "abcabcabcabcabca",
            "creator_name": "博主甲",
            "homepage_visit": "opened",
            "list_extract": "extracted",
            "scroll_rounds_used": 3,
            "notes": notes,
            "error": None,
        }

    async def fake_fetch(note_url: str):
        return {
            "success": True,
            "title": "机制帖",
            "content": "正文解释因果" * 8,
            "likes": 10,
            "collects": 1,
            "comments_count": 0,
            "author": "博主甲",
            "publish_time": None,
            "url": note_url,
            "error": None,
        }

    monkeypatch.setattr(svc, "try_fetch_comments", _empty_async)
    monkeypatch.setattr(svc, "recall_homepage_notes", fake_home)
    monkeypatch.setattr(svc, "fetch_note_via_playwright", fake_fetch)
    # 采集间隔在测试里调小（间隔语义由 test_creator_reference_rate_limit.py 单独验证）
    monkeypatch.setattr(svc, "CREF_FETCH_GAP_SEC", 0.01)

    async def _run():
        job = svc.create_job(
            "https://www.xiaohongshu.com/user/profile/abcabcabcabcabca",
            min_body_notes=5,
        )
        final = await _wait_job(job.job_id)
        assert final.status == "awaiting_confirmation"
        assert final.draft_profile is not None
        assert final.collection.body_ok >= 5
        assert final.draft_profile.creator_name == "博主甲"
        saved = svc.confirm_profile(job.job_id, profile_name="甲的参考")
        assert saved.status == "confirmed"
        assert saved.profile_name == "甲的参考"
        assert store.load_job(job.job_id).status == "succeeded"

    asyncio.run(_run())


def test_login_wall_fails_without_keyword_search(tmp_path, monkeypatch):
    _patch_dirs(tmp_path, monkeypatch)

    async def fake_home(url, **kw):
        return {
            "homepage_url": url,
            "creator_id": "abcabcabcabcabca",
            "creator_name": None,
            "homepage_visit": "login_wall",
            "list_extract": "not_attempted",
            "notes": [],
            "error": "登录墙",
        }

    monkeypatch.setattr(svc, "recall_homepage_notes", fake_home)

    async def _run():
        job = svc.create_job(
            "https://www.xiaohongshu.com/user/profile/abcabcabcabcabca"
        )
        final = await _wait_job(job.job_id)
        assert final.status == "failed"
        assert final.homepage_visit == "login_wall"

    asyncio.run(_run())


def test_api_rejects_bad_url_and_lists_empty(tmp_path, monkeypatch):
    _patch_dirs(tmp_path, monkeypatch)
    from app.main import app

    client = TestClient(app)
    r = client.post(
        "/api/creator-reference/jobs",
        json={"homepage_url": "https://baidu.com/"},
    )
    assert r.status_code == 400
    listed = client.get("/api/creator-reference/profiles")
    assert listed.status_code == 200
    assert listed.json()["profiles"] == []


def test_isolation_from_writer_and_rankers():
    root = Path("app")
    forbidden_files = [
        root / "services" / "research" / "prerank.py",
        root / "services" / "research" / "deeprank.py",
        root / "services" / "intent_analyzer.py",
        root / "api" / "routes_content.py",
        root / "api" / "routes_research_session.py",
    ]
    for p in forbidden_files:
        if not p.is_file():
            continue
        text = p.read_text(encoding="utf-8")
        assert "creator_reference" not in text
        assert "StyleAnalyst" not in text
    hp = Path("app/services/creator_reference_homepage.py").read_text(encoding="utf-8")
    assert "_recall_cards" not in hp
    assert "search_result?keyword" not in hp


def test_user_edits_cannot_clobber_samples(tmp_path, monkeypatch):
    _patch_dirs(tmp_path, monkeypatch)
    samples = [
        CreatorSampleRef(
            note_id="n1",
            url="https://www.xiaohongshu.com/explore/64abc123def4567890abcdef",
            source="homepage_list",
            body_ok=True,
            title="原样本",
        )
    ]
    profile = build_profile(
        profile_id="p-edit",
        homepage_url="https://www.xiaohongshu.com/user/profile/abcabcabcabcabca",
        creator_id="abcabcabcabcabca",
        creator_name="博主",
        samples=samples,
        collection=CollectionEvidence(body_ok=1),
        profile_name="原名",
        use_llm=False,
    )
    store.save_profile(profile)
    updated = svc.update_confirmed_profile(
        "p-edit",
        {
            "domain": "用户改过的领域",
            "samples": [],
            "collection": {"body_ok": 99},
            "profile_id": "hijack",
        },
        profile_name="用户改名",
    )
    assert updated.version == 2
    assert updated.domain == "用户改过的领域"
    assert updated.profile_name == "用户改名"
    assert updated.profile_id == "p-edit"
    assert len(updated.samples) == 1
    assert updated.samples[0].title == "原样本"
    assert updated.collection.body_ok == 1
    assert store.load_profile("p-edit", version=1).profile_name == "原名"


def test_editor_page_sends_profile_on_confirm_and_save():
    html = Path("static/creator_reference.html").read_text(encoding="utf-8")
    assert 'id="editorCard"' in html
    assert "collectEdits" in html
    assert "profile: edits" in html
    assert "保存为新版本" in html
    assert "打开并编辑" in html
    assert "未知项" in html
    assert "评论文本" in html
    assert 'id="confirmBtn"' in html
    assert "xhs_creator_reference" in html
