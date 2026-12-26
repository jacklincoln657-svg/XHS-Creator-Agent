# -*- coding: utf-8 -*-
"""
阶段五 · 步骤 10（第一阶段）：生成盲评材料（X/Y 随机映射，映射独立存放）

严格规则：
  - 每案例把 A/B 正文随机映射为 X/Y
  - 映射写入 mapping_hidden_until_round2.json，**评价文本中不含任何 A/B 线索**
  - 评价者（下一阶段的我）只看 blind_review/bodies/{case}.json 的 X/Y 两篇
"""

from __future__ import annotations

import json
import random
import sys
from pathlib import Path
from typing import Any, Dict

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from stage5_common import BLIND, CASES, RUNS, log, read_json, utc_now, write_json

BLIND_BODIES = BLIND / "bodies"
BLIND_MAP = BLIND / "mapping_hidden_until_round2.json"

# 固定随机种子 → 映射可复现；但映射与正文顺序分离，落盘在独立文件
SEED = 20261102


def main() -> int:
    BLIND_BODIES.mkdir(parents=True, exist_ok=True)
    rng = random.Random(SEED)
    mapping: Dict[str, Any] = {}

    for c in CASES:
        cid = c["case_id"]
        case_dir = RUNS / cid
        a_p, b_p = case_dir / "A_response.json", case_dir / "B_response.json"
        if not (a_p.exists() and b_p.exists()):
            continue
        a = read_json(a_p)
        b = read_json(b_p)
        if a.get("status") != "ok" or b.get("status") != "ok":
            continue

        # 随机决定谁在 X 位
        a_is_x = rng.random() < 0.5
        pair = {"A": a, "B": b}
        x_body = pair["A" if a_is_x else "B"]
        y_body = pair["B" if a_is_x else "A"]

        payload = {
            "case_id": cid,
            "X": {
                "title": (x_body.get("output") or {}).get("title") or "",
                "body": (x_body.get("output") or {}).get("body") or "",
            },
            "Y": {
                "title": (y_body.get("output") or {}).get("title") or "",
                "body": (y_body.get("output") or {}).get("body") or "",
            },
        }
        write_json(BLIND_BODIES / f"{cid}.json", payload)
        mapping[cid] = {
            "X": "A" if a_is_x else "B",
            "Y": "B" if a_is_x else "A",
            "seed": SEED,
        }
        log(f"  {cid:26} X/Y 已生成（映射已隔离存放）")

    write_json(
        BLIND_MAP,
        {"seed": SEED, "mapping": mapping, "note": "揭盲前不得读取本文件", "created_at": utc_now()},
    )
    log(f"步骤 10a 完成：{len(mapping)} 案例盲评材料就绪")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
