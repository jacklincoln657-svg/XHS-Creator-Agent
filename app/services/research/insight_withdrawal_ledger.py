"""B 阶段 3 之后的台账：把撤回结果同步到洞察与跨篇结论（纯 Python，不调用模型）。

设计要点
--------
- **撤回不删除**：只改 `status`（`active` / `revised` / `withdrawn`）并记 `reason`。
- **`record_id` 不唯一**：同一条原始记录可能被多个洞察引用，因此撤回按
  「记录 → 引用它的洞察」的关联关系传播，而不是按 record_id 一刀切。
- **`仍无法判断` 不是撤回**：保留原状态，只标不确定。
- **`fetched=false` 不产生任何结论变更**：材料没取到，不等于原判断不成立。

台账条目可追溯，不引入新的状态体系。
"""

from __future__ import annotations

from typing import Any, Dict, Iterable, List, Optional, Sequence

ACTIVE = "active"
REVISED = "revised"
PARTIAL = "partial"
WITHDRAWN = "withdrawn"

WITHDRAW_VERDICTS = {"撤回"}
REVISE_VERDICTS = {"修正"}
KEEP_VERDICTS = {"维持", "仍无法判断"}


def insight_key(ins: dict, idx: int = 0) -> str:
    return str(ins.get("insight_id") or ins.get("title") or f"insight[{idx}]")


def source_key(src: Any) -> Optional[str]:
    """跨篇来源可能是 {'insight_id': ...} 或裸字符串。"""
    if isinstance(src, dict):
        return src.get("insight_id") or src.get("title")
    return src


def build_record_index(insights: Sequence[dict]) -> Dict[int, List[str]]:
    """record_id -> 引用它的洞察 key（同一记录可被多个洞察引用）。"""
    index: Dict[int, List[str]] = {}
    for i, ins in enumerate(insights):
        key = insight_key(ins, i)
        for rid in ins.get("source_record_ids") or []:
            if isinstance(rid, int):
                index.setdefault(rid, []).append(key)
    return index


def apply_withdrawals(
    insights: Sequence[dict],
    cross_insights: Sequence[dict],
    resolved: Iterable[dict],
    *,
    fetched: Optional[Dict[int, bool]] = None,
) -> Dict[str, Any]:
    """应用阶段 3 的判断，返回更新后的结构与台账。

    `fetched` 由**程序**提供（是否真取到原文）；模型自报的 `fetched` 一律忽略。
    """
    fetched = fetched or {}
    work: List[dict] = []
    by_key: Dict[str, dict] = {}
    for i, ins in enumerate(insights):
        copy = dict(ins)
        copy.setdefault("status", ACTIVE)
        key = insight_key(copy, i)
        by_key[key] = copy
        work.append(copy)
    cross = [dict(c) for c in cross_insights]

    index = build_record_index(work)
    ledger: List[dict] = []
    uncertain: List[dict] = []

    for item in resolved:
        rid = item.get("record_id")
        verdict = str(item.get("verdict") or "")
        update = str(item.get("update") or "")

        if not isinstance(rid, int) or rid not in index:
            ledger.append(
                {"record_id": rid, "action": "ignored", "reason": "记录未被任何洞察引用"}
            )
            continue

        # ⚠️ 没取到原文就不能据此撤回：材料缺失不是结论不成立的证据。
        if not bool(fetched.get(rid, False)):
            ledger.append(
                {"record_id": rid, "action": "skipped", "reason": "原文未取到（fetched=false）"}
            )
            continue

        if verdict in KEEP_VERDICTS:
            if verdict == "仍无法判断":
                uncertain.append({"record_id": rid, "reason": update or "材料仍不足"})
            ledger.append({"record_id": rid, "action": "kept", "verdict": verdict})
            continue

        if verdict in REVISE_VERDICTS:
            for key in index[rid]:
                ins = by_key[key]
                if ins.get("status") == ACTIVE:
                    ins["status"] = REVISED
                ins.setdefault("revisions", []).append({"record_id": rid, "update": update})
            ledger.append({"record_id": rid, "action": "revised", "insights": index[rid]})
            continue

        if verdict in WITHDRAW_VERDICTS:
            for key in index[rid]:
                ins = by_key[key]
                ins["status"] = WITHDRAWN
                ins.setdefault("reasons", []).append(
                    {"record_id": rid, "reason": update or "阶段 3 判定撤回"}
                )
            ledger.append({"record_id": rid, "action": "withdrawn", "insights": index[rid]})
            continue

        ledger.append(
            {"record_id": rid, "action": "ignored", "reason": f"未知 verdict：{verdict!r}"}
        )

    # ── 跨篇来源重算：模型看不到全局引用，一致性只能由程序保证 ──
    withdrawn_keys = {k for k, v in by_key.items() if v.get("status") == WITHDRAWN}
    for c in cross:
        srcs = list(c.get("source_insights") or [])
        kept = [s for s in srcs if source_key(s) not in withdrawn_keys]
        removed = len(srcs) - len(kept)
        c["source_insights"] = kept
        if not removed:
            c.setdefault("status", ACTIVE)
            continue
        if kept:
            c["status"] = PARTIAL
            c.setdefault("reasons", []).append(f"{removed} 条来源已撤回")
        else:
            c["status"] = WITHDRAWN
            c.setdefault("reasons", []).append("全部来源已撤回")
        ledger.append(
            {
                "cross_title": c.get("title"),
                "action": c["status"],
                "removed_sources": removed,
                "remaining": len(kept),
            }
        )

    return {
        "insights": work,
        "cross_insights": cross,
        "ledger": ledger,
        "uncertain": uncertain,
        "summary": {
            "withdrawn": sum(1 for i in work if i.get("status") == WITHDRAWN),
            "revised": sum(1 for i in work if i.get("status") == REVISED),
            "cross_partial": sum(1 for c in cross if c.get("status") == PARTIAL),
            "cross_withdrawn": sum(1 for c in cross if c.get("status") == WITHDRAWN),
            "uncertain": len(uncertain),
        },
    }
