"""模块 B P1：关联 / 缺失 / 部分失败 / 评论归属（不启动真实 OpenCLI）。"""

from __future__ import annotations

import asyncio
from typing import Any, Dict, List, Optional

import pytest
from fastapi.testclient import TestClient

from app.models.own_account import OwnAccountBuildRequest
from app.services import own_account_dataset_service as svc
from app.services import own_account_store as store
from app.services.own_account_match import (
    assert_comment_belongs,
    join_public_and_creator,
    summarize_matches,
)
from app.services.own_account_opencli import metric_from_raw
from app.services.own_account_urls import (
    UrlNotAllowed,
    extract_note_id,
    keep_fetch_note_url,
)


def test_keep_profile_url_not_rewritten_to_explore():
    raw = (
        "https://www.xiaohongshu.com/user/profile/69115cd90000000037030b60/"
        "6ace039c0000000015009e70?xsec_token=TOK%3D&xsec_source=pc_user&xhsshare=1"
    )
    url, nid = keep_fetch_note_url(raw)
    assert nid == "6ace039c0000000015009e70"
    assert "/user/profile/69115cd90000000037030b60/6ace039c0000000015009e70" in url
    assert "/explore/" not in url
    assert "xsec_token=TOK%3D" in url or "xsec_token=TOK=" in url
    assert "xhsshare" not in url
    with pytest.raises(UrlNotAllowed):
        keep_fetch_note_url("https://evil.example/note/1")


def test_join_by_note_id_not_title():
    public = [
        {
            "id": "aaaaaaaaaaaaaaaa",
            "title": "同一标题",
            "url": "https://www.xiaohongshu.com/user/profile/u/aaaaaaaaaaaaaaaa?xsec_token=a",
        },
        {
            "id": "bbbbbbbbbbbbbbbb",
            "title": "同一标题",
            "url": "https://www.xiaohongshu.com/user/profile/u/bbbbbbbbbbbbbbbb?xsec_token=b",
        },
    ]
    creator = [
        {"id": "aaaaaaaaaaaaaaaa", "title": "同一标题", "views": 10, "likes": 1, "collects": 0, "comments": 0},
        {"id": "cccccccccccccccc", "title": "同一标题", "views": 99, "likes": 9, "collects": 0, "comments": 0},
    ]
    rows = join_public_and_creator(public, creator)
    by_id = {r["note_id"]: r for r in rows}
    assert by_id["aaaaaaaaaaaaaaaa"]["match_status"] == "MATCHED"
    assert by_id["aaaaaaaaaaaaaaaa"]["match_method"] == "note_id"
    assert by_id["bbbbbbbbbbbbbbbb"]["match_status"] == "PUBLIC_ONLY"
    assert by_id["cccccccccccccccc"]["match_status"] == "CREATOR_ONLY"
    # 禁止因标题相同而把 b 和 c 合并
    assert by_id["bbbbbbbbbbbbbbbb"]["creator"] is None
    assert by_id["cccccccccccccccc"]["public"] is None
    summary = summarize_matches(rows)
    assert summary["MATCHED"] == 1
    assert summary["PUBLIC_ONLY"] == 1
    assert summary["CREATOR_ONLY"] == 1


def test_missing_metric_not_zero():
    m = metric_from_raw("impressions", "-", source="creator_note_detail", read_at="t")
    assert m["value"] is None
    assert m["presence"] == "unavailable"
    m0 = metric_from_raw("collects", 0, source="creator_notes", read_at="t")
    assert m0["value"] == 0.0
    assert m0["presence"] == "present"
    mempty = metric_from_raw("views", None, source="creator_notes", read_at="t")
    assert mempty["value"] is None
    assert mempty["presence"] == "missing"


def test_comment_attribution():
    ok, _ = assert_comment_belongs(
        requested_note_id="aaaaaaaaaaaaaaaa",
        comment={"text": "hi", "author": "x"},
    )
    assert ok
    bad, reason = assert_comment_belongs(
        requested_note_id="aaaaaaaaaaaaaaaa",
        comment={"text": "hi", "note_id": "bbbbbbbbbbbbbbbb"},
    )
    assert not bad
    assert "mismatch" in reason


