"""按名称构造 RecallAdapter。"""

from __future__ import annotations

from typing import Literal

BackendName = Literal["playwright", "opencli"]


def create_recall_adapter(backend: BackendName = "playwright"):
    # 延迟导入，避免与 local_site_crawler_service 循环依赖
    if backend == "opencli":
        from app.services.research.adapters.opencli_adapter import OpenCLIRecallAdapter

        return OpenCLIRecallAdapter()
    if backend == "playwright":
        from app.services.research.adapters.playwright_adapter import (
            PlaywrightRecallAdapter,
        )

        return PlaywrightRecallAdapter()
    raise ValueError(f"unknown recall backend: {backend}")
