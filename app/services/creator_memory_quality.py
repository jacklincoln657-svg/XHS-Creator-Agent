"""CreatorMemory 候选生成的**数据质量门槛**。

为什么需要独立于账号身份校验
----------------------------
`account_role == "own"` 只证明**账号角色**，
**不等于** Dataset 里的作品与评论是真实可靠的创作素材。

三者互不替代：
1. **账号身份** → 确认这条经验属于哪个账号（`creator_memory_account`）
2. **证据核验** → 确认摘录确实来自该 Dataset 的某条评论
   （`module_b_evidence.verify_evidence_list`）
3. **数据质量** → 确认这些作品**有资格**形成可复用经验（本模块）

实测依据（2026-10-30 仓库核查）
-------------------------------
自有账号 Dataset 共 69 份，其中 **68 份的作品全部是测试夹具**
（标题形如 `t-9e70`、正文形如 `body-9e70`），只有 1 份
（`ds_eb7300fef2684b3e`）含真实作品。
若只做身份 + 证据核验，这些夹具语料会全部通过 ——
因为夹具里的评论**确实存在**且能被定位。
因此必须再加一道质量门槛。

本轮边界
--------
不扩建通用数据质量平台，只在候选生成时拒绝**明显**不合格的来源：
- 已知测试夹具（标题/正文为占位模式）
- 证据摘录本身是占位文本
- 作品正文为占位文本

不强制要求 `creator_notes` —— 官方后台数据是**表现指标真实性**的依据，
不是内容经验形成的唯一前提。
"""

from __future__ import annotations

import re
from typing import List, Sequence, Tuple

# 占位标题 / 正文：t-9e70 / body-9e70 这类夹具命名
_PLACEHOLDER_PATTERNS = (
    re.compile(r"^t-[0-9a-z]{4}$", re.I),
    re.compile(r"^body-[0-9a-z]{4}$", re.I),
    re.compile(r"^note-[0-9a-z]{4}$", re.I),
    re.compile(r"^title-[0-9a-z]{4}$", re.I),
    re.compile(r"^comment-[0-9a-z]{4}$", re.I),
    re.compile(r"^text-[0-9a-z]{4}$", re.I),
)

# 占位正文：仅当正文为空或命中已知夹具命名时判定。
# 注意：不按「标题短」判定 —— 真实标题（如「碎碎念帖」）可以很短。
# 判据依据实测夹具形态：标题 `t-9e70`、正文 `body-9e70`。
_MIN_REAL_CONTENT_LEN = 4


def is_placeholder_text(text: str) -> bool:
    """判断文本是否为已知占位/夹具模式。"""
    s = (text or "").strip()
    if not s:
        return True
    for pat in _PLACEHOLDER_PATTERNS:
        if pat.fullmatch(s):
            return True
    return False


def is_placeholder_work(work) -> bool:
    """判断一篇作品是否为测试夹具。

    正文命中占位模式、或正文为空/过短即判定为夹具。
    标题**不**参与判定 —— 真实标题可以很短。
    """
    content = (getattr(work, "content", "") or "").strip()
    if is_placeholder_text(content):
        return True
    if len(content) < _MIN_REAL_CONTENT_LEN:
        return True
    # 标题命中占位模式同样视为夹具（与实测形态一致）
    title = (getattr(work, "title", "") or "").strip()
    for pat in _PLACEHOLDER_PATTERNS:
        if pat.fullmatch(title):
            return True
    return False


def filter_qualifying_works(works: Sequence) -> Tuple[List, List[str]]:
    """筛出有资格的作品。返回 `(合格作品, 被拒作品 id 及原因)`。"""
    ok: List = []
    rejects: List[str] = []
    for w in works or []:
        nid = getattr(w, "note_id", "") or ""
        if is_placeholder_work(w):
            rejects.append(f"{nid}: 测试夹具/占位正文")
            continue
        ok.append(w)
    return ok, rejects


def check_evidence_quality(refs: Sequence) -> Tuple[bool, str]:
    """检查证据引用本身是否为占位文本。"""
    for r in refs or []:
        excerpt = (getattr(r, "excerpt", "") or "").strip()
        if is_placeholder_text(excerpt):
            return False, f"证据摘录为占位文本：{excerpt[:40]!r}"
    return True, ""


def check_dataset_quality(ds) -> Tuple[bool, str]:
    """检查 Dataset 是否具备形成可复用经验的质量。

    返回 `(ok, reason)`。
    """
    works = list(getattr(ds, "works", None) or [])
    if not works:
        return False, "Dataset 无作品"
    qualifying, rejects = filter_qualifying_works(works)
    if not qualifying:
        return False, (
            f"Dataset 全部 {len(works)} 篇作品均为测试夹具/占位正文"
            f"（如 {', '.join(r.split(':')[0] for r in rejects[:3])}），"
            "不得作为真实创作经验来源"
        )
    fixture_ratio = len(rejects) / max(1, len(works))
    if fixture_ratio >= 0.5:
        return False, (
            f"Dataset 中 {len(rejects)}/{len(works)} 篇为测试夹具"
            f"（{fixture_ratio:.0%}），样本质量不足，不得形成可复用经验"
        )
    return True, ""


__all__ = [
    "is_placeholder_text",
    "is_placeholder_work",
    "filter_qualifying_works",
    "check_evidence_quality",
    "check_dataset_quality",
]
