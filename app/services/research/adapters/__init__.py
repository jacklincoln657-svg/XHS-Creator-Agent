from app.services.research.adapters.base import (
    AdapterSearchHit,
    AdapterSearchResult,
    RecallAdapter,
    summarize_field_coverage,
)

__all__ = [
    "AdapterSearchHit",
    "AdapterSearchResult",
    "RecallAdapter",
    "summarize_field_coverage",
    "create_recall_adapter",
]


def create_recall_adapter(backend: str = "playwright"):
    from app.services.research.adapters.factory import create_recall_adapter as _create

    return _create(backend)  # type: ignore[arg-type]

