"""B 阶段 1（同篇洞察整理）小规模真实验证。

只做验证，不接入生产链路。用法：
    .venv\\Scripts\\python.exe experiments\\b_stage1_smoke.py --note 6aafac47
    .venv\\Scripts\\python.exe experiments\\b_stage1_smoke.py --note 6aafac47 --round 2

读取旧 run 的 b_layer.json 与 insight_comments.json，按篇分组后对指定的一篇调用模型。
程序负责：组装输入、校验记录完整性、反查证据坐标、打印规模与耗时。
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

PROMPT = ROOT / "app" / "prompts" / "insight_user_insight_stage1_prompt.txt"
BACKFILL_PROMPT = ROOT / "app" / "prompts" / "insight_user_insight_stage1_backfill_prompt.txt"
RUN_DIR = ROOT / "data" / "raw" / "research_runs" / "07497440775948d7bfeea2760b1be3e6"
OUT_DIR = ROOT / "data" / "raw" / "b_stage1_smoke"
#: 单次输出上限：长 JSON（多条洞察 × 完整段落）。与 A2 同样留足 reasoning 余量。
MAX_OUTPUT_TOKENS = 64000


def load_inputs() -> tuple[dict, dict]:
    b_layer = json.loads((RUN_DIR / "b_layer.json").read_text(encoding="utf-8"))
    comments = json.loads((RUN_DIR / "insight_comments.json").read_text(encoding="utf-8"))
    notes = {n["note_id"]: n for n in comments["notes"]}
    return b_layer, notes


def group_by_note(records: list[dict]) -> dict[str, list[int]]:
    """按 evidence 的第一条坐标把记录归到笔记下（record_id 即 b_layer 中的下标）。"""
    per_note: dict[str, list[int]] = defaultdict(list)
    for i, r in enumerate(records):
        per_note[r["evidence"][0]["note_id"]].append(i)
    return per_note


def records_block(records: list[dict], ids: list[int]) -> str:
    lines = []
    for i in ids:
        r = records[i]
        ev = ", ".join(f"{e['note_id'][:8]}#{e['index']}" for e in r["evidence"])
        dist = f" | 区分: {r['distinction']}" if r["distinction"] else ""
        lines.append(
            f"[{i}] {r['label']} | {r['observation']}{dist}"
            f" | 支持数: {r['support_count']} | 证据: {ev}"
        )
    return "\n".join(lines)


def validate(result: dict, ids: list[int], records: list[dict]) -> list[str]:
    """完整性不变量 + 坐标反查。模型只给整数 record_id，坐标由程序展开。"""
    problems: list[str] = []
    if result.get("note_id") is None:
        problems.append("缺少 note_id")

    assigned: list[int] = []
    for k, ins in enumerate(result.get("insights") or [], start=1):
        srids = ins.get("source_record_ids") or []
        if not srids:
            problems.append(f"insights[{k}] 没有 source_record_ids")
        for rid in srids:
            if not isinstance(rid, int) or rid not in ids:
                problems.append(f"insights[{k}] 引用了不在本次输入的 record_id: {rid!r}")
            else:
                assigned.append(rid)
        for key in ("title", "content"):
            if not str(ins.get(key) or "").strip():
                problems.append(f"insights[{k}] 缺少 {key}")
        if "tensions" not in ins:
            problems.append(f"insights[{k}] 缺少 tensions 字段（可为空字符串）")

    unassigned = [u.get("record_id") for u in result.get("unassigned") or []]
    for rid in unassigned:
        if rid not in ids:
            problems.append(f"unassigned 引用了不在本次输入的 record_id: {rid!r}")
        u = next((x for x in result.get("unassigned") or [] if x.get("record_id") == rid), {})
        if not str(u.get("reason") or "").strip():
            problems.append(f"unassigned[{rid}] 缺少 reason")

    covered = set(assigned) | set(unassigned)
    missing = sorted(set(ids) - covered)
    extra = sorted(covered - set(ids))
    if missing:
        problems.append(f"未被覆盖的记录 {len(missing)} 条: {missing[:20]}")
    if extra:
        problems.append(f"多出的记录: {extra}")
    return problems


def expand_evidence(result: dict, records: list[dict]) -> dict:
    """把 source_record_ids 展开为原始坐标，供报告与追溯使用。"""
    for ins in result.get("insights") or []:
        refs: list[dict] = []
        for rid in ins.get("source_record_ids") or []:
            refs.extend(records[rid]["evidence"])
        seen, uniq = set(), []
        for e in refs:
            key = (e["note_id"], e["index"])
            if key not in seen:
                seen.add(key)
                uniq.append({"note_id": e["note_id"], "index": e["index"]})
        ins["evidence_refs"] = uniq
    return result


def coverage(result: dict, ids: list[int]) -> tuple[set[int], set[int], set[int]]:
    """返回 (已归入洞察的, 已列 unassigned 的, 未被覆盖的)。"""
    assigned = {
        rid
        for ins in result.get("insights") or []
        for rid in (ins.get("source_record_ids") or [])
        if isinstance(rid, int)
    }
    unassigned = {
        u.get("record_id") for u in result.get("unassigned") or [] if isinstance(u.get("record_id"), int)
    }
    return assigned, unassigned, set(ids) - (assigned | unassigned)


def backfill(
    llm,
    result: dict,
    missing: list[int],
    records: list[dict],
    ctx: dict,
) -> dict:
    """一次定向补漏：只发缺失记录，只允许归入已有洞察或列入 unassigned。"""
    existing = "\n".join(
        f"- {ins.get('title')}：{ins.get('content')}" for ins in result.get("insights") or []
    )
    prompt = BACKFILL_PROMPT.read_text(encoding="utf-8").format(
        subject=ctx["subject"],
        task_goal=ctx["task_goal"],
        note_id=ctx["note_id"],
        note_title=ctx["note_title"],
        existing_block=existing,
        missing_block=records_block(records, missing),
    )
    (OUT_DIR / f"{ctx['stem']}.backfill.prompt.txt").write_text(prompt, encoding="utf-8")

    t0 = time.time()
    resp = llm.invoke(prompt, max_tokens=MAX_OUTPUT_TOKENS)
    raw = str(resp.content)
    print(f"backfill elapsed={time.time() - t0:.0f}s usage={getattr(resp, 'usage_metadata', {}) or {}}")
    (OUT_DIR / f"{ctx['stem']}.backfill.raw.txt").write_text(raw, encoding="utf-8")

    cleaned = re.sub(r"^```(?:json)?|```$", "", raw.strip(), flags=re.MULTILINE).strip()
    try:
        data = json.loads(cleaned)
    except json.JSONDecodeError as exc:
        print(f"⚠️ 补漏输出无法解析（raw 已保存）：{exc}")
        return result

    by_title = {str(ins.get("title") or ""): ins for ins in result.get("insights") or []}
    for a in data.get("assignments") or []:
        rid, title = a.get("record_id"), str(a.get("insight_title") or "")
        if rid not in missing:
            print(f"⚠️ 补漏返回了不在缺失集合中的 record_id: {rid!r}")
            continue
        target = by_title.get(title)
        if target is None:
            print(f"⚠️ 补漏引用了不存在的洞察标题: {title!r}（record_id={rid}）")
            continue
        target.setdefault("source_record_ids", []).append(rid)

    for u in data.get("unassigned") or []:
        rid = u.get("record_id")
        if rid not in missing:
            print(f"⚠️ 补漏返回了不在缺失集合中的 record_id: {rid!r}")
            continue
        result.setdefault("unassigned", []).append(
            {"record_id": rid, "reason": str(u.get("reason") or "（模型未给原因）")}
        )
    return result


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--note", required=True, help="note_id 前缀，例如 6aafac47")
    ap.add_argument("--round", default="1", help="输出文件名后缀，避免覆盖上一次结果")
    args = ap.parse_args()

    b_layer, notes = load_inputs()
    records = b_layer["records"]
    per_note = group_by_note(records)

    matches = [nid for nid in per_note if nid.startswith(args.note)]
    if len(matches) != 1:
        raise SystemExit(f"note 前缀匹配到 {len(matches)} 篇：{matches}")
    note_id = matches[0]
    ids = sorted(per_note[note_id])
    note = notes.get(note_id) or {}

    request = json.loads((RUN_DIR / "request.json").read_text(encoding="utf-8"))
    brief = request.get("research_brief") or {}
    prompt = PROMPT.read_text(encoding="utf-8").format(
        subject=brief.get("subject") or "",
        task_goal=brief.get("task_goal") or "",
        content_angle=brief.get("content_angle") or "",
        note_id=note_id,
        note_title=note.get("title") or "（无标题）",
        note_body=(note.get("body") or "（未采集正文）"),
        records_block=records_block(records, ids),
    )

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    stem = f"{note_id[:8]}_r{args.round}"
    (OUT_DIR / f"{stem}.prompt.txt").write_text(prompt, encoding="utf-8")
    print(f"note={note_id} records={len(ids)} prompt_chars={len(prompt)}")

    from app.services.comment.comment_analyzer import build_comment_llm

    llm = build_comment_llm(temperature=0.2)
    t0 = time.time()
    resp = llm.invoke(prompt, max_tokens=MAX_OUTPUT_TOKENS)
    elapsed = time.time() - t0
    raw = str(resp.content)
    usage = getattr(resp, "usage_metadata", {}) or {}
    meta = getattr(resp, "response_metadata", {}) or {}
    print(
        f"elapsed={elapsed:.0f}s finish_reason={meta.get('finish_reason')!r} "
        f"usage={usage}"
    )
    (OUT_DIR / f"{stem}.raw.txt").write_text(raw, encoding="utf-8")

    cleaned = re.sub(r"^```(?:json)?|```$", "", raw.strip(), flags=re.MULTILINE).strip()
    try:
        result = json.loads(cleaned)
    except json.JSONDecodeError as exc:
        raise SystemExit(f"JSON 解析失败（raw 已保存）：{exc}")

    problems = validate(result, ids, records)

    # 一次定向补漏：只发缺失记录。再缺的由程序兜底，不再重试。
    _, _, missing = coverage(result, ids)
    if missing:
        print(f"\n未被覆盖 {len(missing)} 条，执行一次定向补漏：{sorted(missing)}")
        result = backfill(
            llm,
            result,
            sorted(missing),
            records,
            {
                "subject": brief.get("subject") or "",
                "task_goal": brief.get("task_goal") or "",
                "note_id": note_id,
                "note_title": note.get("title") or "（无标题）",
                "stem": stem,
            },
        )
        assigned, unassigned_ids, still_missing = coverage(result, ids)
        if still_missing:
            print(f"⚠️ 补漏后仍缺 {len(still_missing)} 条，由程序兜底写入 unassigned：{sorted(still_missing)}")
            for rid in sorted(still_missing):
                result.setdefault("unassigned", []).append(
                    {"record_id": rid, "reason": "dropped_by_model（定向补漏后仍未被处理）"}
                )
        problems = validate(result, ids, records)

    result = expand_evidence(result, records)
    (OUT_DIR / f"{stem}.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    insights = result.get("insights") or []
    unassigned = result.get("unassigned") or []
    print(f"\ninsights={len(insights)} unassigned={len(unassigned)}")
    multi = sum(1 for i in insights if len(i.get("source_record_ids") or []) > 1)
    print(f"其中多条记录合成的洞察: {multi}")
    with_tension = sum(1 for i in insights if str(i.get("tensions") or "").strip())
    print(f"带 tensions 的洞察: {with_tension}")
    needs_ctx = sum(
        len(i.get("needs_context") or []) for i in insights
    ) + sum(1 for u in unassigned if u.get("needs_context"))
    print(f"标记需要补充上下文: {needs_ctx}")

    print(f"\n结构问题: {len(problems)}")
    for p in problems:
        print(f"  - {p}")


if __name__ == "__main__":
    main()
