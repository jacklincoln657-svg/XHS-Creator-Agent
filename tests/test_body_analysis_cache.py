"""正文分析缓存与复用规则测试。

核心原则（与 Module B `module_b_single_cache.py` 一致）：
**只缓存通过校验的有效结果**。失败、不完整、未通过证据校验的输出
一律不写缓存，否则一次偶发失败会被永久固化。
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app.services.body_analysis_service as svc  # noqa: E402
import app.services.note_bundle_store as nbs  # noqa: E402
from app.models.schemas import (  # noqa: E402
    BodyClaim,
    BodyEvidence,
    NoteBodyAnalysis,
)
from app.services.body_evidence import (  # noqa: E402
    compute_body_analysis_version,
    compute_body_fingerprint,
    is_reusable,
)

BODY = "作者认为虚拟歌手不侵权，这是他的个人判断。"


def _valid_analysis(note_id="n1", body=BODY) -> NoteBodyAnalysis:
    return NoteBodyAnalysis(
        note_id=note_id,
        title="标题",
        body_chars=len(body),
        body_total_chars=len(body),
        claims=[
            BodyClaim(
                claim_type="opinion",
                text="作者认为虚拟歌手不侵权",
                evidence=[BodyEvidence(excerpt="虚拟歌手不侵权", verified=True)],
            )
        ],
        analysis_version=compute_body_analysis_version(),
        content_fingerprint=compute_body_fingerprint(body),
    )


def _failed_analysis(note_id="n1", body=BODY) -> NoteBodyAnalysis:
    a = NoteBodyAnalysis(
        note_id=note_id,
        title="标题",
        body_chars=0,
        body_total_chars=len(body),
        analysis_version=compute_body_analysis_version(),
        content_fingerprint=compute_body_fingerprint(body),
        degraded=["llm_fail"],
    )
    return a


# ── 复用判定 ────────────────────────────────────────────────────────────────

def test_valid_analysis_is_reusable():
    a = _valid_analysis()
    assert is_reusable(
        a, raw_content=BODY, analysis_version=compute_body_analysis_version()
    )


def test_none_is_not_reusable():
    assert not is_reusable(
        None, raw_content=BODY, analysis_version=compute_body_analysis_version()
    )


def test_failed_analysis_not_reusable():
    """失败结果不得被复用（否则偶发失败被永久固化）。"""
    a = _failed_analysis()
    assert not is_reusable(
        a, raw_content=BODY, analysis_version=compute_body_analysis_version()
    )


def test_version_mismatch_invalidates():
    a = _valid_analysis()
    assert not is_reusable(a, raw_content=BODY, analysis_version="v0+v0+deadbeef")


def test_content_change_invalidates():
    a = _valid_analysis()
    assert not is_reusable(
        a,
        raw_content="完全不同的正文内容",
        analysis_version=compute_body_analysis_version(),
    )


def test_claim_without_evidence_not_reusable():
    a = NoteBodyAnalysis(
        note_id="n1",
        title="t",
        body_chars=100,
        body_total_chars=100,
        claims=[BodyClaim(claim_type="content", text="无证据", evidence=[])],
        analysis_version=compute_body_analysis_version(),
        content_fingerprint=compute_body_fingerprint(BODY),
    )
    assert not a.has_valid_result
    assert not is_reusable(
        a, raw_content=BODY, analysis_version=compute_body_analysis_version()
    )


# ── 落盘复用（端到端：二次分析零 LLM 调用）────────────────────────────────

def test_second_run_reuses_cached_analysis(tmp_path, monkeypatch):
    """同 note 二次分析应零 LLM 调用（直接复用落盘结果）。"""
    monkeypatch.setattr(nbs, "NOTES_DIR", Path(tmp_path) / "notes")

    bundle = nbs.upsert_from_fetch(
        url="https://www.xiaohongshu.com/explore/aaaaaaaaaaaaaaaa",
        title="标题",
        raw_content=BODY,
    )
    nbs.write_body_analysis(bundle.note_id, _valid_analysis(bundle.note_id))

    calls = {"n": 0}

    def _fake(bundle_arg):
        calls["n"] += 1
        return svc.analyze_body_text(
            note_id=bundle_arg.note_id,
            title=bundle_arg.title,
            body=bundle_arg.raw_content,
        )

    monkeypatch.setattr(svc, "analyze_bundle_body", _fake)

    from app.services.writing_ammo import _resolve_body_analysis

    degraded = []
    got = _resolve_body_analysis(
        bundle, body_analyze_fn=_fake, persist=True, degraded=degraded
    )
    assert calls["n"] == 0, "命中缓存时不应调用 LLM"
    assert got is not None and got.claims


def test_failed_analysis_is_not_persisted(tmp_path, monkeypatch):
    """失败结果不写缓存。"""
    monkeypatch.setattr(nbs, "NOTES_DIR", Path(tmp_path) / "notes")
    bundle = nbs.upsert_from_fetch(
        url="https://www.xiaohongshu.com/explore/bbbbbbbbbbbbbbbbbbbb",
        title="标题",
        raw_content=BODY,
    )

    degraded = []
    from app.services.writing_ammo import _resolve_body_analysis

    got = _resolve_body_analysis(
        bundle,
        body_analyze_fn=lambda b: _failed_analysis(b.note_id),
        persist=True,
        degraded=degraded,
    )
    assert got is not None
    assert got.degraded
    # 未落盘
    assert nbs.load_body_analysis(bundle.note_id) is None


def test_resolve_body_analysis_handles_exception(tmp_path, monkeypatch):
    """LLM 抛异常时降级，不抛到调用方。"""
    monkeypatch.setattr(nbs, "NOTES_DIR", Path(tmp_path) / "notes")
    bundle = nbs.upsert_from_fetch(
        url="https://www.xiaohongshu.com/explore/cccccccccccccccc",
        title="标题",
        raw_content=BODY,
    )

    def _boom(b):
        raise RuntimeError("llm down")

    degraded = []
    from app.services.writing_ammo import _resolve_body_analysis

    got = _resolve_body_analysis(
        bundle, body_analyze_fn=_boom, persist=True, degraded=degraded
    )
    assert got is not None
    assert got.degraded == ["llm_fail"]
    assert got.body_chars == 0
    assert any("body_analyze_fail" in d for d in degraded)


# ── 指纹稳定性 ──────────────────────────────────────────────────────────────

def test_fingerprint_ignores_whitespace_only_diff():
    assert compute_body_fingerprint("正文 内容") == compute_body_fingerprint("正文内容")


def test_fingerprint_changes_on_real_content_change():
    assert compute_body_fingerprint("正文A") != compute_body_fingerprint("正文B")
