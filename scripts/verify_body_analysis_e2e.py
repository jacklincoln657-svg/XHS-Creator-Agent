"""第一阶段端到端验收脚本（真实笔记）。

用三篇真实采集笔记验证：
1. 正文**完整**进入分析（不再是 280 字符截断）
2. 四类 claim 被分离，作者观点 / 个人体验 / 推测可区分
3. 结论段落（280 字之后丢失的部分）能被找回
4. 内容材料与评论受众洞察在 Writer Prompt 中**物理分离**
5. 最终 Writer Prompt 长度被实测并落盘

用法：
    python -m scripts.verify_body_analysis_e2e
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict, List

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.models.schemas import NoteItem  # noqa: E402
from app.services.body_analysis_service import analyze_bundle_body  # noqa: E402
from app.services.material_blocks import (  # noqa: E402
    AUDIENCE_BLOCK_HEADER,
    CONTENT_BLOCK_HEADER,
    build_audience_insight_block,
    build_content_material_block,
)
from app.services.note_bundle_store import load_bundle  # noqa: E402
from app.services.writing_ammo import (  # noqa: E402
    AUDIENCE_INSIGHT_BUDGET,
    CONTENT_MATERIAL_BUDGET,
    build_writing_ammo,
)

# 三篇真实笔记（验收用例）
CASES = [
    {
        "key": "6ad66e7a",
        "title": "洛天依 vs AI歌手（1139字，三段论）",
        "expect": "论点 2/3 原本被 280 截断丢失",
    },
    {
        "key": "6a31409d",
        "title": "7月新番转生（684字，STAFF 信息全在 280 字后）",
        "expect": "制作信息段落原本被 280 截断丢失",
    },
    {
        "key": "69f34291",
        "title": "4部异世界番（909字，评价段落在 280 字后）",
        "expect": "对作品的评价段落原本被 280 截断丢失",
    },
]


def _find_bundle(key: str):
    notes_dir = Path("data/raw/notes")
    for p in notes_dir.glob("*.json"):
        if p.stem.startswith(key):
            return load_bundle(p.stem)
    return None


def _estimate_tokens(text: str) -> int:
    cjk = sum(1 for ch in (text or "") if "\u4e00" <= ch <= "\u9fff")
    other = len(text or "") - cjk
    return int(cjk / 1.5 + other / 4) + 1


def main() -> int:
    report: List[Dict[str, Any]] = []

    for case in CASES:
        bundle = _find_bundle(case["key"])
        if bundle is None:
            report.append({"case": case["key"], "status": "bundle_not_found"})
            continue

        raw_len = len((bundle.raw_content or "").strip())
        old_excerpt_len = len((bundle.raw_content or "").strip()[:280])

        # ── 正文分析 ──────────────────────────────────────────────────
        analysis = analyze_bundle_body(bundle)

        by_type: Dict[str, int] = {}
        for c in analysis.claims:
            by_type[c.claim_type] = by_type.get(c.claim_type, 0) + 1

        # 280 字之后的内容是否被找回（用后段特征串做粗略命中）
        tail = (bundle.raw_content or "").strip()[280:]
        tail_evidence_hits = 0
        for c in analysis.claims:
            for e in c.evidence:
                if e.verified and e.excerpt and e.excerpt in tail:
                    tail_evidence_hits += 1

        # ── 材料块 ────────────────────────────────────────────────────
        ammo_notes = []
        content_block = build_content_material_block(
            [analysis],
            goal="",
            topic=bundle.title or "",
            angle="",
            budget=CONTENT_MATERIAL_BUDGET,
        )
        audience_block = build_audience_insight_block(
            ammo_notes, budget=AUDIENCE_INSIGHT_BUDGET
        )

        # ── Writer Prompt 渲染（用真实 content prompt 模板）────────────
        from app.services.content_service import render_prompt
        from app.models.schemas import ContentGenerateRequest

        merged = content_block + "\n\n" + audience_block
        req = ContentGenerateRequest(
            topic=bundle.title or "（无标题）",
            reason="端到端验收",
            audience="通用读者",
            tone="",
            audience_insights=merged,
            task_context="【本次确认的创作任务】\n研究主题：验收",
        )
        prompt = render_prompt(req)

        separated = (
            CONTENT_BLOCK_HEADER in prompt and AUDIENCE_BLOCK_HEADER in prompt
        )

        report.append(
            {
                "case": case["key"],
                "title": bundle.title,
                "expect": case["expect"],
                "raw_content_chars": raw_len,
                "old_280_excerpt_chars": old_excerpt_len,
                "old_coverage_pct": round(old_excerpt_len / raw_len * 100, 1)
                if raw_len
                else 0,
                "analysis_body_chars": analysis.body_chars,
                "analysis_body_total_chars": analysis.body_total_chars,
                "new_coverage_pct": round(analysis.coverage_ratio * 100, 1),
                "body_segmented": analysis.body_segmented,
                "body_truncated": analysis.body_truncated,
                "claims_total": len(analysis.claims),
                "claims_by_type": by_type,
                "tail_evidence_hits": tail_evidence_hits,
                "degraded": analysis.degraded,
                "structure_valid": analysis.structure.structure_valid,
                "structure_opening": analysis.structure.opening_approach,
                "content_block_chars": len(content_block),
                "audience_block_chars": len(audience_block),
                "writer_prompt_chars": len(prompt),
                "writer_prompt_estimated_tokens": _estimate_tokens(prompt),
                "blocks_separated_in_prompt": separated,
                "content_block": content_block,
                "audience_block": audience_block,
            }
        )

    out = Path("data/debug/body_analysis_e2e")
    out.mkdir(parents=True, exist_ok=True)
    (out / "e2e_report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    for r in report:
        (out / f"{r.get('case', 'unknown')}_prompt.txt").write_text(
            r.get("content_block", "") + "\n\n" + r.get("audience_block", ""),
            encoding="utf-8",
        )

    print(json.dumps(
        [{k: v for k, v in r.items() if k not in ("content_block", "audience_block")}
         for r in report],
        ensure_ascii=False, indent=2,
    ))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
