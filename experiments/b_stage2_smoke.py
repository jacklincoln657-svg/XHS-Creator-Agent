"""B 阶段 2（跨篇关联分析）小规模真实验证。

只做验证，不接入生产链路。用法：
    .venv\\Scripts\\python.exe experiments\\b_stage2_smoke.py

读取 data/raw/b_stage1_smoke/ 下 8 篇的阶段 1 成果，一次调用做跨篇分析。
程序负责：生成 insight_id、组装输入、校验 ID 与覆盖率、统计。
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

PROMPT = ROOT / "app" / "prompts" / "insight_user_insight_stage2_prompt.txt"
SRC = ROOT / "data" / "raw" / "b_stage1_smoke"
RUN_DIR = ROOT / "data" / "raw" / "research_runs" / "07497440775948d7bfeea2760b1be3e6"
OUT_DIR = ROOT / "data" / "raw" / "b_stage2_smoke"
MAX_OUTPUT_TOKENS = 32000
#: 请求超时（秒）。不依赖 SDK 默认的 600 秒 read timeout。
#: ⚠️ 还必须同时把 max_retries 设为 0：SDK 默认重试 2 次 ⇒ 最坏总等待约 1800 秒。
REQUEST_TIMEOUT = 300
#: 同一篇有多次运行时只取最新一轮。
#: 可用环境变量 `B_STAGE1_ROUND=r3` 统一改写（用于整轮重跑后的对照）。
PICK = {
    "6a65b773": "r2",
    "6aafac47": "r1",
    "6ad07414": "r2",
    "6ad4db2b": "r2",
    "6af400a1": "r2",
    "6afc9b8b": "r2",
    "6afe9964": "r2",
    "6b0d8e11": "r2",
}
if os.environ.get("B_STAGE1_ROUND"):
    PICK = {k: os.environ["B_STAGE1_ROUND"] for k in PICK}


def load_insights(only: list[str] | None = None) -> list[dict]:
    """生成 insight_id = {note_id 前 8 位}-i{序号}，并保留溯源字段。"""
    out: list[dict] = []
    for stem, rnd in sorted(PICK.items()):
        if only and stem not in only:
            continue
        data = json.loads((SRC / f"{stem}_{rnd}.json").read_text(encoding="utf-8"))
        note_id = data.get("note_id") or stem
        for k, ins in enumerate(data.get("insights") or [], start=1):
            out.append(
                {
                    "insight_id": f"{stem}-i{k}",
                    "note_id": note_id,
                    "title": ins.get("title") or "",
                    "content": ins.get("content") or "",
                    "tensions": ins.get("tensions") or "",
                    "source_record_ids": ins.get("source_record_ids") or [],
                }
            )
    return out


def insights_block(insights: list[dict]) -> str:
    parts = []
    for i in insights:
        lines = [
            f"### {i['insight_id']} （note_id={i['note_id']}）",
            f"标题：{i['title']}",
            f"正文：{i['content']}",
        ]
        if i["tensions"]:
            lines.append(f"差异：{i['tensions']}")
        parts.append("\n".join(lines))
    return "\n\n".join(parts)


def validate(result: dict, insights: list[dict]) -> list[str]:
    problems: list[str] = []
    known = {i["insight_id"]: i for i in insights}

    used: list[str] = []
    for k, ci in enumerate(result.get("cross_insights") or [], start=1):
        for key in ("title", "content", "shared_ground", "differences"):
            if not str(ci.get(key) or "").strip():
                problems.append(f"cross_insights[{k}] 缺少 {key}")
        srcs = ci.get("source_insights") or []
        if len(srcs) < 2:
            problems.append(f"cross_insights[{k}] 来源少于 2 条（不是跨篇）")
        notes = set()
        for s in srcs:
            sid = s.get("insight_id")
            if sid not in known:
                problems.append(f"cross_insights[{k}] 引用了不存在的 insight_id: {sid!r}")
                continue
            used.append(sid)
            notes.add(known[sid]["note_id"])
            if s.get("note_id") and s["note_id"] != known[sid]["note_id"]:
                problems.append(f"cross_insights[{k}] {sid} 的 note_id 与阶段 1 不符")
        if len(notes) < 2:
            problems.append(f"cross_insights[{k}] 只涉及 {len(notes)} 篇笔记（同一篇内不算跨篇）")

    for k, st in enumerate(result.get("standalone_insights") or [], start=1):
        sid = st.get("insight_id")
        if sid not in known:
            problems.append(f"standalone_insights[{k}] 引用了不存在的 insight_id: {sid!r}")
            continue
        used.append(sid)
        if not str(st.get("reason") or "").strip():
            problems.append(f"standalone_insights[{k}] 缺少 reason")

    for k, b in enumerate(result.get("back_to_stage1") or [], start=1):
        sid = b.get("insight_id")
        if sid not in known:
            problems.append(f"back_to_stage1[{k}] 引用了不存在的 insight_id: {sid!r}")
            continue
        used.append(sid)
        if not str(b.get("problem") or "").strip():
            problems.append(f"back_to_stage1[{k}] 缺少 problem")

    missing = sorted(set(known) - set(used))
    if missing:
        problems.append(f"未被任何类别覆盖的洞察 {len(missing)} 条: {missing[:15]}")
    return problems


def repair_cross(result: dict, insights: list[dict]) -> list[str]:
    """丢弃来源不足 2 篇的跨篇条目，并把其来源洞察恢复为独立归宿。

    程序只纠正结构与归宿，不替模型重做语义判断：被丢弃的合并结论不保留。
    """
    known = {i["insight_id"]: i for i in insights}
    kept: list[dict] = []
    dropped: list[dict] = []
    for ci in result.get("cross_insights") or []:
        notes = {
            known[s["insight_id"]]["note_id"]
            for s in ci.get("source_insights") or []
            if s.get("insight_id") in known
        }
        if len(notes) >= 2:
            kept.append(ci)
        else:
            dropped.append(ci)

    # 仍被有效跨篇条目引用的洞察，保持在那里；其余恢复为独立。
    still_cross = {
        s.get("insight_id")
        for ci in kept
        for s in ci.get("source_insights") or []
    }
    already_standalone = {
        st.get("insight_id") for st in result.get("standalone_insights") or []
    }
    already_back = {b.get("insight_id") for b in result.get("back_to_stage1") or []}

    notes_of: dict[str, str] = {}
    for ci in dropped:
        for s in ci.get("source_insights") or []:
            sid = s.get("insight_id")
            if sid in known:
                notes_of[sid] = known[sid]["note_id"]

    standalone = list(result.get("standalone_insights") or [])
    for sid, note_id in notes_of.items():
        if sid in still_cross or sid in already_standalone or sid in already_back:
            continue
        standalone.append(
            {
                "insight_id": sid,
                "note_id": note_id,
                "reason": "程序恢复：原跨篇条目来源不足 2 篇，已作废",
            }
        )

    result["cross_insights"] = kept
    result["_dropped_cross"] = [
        {"title": ci.get("title"), "reason": "来源不足 2 篇笔记"} for ci in dropped
    ]

    # ⚠️ 兜底：模型可能整条漏掉某个洞察（既不在跨篇、也不在独立/回退）。
    #    不补的话它会在后续阶段彻底消失，所以在这里强制给一个归宿。
    covered = still_cross | {s.get("insight_id") for s in standalone}
    covered |= {b.get("insight_id") for b in result.get("back_to_stage1") or []}
    missing = sorted(set(known) - covered)
    for sid in missing:
        standalone.append(
            {
                "insight_id": sid,
                "note_id": known[sid]["note_id"],
                "reason": "程序兜底：模型未给出归宿",
            }
        )
    result["standalone_insights"] = standalone

    return [
        f"作废 {len(dropped)} 条无效跨篇条目，恢复 {len(notes_of)} 条洞察为独立",
        f"兜底补齐 {len(missing)} 条模型漏掉的洞察：{missing}",
    ]


def id_report(result: dict, insights: list[dict]) -> None:
    """按篇统计 ID 引用：正确、重复、虚构、遗漏。"""
    by_note: dict[str, list[str]] = {}
    for i in insights:
        by_note.setdefault(i["note_id"], []).append(i["insight_id"])
    valid = {i["insight_id"] for i in insights}

    cited: list[str] = []
    for ci in result.get("cross_insights") or []:
        cited += [s.get("insight_id") for s in ci.get("source_insights") or []]
    for key in ("standalone_insights", "back_to_stage1"):
        cited += [x.get("insight_id") for x in result.get(key) or []]

    fabricated = [c for c in cited if c not in valid]
    dup = sorted({c for c in cited if cited.count(c) > 1})
    covered = {c for c in cited if c in valid}

    print(f"\n{'笔记':<10}{'洞察':>5}{'已引用':>7}{'遗漏':>5}{'虚构':>5}")
    for note, ids in sorted(by_note.items()):
        fab = sum(1 for c in fabricated if str(c).startswith(note[:8]))
        print(
            f"{note[:8]:<10}{len(ids):>5}{len(set(ids) & covered):>7}"
            f"{len(set(ids) - covered):>5}{fab:>5}"
        )
    print(f"合计：引用 {len(cited)} 次，去重 {len(set(cited))}，重复 {len(dup)}，虚构 {len(fabricated)}")
    if fabricated:
        print(f"虚构 ID 示例：{sorted(set(fabricated))[:10]}")


def main() -> None:
    import argparse

    ap = argparse.ArgumentParser()
    ap.add_argument(
        "--notes",
        default="",
        help="只跑指定的笔记（逗号分隔的 note_id 前 8 位）；留空则跑全部 8 篇",
    )
    ap.add_argument("--tag", default="", help="输出文件名后缀，用于区分不同规模的实验")
    args = ap.parse_args()
    only = [s.strip() for s in args.notes.split(",") if s.strip()] or None

    insights = load_insights(only)
    if not insights:
        raise SystemExit(f"未找到阶段 1 结果：{SRC}")
    tag = f"_{args.tag}" if args.tag else ""

    request = json.loads((RUN_DIR / "request.json").read_text(encoding="utf-8"))
    brief = request.get("research_brief") or {}
    note_count = len({i["note_id"] for i in insights})
    prompt = PROMPT.read_text(encoding="utf-8").format(
        subject=brief.get("subject") or "",
        task_goal=brief.get("task_goal") or "",
        content_angle=brief.get("content_angle") or "",
        note_count=note_count,
        insights_block=insights_block(insights),
    )

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    (OUT_DIR / f"stage2{tag}.prompt.txt").write_text(prompt, encoding="utf-8")
    (OUT_DIR / f"stage2{tag}.input.json").write_text(
        json.dumps(insights, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(
        f"insights={len(insights)} notes={note_count} prompt_chars={len(prompt)} "
        f"timeout={REQUEST_TIMEOUT}s max_tokens={MAX_OUTPUT_TOKENS}"
    )

    # ⚠️ 超时与重试必须在**构造**时设置：
    #    - `bind(timeout=...)` 可生效，但 `bind(max_retries=...)` 会被当作请求参数
    #      传给 API ⇒ `TypeError: Completions.create() got an unexpected keyword argument`。
    #    - SDK 默认 read timeout 600s × (1 + 2 次重试) ⇒ 最坏约 1800s，
    #      实验 C 曾因此跑到 621s 仍无返回。
    #    不修改公共函数 `build_comment_llm()`，实验脚本内单独构造。
    from app.core.config import settings
    from langchain_openai import ChatOpenAI

    kwargs = {
        "model": settings.openai_model,
        "temperature": 0.2,
        "api_key": settings.openai_api_key,
        "timeout": REQUEST_TIMEOUT,
        "max_retries": 0,
    }
    if settings.openai_base_url:
        kwargs["base_url"] = settings.openai_base_url
    llm = ChatOpenAI(**kwargs)
    t0 = time.time()
    try:
        resp = llm.invoke(prompt, max_tokens=MAX_OUTPUT_TOKENS)
    except Exception as exc:  # noqa: BLE001 - 超时/网络错误必须可见，而不是无声挂住
        print(f"调用失败，耗时 {time.time() - t0:.0f}s：{type(exc).__name__}: {exc}")
        raise SystemExit(1) from exc
    elapsed = time.time() - t0
    raw = str(resp.content)
    meta = getattr(resp, "response_metadata", {}) or {}
    print(
        f"elapsed={elapsed:.0f}s finish_reason={meta.get('finish_reason')!r} "
        f"usage={getattr(resp, 'usage_metadata', {}) or {}}"
    )
    (OUT_DIR / f"stage2{tag}.raw.txt").write_text(raw, encoding="utf-8")

    cleaned = re.sub(r"^```(?:json)?|```$", "", raw.strip(), flags=re.MULTILINE).strip()
    try:
        result = json.loads(cleaned)
    except json.JSONDecodeError as exc:
        raise SystemExit(f"JSON 解析失败（raw 已保存）：{exc}")

    result["_input_insight_count"] = len(insights)
    result["_input_note_count"] = note_count
    result["_elapsed_sec"] = round(elapsed, 1)
    result["_prompt_chars"] = len(prompt)
    (OUT_DIR / f"stage2{tag}.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    cross = result.get("cross_insights") or []
    standalone = result.get("standalone_insights") or []
    back = result.get("back_to_stage1") or []
    print(f"\ncross_insights={len(cross)} standalone={len(standalone)} back_to_stage1={len(back)}")

    print("\n跨篇洞察涉及笔记数：")
    for ci in cross:
        notes = {s.get("note_id") for s in ci.get("source_insights") or []}
        print(f"  {len(notes)} 篇 | {ci.get('title')}")

    problems = validate(result, insights)
    print(f"\n结构问题（修正前）: {len(problems)}")
    for p in problems:
        print(f"  - {p}")

    for line in repair_cross(result, insights):
        print(f"\n程序修正：{line}")
    problems = validate(result, insights)
    print(f"结构问题（修正后）: {len(problems)}")
    for p in problems:
        print(f"  - {p}")

    (OUT_DIR / f"stage2{tag}.repaired.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    id_report(result, insights)


if __name__ == "__main__":
    main()
