import json
from pathlib import Path

# ⚠️ 仅适用于**旧版多层 Induction** 的产物（experiments/out/full_corpus/summary.json）。
# 该 summary 含 `layers` 字段；方案 B（单轮增量综合）的 summary 没有该字段，
# 因此本脚本**不能**用于查看 v2 / 当前实现的结果。
# 当前 B 层结果请用 `experiments/run_b_layer_timing.py` 或直接读 b_layer.json。

base = Path("experiments/out/full_corpus")
s = json.loads((base / "summary.json").read_text(encoding="utf-8"))
print("model", s["model"], "temp", s["temperature"], "batch", s["batch_size"],
      "layer_limit", s["layer_limit"])
print("corpus", s["corpus_notes"], "notes", s["corpus_comments"], "comments")
print("leaf", s["leaf_records"], "markers", s["minority_markers"],
      "final", s["final_records"], "total_s", s["total_seconds"])
print()
for m in s["layers"]:
    mi = m["minority"]
    md = m["minority_distinct"]
    ok = sum(1 for x in m["slices"] if x["status"] == "ok")
    bad = [x for x in m["slices"] if x["status"] != "ok"]
    print(
        "L%d: in %4d -> out %4d  ev %4d  single %3d  conflict %2d  "
        "minority %d/%d (distinct %d absorbed %d)  slices ok %d/%d  %.0fs"
        % (m["layer"], m["inputs"], m["outputs"], m["evidence_total"],
           m["single_evidence"], m["conflicts"], mi["alive"], mi["total"],
           md["distinct"], md["absorbed"], ok, len(m["slices"]), m["seconds"])
    )
    for b in bad:
        print("    slice", b["slice"], b["status"], b.get("error", "")[:100])
