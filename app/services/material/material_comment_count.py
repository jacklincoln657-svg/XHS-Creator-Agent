"""材料块共用的评论计数呈现（创作综合与洞察综合共用）。

## 为什么抽出来

`comments_shown` 必须与 `comments_analyzed_lower_bound` / `comments_available`
**分开呈现**，并附带一段说明「不得把前者当作后者的代表样本」。

这段文字此前在两个材料块里**逐字重复**，其中一处的「上限」是常量插值，
另一处写死 `12`。常量一旦调整，两处会静默漂移。
⇒ 共用同一实现，保证**结构性一致**。

⚠️ 本模块只放确实共用的呈现逻辑，不含任何业务特化规则。
"""

from __future__ import annotations

from typing import List

from app.services.research.material_limits import MATERIAL_COMMENTS_SHOWN_MAX


def build_comments_count_lines(analyzed: int, available: int, shown: int) -> List[str]:
    """返回「两个计数 + 口径说明」两行（原序：计数行在前，说明行在后）。

    ## 参数

    - `analyzed`：`comments_analyzed_lower_bound`（历史评论分析快照的范围下界）
    - `available`：`comments_available`（该篇全部评论条数）
    - `shown`：`comments_shown`（本次实际提供原文的条数）

    ## ⚠️ 三者**不可互相替代**

    `analyzed` 来自另一轮分析生成的快照，本轮未重跑；
    `shown` 只表示这次给了模型多少条原文。二者没有样本代表性关系。
    """
    return [
        f"comments_analyzed_lower_bound={analyzed} "
        f"comments_available={available} "
        f"comments_shown={shown}",
        "comments_count_note="
        f"comments_analyzed_lower_bound 是**历史评论分析快照**的分析范围下界"
        f"（该快照由另一轮分析生成，本轮未重跑）；"
        f"comments_shown 是本次实际提供给你的评论原文条数"
        f"（上限 {MATERIAL_COMMENTS_SHOWN_MAX} 条）。"
        "**不得**将 comments_shown 视为 comments_analyzed_lower_bound 的代表样本，"
        "**不得**据此推断这些评论的代表性或占比。",
    ]
