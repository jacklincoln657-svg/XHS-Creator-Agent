"""创作者研究检索：Recall → 平台序候选 → DeepFetch → v7 单维相关性筛选。

阶段五 A3（三入口筛选统一）后的现状
------------------------------------
三个采集入口（`_crawl_hybrid` / `_crawl_opencli` / `_crawl_playwright`）的
筛选机制**统一为 v7 单维相关性**：LLM 依据 ResearchBrief 判断方向贴合度，
再由 Python 侧按互动排序并截断（`material_gate.select_candidates`）。

DeepRank 的**评分逻辑已从生产代码退役**（三个入口均不再调用 `deeprank_select`
/ `deeprank_score` / `reject_reason`）。`deeprank` 模块本身保留，仅供历史
回归测试兼容 —— **新代码不得再接入**。

- `evidence_level` —— 三入口共用的证据完整度分级，**仍在生产使用**。
- `band_engagement_pool` / `evaluate_note_llm` —— v7 筛选的组成部分，**仍在生产使用**。
"""

from app.services.research.budget import ResearchBudget, budget_from_tier
from app.services.research.deeprank import evidence_level
from app.services.research.material_gate import (
    band_engagement_pool,
    evaluate_note_llm,
)
from app.services.research.models import CandidateCard, ResearchStatus
from app.services.research.pool import CandidatePool
from app.services.research.prerank import (
    prerank_candidates,
    select_candidates_platform_order,
)

__all__ = [
    "ResearchBudget",
    "budget_from_tier",
    "CandidateCard",
    "ResearchStatus",
    "CandidatePool",
    "prerank_candidates",
    "select_candidates_platform_order",
    "evidence_level",
    "evaluate_note_llm",
    "band_engagement_pool",
]
