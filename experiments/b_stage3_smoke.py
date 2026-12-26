"""B 阶段 3（上下文补充）小规模真实验证。

只做验证，不接入生产链路。用法：
    .venv\\Scripts\\python.exe experiments\\b_stage3_smoke.py
    .venv\\Scripts\\python.exe experiments\\b_stage3_smoke.py --dry-run

输入是阶段 1 已落盘结果里带 `needs_context` 的对象（阶段 2 不产生阶段 3 的输入）。
程序负责：收集目标、按坐标取回正文与评论原文、填写 `fetched`、应用撤回台账。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

PROMPT = ROOT / "app" / "prompts" / "insight_user_insight_stage3_prompt.txt"
RUN_DIR = ROOT / "data" / "raw" / "research_runs" / "07497440775948d7bfeea2760b1be3e6"
IN_DIR = ROOT / "data" / "raw" / "b_stage1_smoke"
OUT_DIR = ROOT / "data" / "raw" / "b_stage3_smoke"
MAX_OUTPUT_TOKENS = 16000


def load_inputs() -> tuple[dict, dict]:
    b_layer = json.loads((RUN_DIR / "b_layer.json").read_text(encoding="utf-8"))
    comments = json.loads((RUN_DIR / "insight_comments.json").read_text(encoding="utf-8"))
    notes = {n["note_id"]: n for n in comments["notes"]}
    return b_layer, notes


def collect_targets(stage1_files: list[Path]) -> list[dict]:
    """从阶段 1 结果里收集真正需要补充上下文的对象。

    `missing` 为「无」或空的不算目标：模型自己也认为没有缺失。
    """
    out: list[dict] = []
    for path in stage1_files:
        data = json.loads(path.read_text(encoding="utf-8"))
        note_id = data.get("note_id") or ""
        for k, ins in enumerate(data.get("insights") or []):
            for nc in ins.get("needs_context") or []:
                if not _real(nc):
                    continue
                out.append(
                    {
                        "record_id": nc.get("record_id"),
                        "missing": nc.get("missing") or "",
                        "affects": nc.get("affects") or "",
                        "owner": "insight",
                        "insight_title": ins.get("title"),
                        "insight_index": k,
                        "note_id": note_id,
                        "file": path.name,
                    }
                )
        for u in data.get("unassigned") or []:
            nc = u.get("needs_context")
            if not nc or not _real(nc):
                continue
            out.append(
                {
                    "record_id": u.get("record_id"),
                    "missing": nc.get("missing") or "",
                    "affects": nc.get("affects") or "",
                    "owner": "unassigned",
                    "insight_title": None,
                    "insight_index": None,
                    "note_id": note_id,
                    "file": path.name,
                }
            )
    return out


def _real(nc: dict) -> bool:
    missing = str(nc.get("missing") or "").strip()
    return bool(missing) and missing != "无"


def fetch_context(record_id: int, records: list[dict], notes: dict) -> dict:
    """按坐标取回该记录的正文与评论原文。取到什么就返回什么，取不到不编造。"""
    if not isinstance(record_id, int) or record_id >= len(records):
        return {"fetched": False, "reason": "record_id 越界", "evidence": []}
    rec = records[record_id]
    evidence = rec.get("evidence") or []
    got: list[dict] = []
    for e in evidence:
        note = notes.get(e.get("note_id")) or {}
        idx = e.get("index")
        body = note.get("body") or ""
        comments = note.get("comments") or []
        text = comments[idx] if isinstance(idx, int) and idx < len(comments) else ""
        if text:
            got.append({"coord": f"{e.get('note_id', '')[:8]}#{idx}", "text": text})
    return {
        "fetched": bool(got),
        "reason": "" if got else "原文不可得",
        "observation": rec.get("observation") or "",
        "evidence": got,
        "note_body": (notes.get(evidence[0]["note_id"]) or {}).get("body") or ""
        if evidence
        else "",
    }


def targets_block(targets: list[dict], contexts: dict[int, dict]) -> str:
    parts: list[str] = []
    for t in targets:
        c = contexts.get(t["record_id"], {})
        lines = [
            f"### record_id {t['record_id']}（{t['note_id'][:8] if t['note_id'] else '?'}）",
            f"原整理结论：{t['insight_title'] or '（未归入洞察，列为 unassigned）'}",
            f"缺失的背景：{t['missing']}",
            f"会影响什么判断：{t['affects']}",
            f"该记录的原始观察：{c.get('observation') or '（无）'}",
        ]
        if c.get("note_body"):
            lines.append(f"笔记正文：{c['note_body'][:3000]}")
        for e in c.get("evidence") or []:
            lines.append(f"评论原文（{e['coord']}）：{e['text']}")
        if not c.get("fetched"):
            lines.append("⚠️ 原文未取到。这种情况应判为仍无法判断，不得据此推翻原结论。")
        parts.append("\n".join(lines))
    return "\n\n".join(parts)


def parse(raw: str) -> dict:
    cleaned = re.sub(r"^```(?:json)?|```$", "", raw.strip(), flags=re.MULTILINE).strip()
    return json.loads(cleaned)


def validate(result: dict, targets: list[dict]) -> list[str]:
    problems: list[str] = []
    ids = {t["record_id"] for t in targets}
    seen: list[int] = []
    for k, r in enumerate(result.get("resolved") or [], start=1):
        rid = r.get("record_id")
        if rid not in ids:
            problems.append(f"resolved[{k}] 引用了不在目标中的 record_id: {rid!r}")
            continue
        seen.append(rid)
        if r.get("verdict") not in {"维持", "修正", "撤回", "仍无法判断"}:
            problems.append(f"resolved[{k}] verdict 非法: {r.get('verdict')!r}")
        if not str(r.get("update") or "").strip():
            problems.append(f"resolved[{k}] 缺少 update")
    for k, u in enumerate(result.get("unresolved") or [], start=1):
        rid = u.get("record_id")
        if rid not in ids:
            problems.append(f"unresolved[{k}] 引用了不在目标中的 record_id: {rid!r}")
            continue
        seen.append(rid)
        if not str(u.get("reason") or "").strip():
            problems.append(f"unresolved[{k}] 缺少 reason")
    missing = sorted(ids - set(seen))
    if missing:
        problems.append(f"目标记录未被处理: {missing}")
    dup = sorted({x for x in seen if seen.count(x) > 1})
    if dup:
        problems.append(f"同一 record_id 被处理多次: {dup}")
    return problems


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="只构造输入并统计，不调用模型")
    args = ap.parse_args()

    stage1_files = sorted(
        p
        for p in IN_DIR.glob("*.json")
        if ".backfill." not in p.name and p.name.endswith(f"_{os.environ.get('B_STAGE1_ROUND', 'r2')}.json")
    )
    targets = collect_targets(stage1_files)
    b_layer, notes = load_inputs()
    records = b_layer["records"]
    contexts = {t["record_id"]: fetch_context(t["record_id"], records, notes) for t in targets}

    request = json.loads((RUN_DIR / "request.json").read_text(encoding="utf-8"))
    brief = request.get("research_brief") or {}
    prompt = PROMPT.read_text(encoding="utf-8").format(
        subject=brief.get("subject") or "",
        task_goal=brief.get("task_goal") or "",
        targets_block=targets_block(targets, contexts),
    )

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    (OUT_DIR / "stage3.prompt.txt").write_text(prompt, encoding="utf-8")
    print(f"目标 {len(targets)} 条，prompt_chars={len(prompt)}")
    for t in targets:
        c = contexts[t["record_id"]]
        print(
            f"  record_id={t['record_id']} owner={t['owner']} fetched={c['fetched']} "
            f"证据 {len(c.get('evidence') or [])} 条 | {t['missing'][:30]}"
        )
    if args.dry_run:
        return

    from app.services.comment.comment_analyzer import build_comment_llm

    llm = build_comment_llm(temperature=0.2)
    t0 = time.time()
    resp = llm.invoke(prompt, max_tokens=MAX_OUTPUT_TOKENS)
    elapsed = time.time() - t0
    raw = str(resp.content)
    print(f"elapsed={elapsed:.0f}s usage={getattr(resp, 'usage_metadata', {}) or {}}")
    (OUT_DIR / "stage3.raw.txt").write_text(raw, encoding="utf-8")

    result = parse(raw)
    (OUT_DIR / "stage3.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    for p in validate(result, targets):
        print(f"  ⚠️ {p}")

    # fetched 由程序判定，不采信模型自报。
    fetched = {rid: bool(c.get("fetched")) for rid, c in contexts.items()}
    result = {**result}
    for r in result.get("resolved") or []:
        r["fetched"] = fetched.get(r.get("record_id"), False)
    for u in result.get("unresolved") or []:
        u["fetched"] = fetched.get(u.get("record_id"), False)
    (OUT_DIR / "stage3.with_fetched.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    from app.services.research.insight_withdrawal_ledger import apply_withdrawals

    insights = [ins for p in stage1_files for ins in json.loads(p.read_text(encoding="utf-8")).get("insights") or []]
    cross = json.loads(
        (
            ROOT
            / "data"
            / "raw"
            / "b_stage2_grouped"
            / os.environ.get("B_CROSS_FILE", "crossgroup_8.json")
        ).read_text(encoding="utf-8")
    ).get("cross_group") or []
    ledger = apply_withdrawals(insights, cross, result.get("resolved") or [], fetched=fetched)
    (OUT_DIR / "ledger.json").write_text(
        json.dumps(ledger, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(f"台账：{ledger['summary']}")
    for row in ledger["ledger"]:
        print(f"  {row}")


if __name__ == "__main__":
    main()
