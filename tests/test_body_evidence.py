"""正文证据定位核验与缓存指纹测试。"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.services.body_evidence import (  # noqa: E402
    compute_body_analysis_version,
    compute_body_fingerprint,
    is_reusable,
    locate_excerpt,
    normalize_text,
    verify_body_evidence,
)


BODY = "第一段讲的是游戏机制。第二段给出作者自己的看法。第三段提到一个传闻。"


def test_locate_exact_substring():
    assert locate_excerpt(BODY, "游戏机制") == "游戏机制"


def test_locate_with_whitespace_difference():
    """空白差异不应导致定位失败。"""
    body = "作者说  这款游戏  很好玩"
    assert locate_excerpt(body, "这款游戏") == "这款游戏"


def test_locate_missing_returns_none():
    assert locate_excerpt(BODY, "完全不存在的内容") is None


def test_locate_too_short_rejected():
    """少于 2 个字无法作为证据。"""
    assert locate_excerpt(BODY, "一") is None


def test_locate_empty_body():
    assert locate_excerpt("", "任意内容") is None


def test_verify_body_evidence_keeps_located_drops_missing():
    ok, rejects = verify_body_evidence(
        [
            {"excerpt": "游戏机制"},
            {"excerpt": "不存在的片段"},
            {"text": "作者自己的看法"},   # 字段名兼容
            {"quote": "一个传闻"},         # 字段名兼容
        ],
        body=BODY,
    )
    assert len(ok) == 3
    assert all(e.verified for e in ok)
    assert all(e.source == "note_body" for e in ok)
    assert "excerpt_not_found" in rejects


def test_verify_body_evidence_dedupes():
    ok, _ = verify_body_evidence(
        [{"excerpt": "游戏机制"}, {"excerpt": "游戏机制"}],
        body=BODY,
    )
    assert len(ok) == 1


def test_verify_body_evidence_rejects_empty():
    ok, rejects = verify_body_evidence([{"excerpt": ""}], body=BODY)
    assert ok == []
    assert "empty_excerpt" in rejects


def test_fingerprint_changes_with_content():
    a = compute_body_fingerprint("正文A")
    b = compute_body_fingerprint("正文B")
    assert a != b


def test_fingerprint_stable_for_whitespace_only_change():
    """纯排版差异不应造成假失效。"""
    assert compute_body_fingerprint("正文  内容") == compute_body_fingerprint("正文内容")


def test_analysis_version_includes_prompt_hash():
    v1 = compute_body_analysis_version()
    assert v1.startswith("v1+v1+")
    # 同一次调用应稳定
    assert v1 == compute_body_analysis_version()


def test_normalize_text_strips_whitespace():
    assert normalize_text(" a b\nc ") == "abc"