class FakeOpenCLI:
    def __init__(self, *, fail_comments_for: str | None = None):
        self.fail_comments_for = fail_comments_for

    async def aclose(self) -> None:
        return None

    async def fetch_note_author(self, note_url: str) -> str:
        return "林檎"

    async def whoami(self) -> Dict[str, Any]:
        return {"username": "林檎", "logged_in": True}

    async def list_public_notes(
        self,
        user_id: str,
        *,
        limit: int = 5,
        note_type: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        rows = [
            {
                "id": "6ace039c0000000015009e70",
                "title": "A",
                "likes": "4",
                "url": (
                    "https://www.xiaohongshu.com/user/profile/"
                    f"{user_id}/6ace039c0000000015009e70?xsec_token=A&xsec_source=pc_user"
                ),
            },
            {
                "id": "6ac84fb1000000001a02b3d0",
                "title": "B",
                "likes": "71",
                "url": (
                    "https://www.xiaohongshu.com/user/profile/"
                    f"{user_id}/6ac84fb1000000001a02b3d0?xsec_token=B&xsec_source=pc_user"
                ),
            },
            {
                "id": "6ac368e8000000001802c2f1",
                "title": "C",
                "likes": "8",
                "url": (
                    "https://www.xiaohongshu.com/user/profile/"
                    f"{user_id}/6ac368e8000000001802c2f1?xsec_token=C&xsec_source=pc_user"
                ),
            },
        ][:limit]
        if note_type:
            want = str(note_type).strip().lower()
            rows = [r for r in rows if str(r.get("type") or "").strip().lower() == want]
        return rows

    async def list_creator_notes(self, *, limit: int = 5) -> List[Dict[str, Any]]:
        return [
            {
                "id": "6ace039c0000000015009e70",
                "title": "",
                "date": "2026年10月13日",
                "views": 170,
                "likes": 4,
                "collects": 0,
                "comments": 1,
            },
            {
                "id": "6ac84fb1000000001a02b3d0",
                "title": "",
                "date": "2026年10月09日",
                "views": 26205,
                "likes": 71,
                "collects": 24,
                "comments": 95,
            },
            {
                "id": "6ac368e8000000001802c2f1",
                "title": "碎碎念帖",
                "date": "2026年10月05日",
                "views": 488,
                "likes": 8,
                "collects": 0,
                "comments": 17,
            },
        ][:limit]
        if note_type:
            want = str(note_type).strip().lower()
            rows = [r for r in rows if str(r.get("type") or "").strip().lower() == want]
        return rows

    async def fetch_note(self, note_url: str) -> Dict[str, Any]:
        nid = extract_note_id(note_url)
        assert "/explore/" not in note_url
        return {
            "success": True,
            "title": "t-" + nid[-4:],
            "content": "body-" + nid[-4:],
            "author": "林檎",
            "likes": 1,
            "collects": 0,
            "comments": 1,
            "tags": None,
            "raw": {},
            "error": None,
            "error_code": None,
        }

    async def fetch_comments(self, note_url: str, *, limit: int = 20) -> Dict[str, Any]:
        nid = extract_note_id(note_url)
        if self.fail_comments_for and nid == self.fail_comments_for:
            return {
                "success": False,
                "comments": [],
                "error": "simulated_fail",
                "error_code": "command",
            }
        return {
            "success": True,
            "comments": [
                {"author": "u1", "text": f"cmt for {nid[-4:]}", "likes": 0, "userId": "x"}
            ],
            "error": None,
            "error_code": None,
        }

    async def creator_note_detail(self, note_id: str) -> Dict[str, Any]:
        return {"success": True, "rows": [], "error": None}


def test_build_dataset_partial_comment_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "DATASETS_DIR", tmp_path / "datasets")
    req = OwnAccountBuildRequest(
        homepage_url="https://www.xiaohongshu.com/user/profile/69115cd90000000037030b60",
        max_notes=3,
        comment_limit=5,
        fetch_body=True,
        fetch_comments=True,
    )
    client = FakeOpenCLI(fail_comments_for="6ac368e8000000001802c2f1")
    ds = asyncio.run(svc.build_dataset(req, client=client, pause_sec=0))
    assert ds.status in ("partial", "completed")
    assert len(ds.works) == 3
    by = {w.note_id: w for w in ds.works}
    assert by["6ace039c0000000015009e70"].match_status == "MATCHED"
    assert by["6ace039c0000000015009e70"].body_status == "success"
    assert by["6ace039c0000000015009e70"].comments_status == "success"
    assert by["6ac368e8000000001802c2f1"].comments_status == "failed"
    # 评论失败不丢正文与指标
    assert by["6ac368e8000000001802c2f1"].body_status == "success"
    views = [
        m
        for m in by["6ac368e8000000001802c2f1"].metrics
        if m.name == "views" and m.source == "creator_notes"
    ]
    assert views and views[0].value == 488.0
    # 公开与后台 likes 分源
    likes_sources = {
        m.source
        for m in by["6ace039c0000000015009e70"].metrics
        if m.name == "likes"
    }
    assert "public_homepage" in likes_sources
    assert "creator_notes" in likes_sources
    loaded = store.load_dataset(ds.dataset_id)
    assert loaded is not None
    assert loaded.run_id == ds.run_id


def test_duplicate_public_note_id_kept_once():
    public = [
        {"id": "aaaaaaaaaaaaaaaa", "url": "https://www.xiaohongshu.com/explore/aaaaaaaaaaaaaaaa?xsec_token=1"},
        {"id": "aaaaaaaaaaaaaaaa", "url": "https://www.xiaohongshu.com/explore/aaaaaaaaaaaaaaaa?xsec_token=2"},
    ]
    creator = [{"id": "aaaaaaaaaaaaaaaa", "views": 1, "likes": 1, "collects": 0, "comments": 0}]
    rows = join_public_and_creator(public, creator)
    assert sum(1 for r in rows if r["note_id"] == "aaaaaaaaaaaaaaaa") == 1


def test_api_list_and_get(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "DATASETS_DIR", tmp_path / "datasets")
    from app.main import app

    client = TestClient(app)
    # 同步构建写入后通过 API 读取
    req = OwnAccountBuildRequest(
        homepage_url="https://www.xiaohongshu.com/user/profile/69115cd90000000037030b60",
        max_notes=2,
        comment_limit=2,
    )
    ds = asyncio.run(svc.build_dataset(req, client=FakeOpenCLI(), pause_sec=0))
    r = client.get("/api/own-account/datasets")
    assert r.status_code == 200
    ids = [x["dataset_id"] for x in r.json()["datasets"]]
    assert ds.dataset_id in ids
    r2 = client.get(f"/api/own-account/datasets/{ds.dataset_id}/summary")
    assert r2.status_code == 200
    assert r2.json()["match_summary"]["MATCHED"] >= 1
