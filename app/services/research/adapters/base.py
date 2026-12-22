"""可替换的数据接入层：Recall / Detail / Comments。

Agent-Reach / OpenCLI / Playwright 都挂在同一接口后，用实测决定是否替换，
而不是假设换工具就一定更快。
"""

from __future__ import annotations

from dataclasses import dataclass, field, asdict
from typing import Any, Dict, List, Optional, Protocol, runtime_checkable


@dataclass
class AdapterSearchHit:
    url: str
    title: Optional[str] = None
    author: Optional[str] = None
    card_date: Optional[str] = None
    likes: Optional[int] = None
    favorites: Optional[int] = None
    comments: Optional[int] = None
    note_id: Optional[str] = None
    is_video: Optional[bool] = None
    raw: Dict[str, Any] = field(default_factory=dict)

    def field_presence(self) -> Dict[str, bool]:
        return {
            "url": bool(self.url),
            "title": self.title is not None and bool(str(self.title).strip()),
            "author": self.author is not None and bool(str(self.author).strip()),
            "card_date": self.card_date is not None,
            "likes": self.likes is not None,
            "favorites": self.favorites is not None,
            "comments": self.comments is not None,
        }


@dataclass
class AdapterSearchResult:
    backend: str
    query: str
    hits: List[AdapterSearchHit]
    elapsed_ms: float
    success: bool = True
    error: Optional[str] = None
    raw_sample: Optional[Any] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "backend": self.backend,
            "query": self.query,
            "success": self.success,
            "error": self.error,
            "elapsed_ms": round(self.elapsed_ms, 1),
            "hit_count": len(self.hits),
            "hits": [asdict(h) for h in self.hits],
        }


@dataclass
class AdapterNoteDetail:
    backend: str
    note_ref: str
    title: Optional[str] = None
    content: Optional[str] = None
    likes: Optional[int] = None
    favorites: Optional[int] = None
    comments: Optional[int] = None
    author: Optional[str] = None
    publish_time: Optional[str] = None
    url: Optional[str] = None
    elapsed_ms: float = 0.0
    success: bool = True
    error: Optional[str] = None
    has_comment_bodies: bool = False  # 详情接口是否顺带含评论文本

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class AdapterCommentsResult:
    backend: str
    note_ref: str
    comments: List[Dict[str, Any]]
    elapsed_ms: float
    success: bool = True
    error: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "backend": self.backend,
            "note_ref": self.note_ref,
            "success": self.success,
            "error": self.error,
            "elapsed_ms": round(self.elapsed_ms, 1),
            "comment_count": len(self.comments),
        }


@runtime_checkable
class RecallAdapter(Protocol):
    """统一数据接入协议。"""

    name: str

    async def search(self, query: str, *, limit: int = 20) -> AdapterSearchResult: ...

    async def fetch_note(self, note_ref: str) -> AdapterNoteDetail: ...

    async def fetch_comments(
        self, note_ref: str, *, limit: int = 20
    ) -> AdapterCommentsResult: ...

    async def aclose(self) -> None: ...


def summarize_field_coverage(hits: List[AdapterSearchHit]) -> Dict[str, float]:
    if not hits:
        return {
            "title": 0.0,
            "author": 0.0,
            "card_date": 0.0,
            "likes": 0.0,
            "favorites": 0.0,
            "comments": 0.0,
        }
    keys = ["title", "author", "card_date", "likes", "favorites", "comments"]
    out: Dict[str, float] = {}
    n = len(hits)
    for k in keys:
        out[k] = round(sum(1 for h in hits if h.field_presence().get(k)) / n, 3)
    return out
