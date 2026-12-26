"""RecallAdapter 单元测试（不依赖线上小红书）。"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.services.research.adapters.base import AdapterSearchHit, summarize_field_coverage
from app.services.research.adapters.opencli_adapter import OpenCLIRecallAdapter


def test_field_coverage():
    hits = [
        AdapterSearchHit(url="u1", title="t", author="a", likes=1),
        AdapterSearchHit(url="u2", author="b"),
    ]
    cov = summarize_field_coverage(hits)
    assert cov["title"] == 0.5
    assert cov["author"] == 1.0
    assert cov["likes"] == 0.5
    assert cov["favorites"] == 0.0


def test_opencli_normalize_hits():
    adapter = OpenCLIRecallAdapter()
    payload = [
        {
            "url": "https://www.xiaohongshu.com/explore/abc?xsec_token=1",
            "title": "测试笔记",
            "author": "用户A",
            "liked_count": "1.2万",
            "comment_count": 33,
            "collect_count": 10,
        },
        {"note_id": "only-id-no-url"},
    ]
    hits = adapter._normalize_hits(payload, limit=10)
    assert len(hits) == 2
    assert hits[0].likes == 12000
    assert hits[0].comments == 33
    assert hits[0].favorites == 10
    assert hits[0].field_presence()["likes"] is True


if __name__ == "__main__":
    test_field_coverage()
    test_opencli_normalize_hits()
    print("ADAPTER TESTS PASSED")
