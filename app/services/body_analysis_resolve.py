"""正文分析缓存解析共用入口（M9 §4.6.1）。

选题阶段（content_opportunity）与写作阶段（writing_ammo）共用同一套：
内存 → 磁盘 → is_reusable → 未命中才调 LLM → 仅有效结果落盘。
"""

from __future__ import annotations

from typing import Any, Callable, List, Optional

from app.models.schemas import NoteBodyAnalysis
from app.services.note_bundle_store import load_body_analysis, write_body_analysis


def resolve_body_analysis(
    bundle: Any,
    *,
    body_analyze_fn: Callable[..., NoteBodyAnalysis],
    persist: bool,
    degraded: List[str],
) -> Optional[NoteBodyAnalysis]:
    """取得某篇笔记的正文分析结果（优先复用缓存）。

    复用条件：已落盘 + 版本指纹匹配 + 正文指纹匹配 + 通过有效性校验。
    否则重新分析；分析失败时返回带 degraded 标记的结果（**不回退截断正文**）。
    """
    from app.services.body_evidence import (
        compute_body_analysis_version,
        is_reusable,
    )

    body = str(getattr(bundle, "raw_content", "") or "")
    version = compute_body_analysis_version()

    # 优先取内存中的结果；内存里没有时回读磁盘
    # （分析结果可能是上一次任务落盘的，本次内存中的 bundle 尚未装载）。
    cached = getattr(bundle, "body_analysis", None)
    if cached is None:
        try:
            cached = load_body_analysis(str(getattr(bundle, "note_id", "") or ""))
        except Exception:
            cached = None

    if cached is not None and is_reusable(
        cached, raw_content=body, analysis_version=version
    ):
        return cached

    try:
        analysis = body_analyze_fn(bundle)
    except Exception as e:  # noqa: BLE001
        degraded.append(f"body_analyze_fail:{type(e).__name__}")
        return NoteBodyAnalysis(
            note_id=str(getattr(bundle, "note_id", "") or ""),
            title=str(getattr(bundle, "title", "") or ""),
            body_chars=0,
            body_total_chars=len(body),
            analysis_version=version,
            degraded=["llm_fail"],
            notes="正文分析调用失败，未获得正文内容材料。",
        )

    # 只落盘有效结果：失败/不完整的结果不写缓存，避免偶发失败被永久固化。
    if persist and analysis is not None and getattr(analysis, "has_valid_result", False):
        try:
            write_body_analysis(analysis.note_id, analysis)
        except Exception:
            degraded.append(f"persist_body_analysis_fail:{analysis.note_id}")

    return analysis
