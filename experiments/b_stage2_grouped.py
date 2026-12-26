"""阶段 2 的 3+2 分组验证：两组局部调用 + 一次跨组整合。

只做验证，不接入生产链路。用法：
    .venv\\Scripts\\python.exe experiments\\b_stage2_grouped.py

复用 b_stage2_smoke 的输入构造、校验与程序修正逻辑；跨组阶段用单独的 Prompt。
"""

from __future__ import annotations

import json
import re
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "experiments"))

from b_stage2_smoke import (  # noqa: E402
    MAX_OUTPUT_TOKENS,
    REQUEST_TIMEOUT,
    RUN_DIR,
    insights_block,
    load_insights,
    repair_cross,
    validate,
)

LOCAL_PROMPT = ROOT / "app" / "prompts" / "insight_user_insight_stage2_prompt.txt"
CROSS_PROMPT = ROOT / "app" / "prompts" / "insight_user_insight_stage2_crossgroup_prompt.txt"
OUT_DIR = ROOT / "data" / "raw" / "b_stage2_grouped"
ALL_NOTES = ["6ad4db2b", "6afe9964", "6aafac47", "6a65b773", "6ad07414"]
#: 跨组阶段给独立洞察的摘要长度上限（字符）。只压缩长度，不改语义。
SUMMARY_CHARS = 60
#: 单个局部组允许的洞察数上限。实测 71–82 条（约 1.4–1.7 万字符）稳定可用，
#: 225 条一次调用不可用；取 85 作为略高于已验证规模的安全值。
MAX_INSIGHTS_PER_GROUP = 85
#: 3+2：按洞察数从多到少，前 3 篇一组。
GROUPS = [["6ad07414", "6ad4db2b", "6aafac47"], ["6afe9964", "6a65b773"]]
#: 8 篇 3+3+2：按各篇洞察数均衡，每组约 71–82 条（不拆分单篇笔记）。
GROUPS_8 = [
    ["6af400a1", "6ad4db2b"],
    ["6afc9b8b", "6aafac47", "6afe9964"],
    ["6ad07414", "6b0d8e11", "6a65b773"],
]


