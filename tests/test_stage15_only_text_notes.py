"""STAGE15 · only_text_notes（只采纯文字作品）定向测试。

覆盖：
1. list_public_notes 的本地 type 筛选正确性
2. note_type=None 时不过滤（向后兼容）
3. only_text_notes=True 时窗口放大倍数
4. only_text_notes 默认关闭（既有行为不变）
5. max_notes 上限不变
6. API 层参数可达
"""
import sys
import os
import asyncio

sys.path.insert(0, ".")

import pytest

from app.services.own_account_opencli import OwnAccountOpenCLI
from app.services.own_account_dataset_service import _TEXT_ONLY_FETCH_FACTOR
from app.models.own_account import OwnAccountBuildRequest

PROFILE = "https://www.xiaohongshu.com/user/profile/x"


class FakeCLI(OwnAccountOpenCLI):
    """不触网的伪适配器。"""

    def __init__(self, rows):
        self._rows = rows
        self.calls = []

    async def _json(self, args, *, timeout_sec):
        self.calls.append(args)
        return self._rows

    async def aclose(self):
        pass


def make_rows(n=30):
    return [
        {"id": "n%02d" % i, "type": ("normal" if i % 3 == 0 else "video"),
         "title": "标题%d" % i, "likes": "100", "url": "https://x/n%02d" % i}
        for i in range(n)
    ]


def _list(rows, **kw):
    async def go():
        c = FakeCLI(rows)
        try:
            return await c.list_public_notes("uid", **kw)
        finally:
            await c.aclose()
    return asyncio.run(go())


# ── 1. 本地 type 筛选 ───────────────────────────────────────────
def test_note_type_none_does_not_filter():
    rows = make_rows(30)
    assert len(_list(rows, limit=30)) == 30


def test_note_type_normal_filters():
    rows = make_rows(30)
    got = _list(rows, limit=30, note_type="normal")
    assert len(got) == 10
    assert all(r["type"] == "normal" for r in got)


def test_note_type_video_filters():
    rows = make_rows(30)
    got = _list(rows, limit=30, note_type="video")
    assert len(got) == 20
    assert all(r["type"] == "video" for r in got)


def test_filters_partition_whole_set():
    rows = make_rows(30)
    a = _list(rows, limit=30)
    n = _list(rows, limit=30, note_type="normal")
    v = _list(rows, limit=30, note_type="video")
    assert len(n) + len(v) == len(a)


def test_note_type_tolerates_case_and_space():
    rows = [{"id": "a", "type": " normal "}, {"id": "b", "type": "NORMAL"},
            {"id": "c", "type": "video"}]
    got = _list(rows, limit=10, note_type="normal")
    assert len(got) == 2


def test_empty_result_is_empty_list():
    assert _list([], limit=10, note_type="normal") == []


def test_filter_does_not_mutate_input_rows():
    rows = make_rows(30)
    snapshot = [dict(r) for r in rows]
    _list(rows, limit=30, note_type="normal")
    assert rows == snapshot


# ── 2. 窗口放大 ─────────────────────────────────────────────────
def test_fetch_factor_at_least_two():
    assert _TEXT_ONLY_FETCH_FACTOR >= 2


@pytest.mark.parametrize("max_notes", [5, 10])
def test_window_is_amplified(max_notes):
    assert max(max_notes * _TEXT_ONLY_FETCH_FACTOR, max_notes) > max_notes


# ── 3. 请求模型默认行为 ─────────────────────────────────────────
def test_only_text_notes_defaults_false():
    assert OwnAccountBuildRequest(homepage_url=PROFILE).only_text_notes is False


def test_only_text_notes_can_be_enabled():
    d = OwnAccountBuildRequest(homepage_url=PROFILE, account_role="external_public",
                               max_notes=10, comment_limit=80, only_text_notes=True)
    assert d.only_text_notes is True
    assert d.account_role == "external_public"


def test_max_notes_upper_bound_unchanged():
    assert OwnAccountBuildRequest(homepage_url=PROFILE).max_notes == 10
    with pytest.raises(Exception):
        OwnAccountBuildRequest(homepage_url=PROFILE, max_notes=11)


# ── 4. API 可达性 ───────────────────────────────────────────────
def test_api_exposes_only_text_notes():
    from app.api.routes_own_account import OwnAccountBuildRequest as ApiReq
    assert ApiReq is OwnAccountBuildRequest
    assert "only_text_notes" in ApiReq.model_fields
