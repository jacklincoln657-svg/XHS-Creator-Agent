"""跨组阶段的稳定性对照：同一输入、同一 Prompt，只改温度，跑两次比对来源配对。

⚠️ 这是**一次性诊断脚本**，不是链路的一部分，也不应被生产代码引用。
   它只读磁盘上已保存的局部结果，只调用跨组一次/多次，用来判断
   「配对不稳定」是采样随机性，还是 Prompt 判据本身不可判定。

用法（默认复用 data/raw/b_stage2_grouped 下最新的 local*_auto.json）：
    .venv\\Scripts\\python.exe experiments\\b_cross_stability.py --repeat 2 --temperature 0
    .venv\\Scripts\\python.exe experiments\\b_cross_stability.py --from-dir data/raw/b_stage2_grouped/run2

判定口径：
    - 完全同源：两次条目的 source_insight_ids 集合相同
    - 最佳匹配覆盖率：对方条目覆盖本条目来源的比例
    - 只统计通过 audit_crossgroup 的有效条目
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "experiments"))

from b_stage2_grouped import (  # noqa: E402
    OUT_DIR,
    active,
    audit_crossgroup,
    build_cross_prompt,
    build_llm,
    call,
)
from b_stage2_smoke import RUN_DIR, load_insights  # noqa: E402

OUT_SUB = OUT_DIR


def load_local(dirpath: Path, groups: list[list[str]], sfx: str) -> list[dict]:
    """读回已保存的局部结果；缺任何一组就报错，不静默用半套输入。"""
    local_results = []
    for gi, group in enumerate(groups, start=1):
        path = dirpath / f"local{gi}{sfx}.json"
        if not path.exists():
            raise FileNotFoundError(f"缺少局部结果：{path}")
        local_results.append(
            {
                "group": group,
                "result": json.loads(path.read_text(encoding="utf-8")),
                "known": load_insights(group),
            }
        )
    return local_results


def compare(runs: list[list[dict]]) -> dict:
    """按来源集合对照多次运行。只做程序能确定的事，不判断语义对错。"""
    base = runs[0]
    stats = []
    for other in runs[1:]:
        exact = 0
        full_cover = 0
        covers = []
        for ci in other:
            src = set(ci["source_insight_ids"])
            best = max(base, key=lambda c: len(set(c["source_insight_ids"]) & src), default=None)
            if best is None:
                continue
            ov = len(set(best["source_insight_ids"]) & src)
            if set(best["source_insight_ids"]) == src:
                exact += 1
            if ov == len(src):
                full_cover += 1
            covers.append(round(ov / len(src), 2) if src else 0)
        stats.append(
            {
                "counts": [len(r) for r in runs],
                "exact_same_source": exact,
                "full_cover": full_cover,
                "compared": len(other),
                "avg_best_cover": round(sum(covers) / len(covers), 3) if covers else 0,
            }
        )
    return stats


def main() -> None:
    repeat = 2
    temperature = 0.0
    from_dir: Path | None = None
    if "--repeat" in sys.argv:
        repeat = int(sys.argv[sys.argv.index("--repeat") + 1])
    if "--temperature" in sys.argv:
        temperature = float(sys.argv[sys.argv.index("--temperature") + 1])
    if "--from-dir" in sys.argv:
        from_dir = ROOT / sys.argv[sys.argv.index("--from-dir") + 1]

    groups, all_notes, sfx = active()
    src_dir = from_dir or OUT_DIR
    local_results = load_local(src_dir, groups, sfx)
    all_known = {i["insight_id"]: i for i in load_insights(all_notes)}

    request = json.loads((RUN_DIR / "request.json").read_text(encoding="utf-8"))
    brief = request.get("research_brief") or {}
    prompt, _, _ = build_cross_prompt(local_results, all_known, brief)

    OUT_SUB.mkdir(parents=True, exist_ok=True)
    llm = build_llm(temperature)
    print(f"温度 {temperature}，重复 {repeat} 次，局部结果来自 {src_dir}")

    runs: list[list[dict]] = []
    for k in range(1, repeat + 1):
        stem = f"cross_t{temperature}_r{k}"
        result, st = call(llm, prompt, stem)
        rep = audit_crossgroup(result, local_results, all_known, groups)
        print(
            f"  第{k}次：原始 {len(result.get('cross_group') or [])} 条，"
            f"有效 {len(rep['valid_cross_group'])} 条，覆盖 {rep['coverage']}，耗时 {st['elapsed']}s"
        )
        runs.append(rep["valid_cross_group"])

    for s in compare(runs):
        print(
            f"\n对照：条目数 {s['counts']}，完全同源 {s['exact_same_source']}/{s['compared']}，"
            f"最佳匹配全覆盖 {s['full_cover']}/{s['compared']}，"
            f"平均最佳覆盖率 {s['avg_best_cover']}"
        )


if __name__ == "__main__":
    main()