def auto_groups(
    insights: list[dict], max_per_group: int = MAX_INSIGHTS_PER_GROUP
) -> list[list[str]]:
    """按笔记自动分组：均衡装箱，不拆分单篇笔记。

    - 单篇洞察数就超过上限时，它自己成一组（单篇不可拆分）。
    - 其余按洞察数从大到小，依次放进当前最少的组（最长处理时间优先）。
    这样各组规模尽可能接近，而不是「先塞满第一组」。
    """
    per_note: dict[str, int] = {}
    for i in insights:
        stem = i["note_id"][:8]
        per_note[stem] = per_note.get(stem, 0) + 1

    order = sorted(per_note, key=lambda n: (-per_note[n], n))
    total = sum(per_note.values())
    n_groups = max(1, -(-total // max_per_group))  # 向上取整

    bins: list[list[str]] = [[] for _ in range(n_groups)]
    loads = [0] * n_groups
    for note in order:
        if per_note[note] > max_per_group:
            bins.append([note])
            loads.append(per_note[note])
            continue
        k = min(range(len(bins)), key=lambda j: (loads[j], j))
        bins[k].append(note)
        loads[k] += per_note[note]

    bins = [sorted(b) for b in bins if b]
    return sorted(bins, key=lambda b: -sum(per_note[n] for n in b))


def active() -> tuple[list[list[str]], list[str], str]:
    """返回 (分组, 全部笔记, 输出后缀)。

    默认按输入自动分组；`--set8` / `--set5` 保留手工分组用于复现实验。
    """
    if "--set8" in sys.argv:
        return GROUPS_8, [n for g in GROUPS_8 for n in g], "_8"
    if "--set5" in sys.argv:
        return GROUPS, ALL_NOTES, ""
    notes = sorted({i["note_id"][:8] for i in load_insights()})
    groups = auto_groups(load_insights())
    return groups, notes, "_auto"


def build_llm(temperature: float = 0.2):
    from app.core.config import settings
    from langchain_openai import ChatOpenAI

    kwargs = {
        "model": settings.openai_model,
        "temperature": temperature,
        "api_key": settings.openai_api_key,
        "timeout": REQUEST_TIMEOUT,
        "max_retries": 0,
    }
    if settings.openai_base_url:
        kwargs["base_url"] = settings.openai_base_url
    return ChatOpenAI(**kwargs)


def parse(raw: str) -> dict:
    cleaned = re.sub(r"^```(?:json)?|```$", "", raw.strip(), flags=re.MULTILINE).strip()
    return json.loads(cleaned)


def call(llm, prompt: str, stem: str) -> tuple[dict, dict]:
    (OUT_DIR / f"{stem}.prompt.txt").write_text(prompt, encoding="utf-8")
    t0 = time.time()
    resp = llm.invoke(prompt, max_tokens=MAX_OUTPUT_TOKENS)
    elapsed = time.time() - t0
    raw = str(resp.content)
    usage = getattr(resp, "usage_metadata", {}) or {}
    (OUT_DIR / f"{stem}.raw.txt").write_text(raw, encoding="utf-8")
    print(
        f"[{stem}] prompt_chars={len(prompt)} elapsed={elapsed:.0f}s "
        f"output_tokens={usage.get('output_tokens')}"
    )
    result = parse(raw)
    (OUT_DIR / f"{stem}.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return result, {"prompt_chars": len(prompt), "elapsed": round(elapsed, 1), "usage": usage}


def build_cross_prompt(
    local_results: list[dict], all_known: dict[str, dict], brief: dict
) -> tuple[str, list[str], list[str]]:
    """构造跨组 Prompt 的甲、乙两块。

    甲（局部跨篇）：完整传递，不压缩。
    乙（独立洞察）：只给 insight_id + note_id + 一句截取摘要。

    ⚠️ 每行都标出所属 `组N`：否则模型看不出哪些来源真的跨组，
       只会把局部结论重述一遍。组号与 `audit_crossgroup` 的 gmap 同一口径。
    """
    note_group = {
        note[:8]: gi for gi, lr in enumerate(local_results, start=1) for note in lr["group"]
    }
    covered: set[str] = set()
    cross_lines: list[str] = []
    standalone_ids: list[str] = []
    seen: set[str] = set()

    for gi, lr in enumerate(local_results, start=1):
        for ci in lr["result"].get("cross_insights") or []:
            ids = [s["insight_id"] for s in ci.get("source_insights") or []]
            covered.update(ids)
            cross_lines.append(
                f"- [组{gi}] {ci['title']}\n  共同点：{ci['shared_ground']}\n"
                f"  差异：{ci['differences']}\n  来源：{', '.join(ids)}"
            )

    for lr in local_results:
        for st in lr["result"].get("standalone_insights") or []:
            sid = st["insight_id"]
            if sid in covered or sid in seen:
                continue
            seen.add(sid)
            standalone_ids.append(sid)

    standalone_lines = []
    for sid in standalone_ids:
        v = all_known.get(sid, {})
        summary = brief_summary(v.get("title", ""), v.get("content", ""))
        stem = v.get("note_id", "")[:8]
        if stem not in note_group:
            # 组标签错会直接误导模型做「跨组」判断，宁可报错也不静默写组0。
            raise KeyError(f"{sid} 的 note_id={v.get('note_id', '')} 不属于任何分组")
        standalone_lines.append(
            f"- {sid} （note_id={v.get('note_id', '')}，组{note_group[stem]}）{summary}"
        )

    prompt = CROSS_PROMPT.read_text(encoding="utf-8").format(
        group_count=len(local_results),
        subject=brief.get("subject") or "",
        task_goal=brief.get("task_goal") or "",
        cross_block="\n".join(cross_lines) or "（无）",
        standalone_block="\n".join(standalone_lines) or "（无）",
    )
    return prompt, cross_lines, standalone_lines


def brief_summary(title: str, content: str, limit: int = SUMMARY_CHARS) -> str:
    """确定性截取：标题 + 正文首段，去掉多余空白后截断。

    ⚠️ 不调用模型、不做关键词匹配或相似度计算：只是压缩长度，
    不改变语义，也不替模型做归并。
    """
    text = f"{title}：{content}" if title else content
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit].rstrip() + "…"


def audit_crossgroup(
    cg: dict, local_results: list[dict], all_known: dict, groups: list[list[str]]
) -> dict:
    """跨组结果的结构与归宿校验（只做程序能确定的事）。

    ⚠️ 不替模型做语义判断，也**不猜测**错误的 insight_id 本来想指哪一条。
    同一洞察参与多个有效关联时**保留**，不做机械去重。
    """
    gmap = {n: gi for gi, g in enumerate(groups) for n in g}
    # 模型自己声明「无法判断」的条目，不能再被当作某条关联的证据。
    cannot_judge_ids = {c.get("insight_id") for c in cg.get("cannot_judge") or []}

    # 局部阶段已成立的跨篇（合法成果，不是错误）
    local_cross_ids: set[str] = set()
    local_standalone_ids: set[str] = set()
    for lr in local_results:
        for ci in lr["result"].get("cross_insights") or []:
            local_cross_ids.update(
                s["insight_id"] for s in ci.get("source_insights") or []
                if s.get("insight_id") in all_known
            )
        for st in lr["result"].get("standalone_insights") or []:
            if st.get("insight_id") in all_known:
                local_standalone_ids.add(st["insight_id"])

    valid: list[dict] = []
    invalid: list[dict] = []
    for ci in cg.get("cross_group") or []:
        ids = ci.get("source_insight_ids") or []
        unknown = [i for i in ids if i not in all_known]
        known_ids = [i for i in ids if i in all_known]
        gs = {gmap.get(all_known[i]["note_id"][:8]) for i in known_ids}
        reason = None
        conflicted = [i for i in known_ids if i in cannot_judge_ids]
        if unknown:
            reason = f"引用不存在的 insight_id：{unknown}（不自动替换）"
        elif conflicted:
            reason = f"引用了模型自己声明无法判断的洞察：{conflicted}"
        elif len(known_ids) < 2:
            reason = "有效来源少于 2 条"
        elif len(gs) < 2:
            reason = "来源只涉及一个分组，不是跨组关联"
        if reason:
            invalid.append(
                {"title": ci.get("title"), "reason": reason, "source_insight_ids": ids}
            )
        else:
            valid.append(ci)

    still_cross = {i for ci in valid for i in ci["source_insight_ids"]}
    # 模型仍可能输出 standalone（旧格式兼容）：保留，但不作为归宿依据。
    standalone = list(cg.get("standalone") or [])
    already = {s.get("insight_id") for s in standalone} | set(local_cross_ids)
    already |= set(local_standalone_ids)
    already |= {c.get("insight_id") for c in cg.get("cannot_judge") or []}

    # 局部阶段的独立身份就是合法归宿：显式落到最终清单里，不让它只存在于统计口径中。
    for sid in sorted(local_standalone_ids - still_cross):
        if any(s.get("insight_id") == sid for s in standalone):
            continue
        standalone.append({"insight_id": sid, "reason": "局部阶段判定独立，跨组未引用"})

    restored: list[str] = []
    for ci in invalid:
        for sid in ci["source_insight_ids"]:
            if sid not in all_known or sid in still_cross or sid in already:
                continue
            standalone.append(
                {"insight_id": sid, "reason": "程序恢复：所在跨组条目被判定无效"}
            )
            already.add(sid)
            restored.append(sid)

    # 最终归宿核对：局部阶段已有的归宿（跨篇来源 / 独立）本身就是合法归宿，
    # 不要求模型重新分配。
    covered = set(still_cross) | local_cross_ids | local_standalone_ids
    covered |= {s.get("insight_id") for s in standalone}
    covered |= {c.get("insight_id") for c in cg.get("cannot_judge") or []}
    missing = sorted(set(all_known) - covered)
    for sid in missing:
        standalone.append({"insight_id": sid, "reason": "程序恢复：模型未给出归宿"})
    covered |= set(missing)

    # 同一洞察不得既在跨组来源中、又在独立归宿中。
    # 跨组关联是更具体的结论，优先保留；独立清单里重复的那一份剔除。
    duplicated = sorted(still_cross & {s.get("insight_id") for s in standalone})
    if duplicated:
        standalone = [s for s in standalone if s.get("insight_id") not in still_cross]

    return {
        "valid_cross_group": valid,
        "invalid_cross_group": invalid,
        "standalone": standalone,
        "restored": restored,
        "missing": missing,
        "duplicated": duplicated,
        "coverage": f"{len(covered & set(all_known))}/{len(all_known)}",
        "fabricated_ids": sorted(
            {i for ci in invalid for i in ci["source_insight_ids"] if i not in all_known}
        ),
    }


def show_groups() -> None:
    """只读：打印自动分组结果与各组规模，不调用模型。"""
    insights = load_insights()
    per_note: dict[str, int] = {}
    for i in insights:
        stem = i["note_id"][:8]
        per_note[stem] = per_note.get(stem, 0) + 1
    groups = auto_groups(insights)
    print(f"笔记 {len(per_note)} 篇，洞察 {len(insights)} 条，上限 {MAX_INSIGHTS_PER_GROUP} -> {len(groups)} 组")
    loads = []
    for gi, g in enumerate(groups, start=1):
        n = sum(per_note[x] for x in g)
        loads.append(n)
        detail = "、".join(f"{x}({per_note[x]})" for x in g)
        print(f"  组{gi}: {n} 条 | {detail}")
    if loads:
        print(f"  均衡度：最大 {max(loads)} / 最小 {min(loads)} / 极差 {max(loads) - min(loads)}")
    covered = [x for g in groups for x in g]
    print(f"  覆盖：{len(covered)} 篇，去重 {len(set(covered))} 篇，无遗漏 {set(covered) == set(per_note)}")


def dry_run() -> None:
    """只读：用已保存的局部结果检查压缩后的跨组输入，不调用模型。"""
    groups, all_notes, sfx = active()
    request = json.loads((RUN_DIR / "request.json").read_text(encoding="utf-8"))
    brief = request.get("research_brief") or {}
    local_results = []
    for gi, group in enumerate(groups, start=1):
        result = json.loads((OUT_DIR / f"local{gi}{sfx}.json").read_text(encoding="utf-8"))
        local_results.append({"group": group, "result": result, "known": load_insights(group)})
    all_known = {i["insight_id"]: i for i in load_insights(all_notes)}

    prompt, cross_lines, standalone_lines = build_cross_prompt(local_results, all_known, brief)
    i1 = prompt.index("### 甲、")
    i2 = prompt.index("### 乙、")
    i3 = prompt.index("## 输出格式")
    cross_block = prompt[i1:i2]
    stand_block = prompt[i2:i3]

    old = OUT_DIR / f"crossgroup{sfx}.prompt.txt"
    old_chars = len(old.read_text(encoding="utf-8")) if old.exists() else None

    print(f"总字符 {len(prompt)}（原 {old_chars}，减少 {old_chars - len(prompt)}）"
          if old_chars else f"总字符 {len(prompt)}")
    print(f"  模板 {(i1) + len(prompt) - i3}")
    print(f"  甲 跨篇块 {len(cross_block)} 字符 / {len(cross_lines)} 条")
    print(f"  乙 独立块 {len(stand_block)} 字符 / {len(standalone_lines)} 条")

    # 乙块完整性：每条都要有 id、note_id、非空摘要
    bad = []
    for line in standalone_lines:
        sid = line.split()[1]
        if "（note_id=" not in line or all_known.get(sid, {}).get("note_id") not in line:
            bad.append(sid)
        elif len(line.split("）", 1)[-1].strip()) < 10:
            bad.append(sid)
    print(f"  乙块缺 id/note_id/摘要的条目：{bad or '无'}")

    # 程序恢复的 57 条是否仍在乙块
    restored = [i for i in all_known if i not in {
        s["insight_id"] for lr in local_results
        for c in lr["result"].get("cross_insights") or []
        for s in c.get("source_insights") or []
    } and any(
        s.get("insight_id") == i and "程序" in str(s.get("reason") or "")
        for lr in local_results for s in lr["result"].get("standalone_insights") or []
    )]
    standalone_ids = {line.split()[1] for line in standalone_lines}
    print(f"  程序恢复的独立洞察 {len(restored)} 条，全部在乙块：{set(restored) <= standalone_ids}")

    # 反事实：模型不引用任何独立洞察时，程序是否全部保留
    rep = audit_crossgroup({"cross_group": []}, local_results, all_known, groups)
    print(f"  空 cross_group 时：覆盖 {rep['coverage']}，无人归属 {rep['missing']}，"
          f"重复归属 {rep['duplicated']}，独立归宿 {len(rep['standalone'])} 条")


def audit_existing() -> None:
    """只读：对已保存的结果做结构与归宿校验，不调用模型。"""
    groups, all_notes, sfx = active()
    local_results = []
    for gi, group in enumerate(groups, start=1):
        result = json.loads((OUT_DIR / f"local{gi}{sfx}.json").read_text(encoding="utf-8"))
        local_results.append({"group": group, "result": result, "known": load_insights(group)})
    cg = json.loads((OUT_DIR / f"crossgroup{sfx}.json").read_text(encoding="utf-8"))
    all_known = {i["insight_id"]: i for i in load_insights(all_notes)}

    rep = audit_crossgroup(cg, local_results, all_known, groups)
    print(f"跨组条目：有效 {len(rep['valid_cross_group'])} / 无效 {len(rep['invalid_cross_group'])}")
    for ci in rep["invalid_cross_group"]:
        print(f"  [无效] {ci['title']} | {ci['reason']}")
    print(f"\n虚构 ID：{rep['fabricated_ids']}")
    print(f"程序恢复为独立：{len(rep['restored'])} 条")
    print(f"模型未给归宿、由程序补齐：{rep['missing']}")
    print(f"重复归属：{rep['duplicated']}")
    print(f"最终覆盖：{rep['coverage']}")

    reused = {}
    for ci in rep["valid_cross_group"]:
        for sid in ci["source_insight_ids"]:
            reused[sid] = reused.get(sid, 0) + 1
    multi = {k: v for k, v in reused.items() if v > 1}
    print(f"\n参与多个有效跨组关联的洞察（保留，非错误）：{multi}")

    (OUT_DIR / "audit.json").write_text(
        json.dumps(rep, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def main() -> None:
    if "--audit" in sys.argv:
        audit_existing()
        return
    if "--dry-run" in sys.argv:
        dry_run()
        return
    if "--groups" in sys.argv:
        show_groups()
        return
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    groups, all_notes, sfx = active()
    request = json.loads((RUN_DIR / "request.json").read_text(encoding="utf-8"))
    brief = request.get("research_brief") or {}
    llm = build_llm()
    stats: list[dict] = []

    # ⚠️ 各组之间没有依赖，必须并发：串行时总耗时是各组相加，
    #    并发后只是最慢那组的时间（实测 40s + 11s vs max(40s, 11s)）。
    from concurrent.futures import ThreadPoolExecutor

    jobs = []
    for gi, group in enumerate(groups, start=1):
        insights = load_insights(group)
        known = {i["insight_id"]: i for i in insights}
        prompt = LOCAL_PROMPT.read_text(encoding="utf-8").format(
            subject=brief.get("subject") or "",
            task_goal=brief.get("task_goal") or "",
            content_angle=brief.get("content_angle") or "",
            note_count=len(group),
            insights_block=insights_block(insights),
        )
        jobs.append((gi, group, insights, known, prompt))

    def run_local(job):
        gi, group, insights, known, prompt = job
        result, st = call(llm, prompt, f"local{gi}{sfx}")
        st["stage"] = f"局部组{gi}"
        return gi, group, insights, known, result, st

    local_results: list[dict] = []
    with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
        finished = list(pool.map(run_local, jobs))
    for gi, group, insights, known, result, st in sorted(finished):
        stats.append(st)
        problems = validate(result, insights)
        print(f"  组{gi} 结构问题（修正前）: {len(problems)}")
        for line in repair_cross(result, insights):
            print(f"  程序修正：{line}")
        problems = validate(result, insights)
        print(f"  组{gi} 结构问题（修正后）: {len(problems)}")
        for p in problems:
            print(f"    - {p}")
        # 修正后的结果回写，保证磁盘上的局部结果与跨组阶段实际使用的一致。
        (OUT_DIR / f"local{gi}{sfx}.json").write_text(
            json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        local_results.append({"group": group, "result": result, "known": known})

    # ── 跨组阶段 ──
    all_known: dict[str, dict] = {}
    for lr in local_results:
        all_known.update(lr["known"])

    # ⚠️ 只有一组时没有「跨组」可言：跳过调用，直接按局部结果做归宿核对。
    if len(groups) >= 2:
        prompt, cross_lines, standalone_lines = build_cross_prompt(local_results, all_known, brief)
        result, st = call(llm, prompt, f"crossgroup{sfx}")
        st["stage"] = "跨组"
        stats.append(st)
        print("\n跨组结果：")
        print(f"  cross_group={len(result.get('cross_group') or [])} "
              f"standalone={len(result.get('standalone') or [])} "
              f"rejected_local={len(result.get('rejected_local') or [])} "
              f"cannot_judge={len(result.get('cannot_judge') or [])}")
    else:
        result = {}
        print("\n只有一组，跳过跨组整合。")

    # ⚠️ 审计是默认后处理：只有通过结构校验的结果才进入最终归宿核对。
    #    审计只拦截结构错误，不能证明语义正确，也不会把无效条目改写成有效结论。
    rep = audit_crossgroup(result, local_results, all_known, groups)
    print(f"\n审计：有效跨组 {len(rep['valid_cross_group'])} / 无效 {len(rep['invalid_cross_group'])}")
    for ci in rep["invalid_cross_group"]:
        print(f"  [无效] {ci['title']} | {ci['reason']}")
    print(f"  虚构 ID：{rep['fabricated_ids']}")
    print(f"  模型未给归宿、程序补齐：{rep['missing']}")
    print(f"  最终覆盖：{rep['coverage']}")
    print("\n有效跨组关联：")
    for c in rep["valid_cross_group"]:
        print(f"  {c.get('title')} | {c.get('source_insight_ids')}")

    (OUT_DIR / f"audit{sfx}.json").write_text(
        json.dumps(rep, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    print("\n调用统计：")
    for s in stats:
        print(f"  {s['stage']:<6} prompt_chars={s['prompt_chars']:<6} elapsed={s['elapsed']}s "
              f"output_tokens={s['usage'].get('output_tokens')}")
    (OUT_DIR / f"stats{sfx}.json").write_text(
        json.dumps(stats, ensure_ascii=False, indent=2), encoding="utf-8"
    )


if __name__ == "__main__":
    main()
