"""CreatorReference 采集限流保护常量。

与 `app/services/research/opencli_limits.py` **同构但独立**：
两条采集路径的预算语义不同（研究采集走关键词召回 + 深读；
CreatorReference 走主页列表 + 逐篇深读），混在一起会互相污染默认值。

⚠️ **每篇独立 context 是有意保留的设计**，不要改成复用同一个 context。
实测依据：同一 context 连续抓取曾出现连续失败；
每篇独立 context + 5 秒间隔为 5/5 成功。
复用 context 理论收益（少建登录态）**未经验证**，不纳入本次修复。

风控关键词**不另建一套** —— 直接复用
`app.services.research.opencli_limits.OPENCLI_RISK_CONTROL_ERROR_MARKERS`
（由 `opencli_adapter.is_session_failure` 统一判定）。
"""

from __future__ import annotations

# 每篇笔记之间的请求间隔（秒）。
# 取 5.0 而非 3.0：5 秒是实际采集验证成功的间隔（5/5 成功），
# 没必要为节省几十秒而提高触发风控的概率。
CREF_FETCH_GAP_SEC = 5.0

# 连续失败达到该次数 → 判定被限流/风控，立即停止剩余采集。
# 与实验脚本 exp_collect_reference_notes.py 的 CONSEC_FAIL_LIMIT 保持一致。
CREF_CONSEC_FAIL_LIMIT = 3

# 单篇正文抓取超时（秒）。超时视为该篇失败，不阻塞整轮。
CREF_NOTE_TIMEOUT_SEC = 30.0

# 单篇评论抓取超时（秒）。
CREF_COMMENT_TIMEOUT_SEC = 40.0

# 整轮深读墙钟预算（秒）。超时即停止剩余采集（记为截断，不伪装成完整）。
# 默认 12 篇 × (正文 + 评论) + 间隔，留有余量。
CREF_TOTAL_WALL_SEC = 600.0

__all__ = [
    "CREF_FETCH_GAP_SEC",
    "CREF_CONSEC_FAIL_LIMIT",
    "CREF_NOTE_TIMEOUT_SEC",
    "CREF_COMMENT_TIMEOUT_SEC",
    "CREF_TOTAL_WALL_SEC",
]
