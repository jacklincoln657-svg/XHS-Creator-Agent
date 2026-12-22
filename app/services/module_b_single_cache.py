"""单篇分析结果复用机制（阶段 2 底座）。

目的：账号级综合分析不应重复调用单篇 LLM。若某作品的正文与评论未变、
且单篇分析逻辑版本未变，则直接复用既有结果，零 LLM 调用。

三项设计立场（经产品审查修正）
------------------------------
1. **缓存键不用外部 note_id。**
   外部 note_id 可能不存在、可能跨来源冲突。改用 Dataset 内部稳定
   `work_uid`：由作品位置索引 + 内容指纹派生，稳定且与外部标识解耦。

2. **指纹用规范化 JSON 序列化后 SHA256。**
   不用裸字符串拼接，避免字段边界歧义（如 body="ab"+comments=["c"]
   与 body="a"+comments=["bc"] 撞哈希）。

3. **只缓存通过校验的有效结果。**
   失败、不完整、或未通过证据校验的 LLM 输出一律不写缓存，
   否则一次偶发失败会被永久固化。
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from app.models.module_b_analysis import SingleNoteCommentAnalysis
from app.models.own_account import (
    AccountPerformanceDataset,
    OwnWorkRecord,
    SingleAnalysisCacheEntry,
)

# 单篇分析逻辑版本：语义结构变化时手动 +1
SINGLE_ANALYSIS_LOGIC_VERSION = "v1"

# 输出 Schema 版本：单篇输出结构变化时 +1
# 切片二：SingleNoteCommentAnalysis 新增 content_structure / comment_signals，
# 且单篇分析链路新增了两条 prompt，因此版本必须变化，
# 否则切片一缓存的旧结果会被误复用（缺 content_structure 与 comment_signals）。
SINGLE_OUTPUT_SCHEMA_VERSION = "v2"

# 单篇分析所用 prompt 路径（内容哈希参与版本计算）
_SINGLE_PROMPT_PATHS = (
    Path("app/prompts/comment_analysis_prompt.txt"),
    Path("app/prompts/module_b_single_note_analysis.txt"),
    Path("app/prompts/module_b_content_structure_prompt.txt"),
    Path("app/prompts/module_b_comment_signal_prompt.txt"),
)


def _norm_comment_text(text: str) -> str:
    """评论文本归一：压缩空白，避免排版差异造成假失效。"""
    return " ".join((text or "").split())


def compute_content_fingerprint(work: OwnWorkRecord) -> str:
    """作品内容指纹：规范化 JSON → SHA256。

    结构：
      {"body": <正文>, "comments": [<归一化评论文本>, ...]}
    评论排序后参与，保证顺序变化不影响指纹；任一文本变化即失效。
    """
    payload = {
        "body": (work.content or "").strip(),
        "comments": sorted(
            _norm_comment_text(c.text)
            for c in (work.comments or [])
            if c.attribution_ok and (c.text or "").strip()
        ),
    }
    blob = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def compute_work_uid(work: OwnWorkRecord, *, index: int) -> str:
    """Dataset 内部稳定标识：位置索引 + 内容指纹派生。

    - 不依赖外部 note_id 是否存在；
    - 同一 Dataset 内稳定；内容变化即变化（等同于重新分析）；
    - 跨 Dataset 不冲突（含 account_user_id 之外的 Dataset 内唯一性由索引保证）。
    """
    fp = compute_content_fingerprint(work)
    raw = f"{index}:{work.public_url or ''}:{fp}"
    return "wu_" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def compute_analysis_version() -> str:
    """单篇分析版本：逻辑版本 + 输出 Schema 版本 + prompt 内容哈希。"""
    h = hashlib.sha256()
    h.update(SINGLE_ANALYSIS_LOGIC_VERSION.encode("utf-8"))
    h.update(b"\x00")
    h.update(SINGLE_OUTPUT_SCHEMA_VERSION.encode("utf-8"))
    for p in _SINGLE_PROMPT_PATHS:
        h.update(b"\x00")
        h.update(p.name.encode("utf-8"))
        try:
            h.update(p.read_bytes())
        except OSError:
            h.update(b"<missing>")
    return (
        f"{SINGLE_ANALYSIS_LOGIC_VERSION}"
        f"+{SINGLE_OUTPUT_SCHEMA_VERSION}"
        f"+{h.hexdigest()[:12]}"
    )


def _is_valid_result(result: Optional[SingleNoteCommentAnalysis]) -> bool:
    """缓存准入校验：只接受成功且结构完整的单篇结果。

    切片二额外要求：语义层字段（content_structure / comment_signals）
    至少有一项已产出，否则视为**不完整结果**，不写缓存也不复用——
    否则切片一遗留的旧缓存会把「无语义结果」固化下来。
    """
    if result is None:
        return False
    if result.status != "success":
        return False
    if not (result.note_id or "").strip():
        return False
    # 至少要有实质分析内容，否则视为无效
    has_content = bool(
        (result.discussion_topic or "").strip()
        or (result.agreement or "").strip()
        or (result.disagreement or "").strip()
        or (result.audience_dislikes or "").strip()
        or (result.core_viewpoints_text or "").strip()
    )
    if not has_content:
        return False
    # 语义层产出：内容结构（有效）或评论信号，至少一项
    has_structure = (
        result.content_structure is not None
        and result.content_structure.structure_valid
    )
    has_signals = bool(result.comment_signals)
    if not (has_structure or has_signals):
        return False
    return True


def lookup_cached(
    ds: AccountPerformanceDataset,
    work: OwnWorkRecord,
    *,
    work_uid: str,
    analysis_version: str,
) -> Optional[SingleNoteCommentAnalysis]:
    """命中则返回可复用的单篇结果，否则 None（需重跑）。"""
    entry = (ds.single_analysis_cache or {}).get(work_uid)
    if entry is None or entry.single_note is None:
        return None
    if entry.analysis_version != analysis_version:
        return None
    if entry.content_fingerprint != compute_content_fingerprint(work):
        return None
    cached = entry.single_note
    if cached.note_id != work.note_id:
        return None
    if not _is_valid_result(cached):
        return None
    return cached


def store_cached(
    ds: AccountPerformanceDataset,
    work: OwnWorkRecord,
    result: SingleNoteCommentAnalysis,
    *,
    work_uid: str,
    analysis_version: str,
    analyzed_at: str,
) -> bool:
    """写入/覆盖该作品的单篇结果缓存。无效结果不写。返回是否写入。"""
    if not _is_valid_result(result):
        return False
    if ds.single_analysis_cache is None:
        ds.single_analysis_cache = {}
    ds.single_analysis_cache[work_uid] = SingleAnalysisCacheEntry(
        work_uid=work_uid,
        note_id=work.note_id,
        content_fingerprint=compute_content_fingerprint(work),
        analysis_version=analysis_version,
        analyzed_at=analyzed_at,
        comments_used=result.comments_used,
        comments_fetched=result.comments_fetched,
        single_note=result,
    )
    return True


def prune_cache(
    ds: AccountPerformanceDataset, *, valid_work_uids: Sequence[str]
) -> int:
    """移除已不存在作品的缓存项，返回移除数量。"""
    keep = set(valid_work_uids)
    cache = ds.single_analysis_cache or {}
    stale = [uid for uid in cache if uid not in keep]
    for uid in stale:
        cache.pop(uid, None)
    return len(stale)


def cache_stats(ds: AccountPerformanceDataset) -> Dict[str, int]:
    cache = ds.single_analysis_cache or {}
    return {
        "cached_works": len(cache),
        "cached_with_result": sum(
            1 for e in cache.values() if e.single_note is not None
        ),
    }


__all__ = [
    "SINGLE_ANALYSIS_LOGIC_VERSION",
    "SINGLE_OUTPUT_SCHEMA_VERSION",
    "cache_stats",
    "compute_analysis_version",
    "compute_content_fingerprint",
    "compute_work_uid",
    "lookup_cached",
    "prune_cache",
    "store_cached",
]
