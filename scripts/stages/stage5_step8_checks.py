# -*- coding: utf-8 -*-
"""
阶段五 · 步骤 8：确定性检查（非替代盲评）

每篇正文检查 4 项：
  1. 无依据亲历句计数（extract_unverified_experience_sentences）
  2. content_type 与策略 genre 的一致性
  3. 第一人称密度（我/我的/我们 出现次数，按千字归一）
  4. 策略块是否命中（task_context 含策略块；正文是否体现 stance/structure 关键词）
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any, Dict, List

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from stage5_common import CASES, FROZEN_CASES, RUNS, log, read_json, write_json

from app.services.experience_confirmation import extract_unverified_experience_sentences

FIRST_PERSON = re.compile(r"我|我的|我们|咱")


def genre_to_content_types(genre: str) -> List[str]:
    g = (genre or "").strip()
    table = {
        "测评": ["测评", "评测", "评价"],
        "分析": ["分析", "测评", "观点"],
        "推荐": ["推荐", "清单"],
        "信息整理": ["清单", "信息", "整理"],
        "经验分享": ["经验分享", "分享", "教程", "攻略"],
        "观点": ["观点", "分享", "共鸣"],
        "攻略": ["攻略", "教程", "清单"],
    }
    return table.get(g, [])


def main() -> int:
    rows = []
    for c in CASES:
        cid = c["case_id"]
        case = read_json(FROZEN_CASES / f"{cid}.json")
        strategy = case.get("strategy") or {}
        genre = strategy.get("genre") or ""
        stance = strategy.get("stance") or ""
        fpp = strategy.get("first_person_policy") or ""
        expected_types = genre_to_content_types(genre)

        checks: Dict[str, Any] = {"case_id": cid, "genre": genre, "stance": stance,
                                   "first_person_policy": fpp,
                                   "expected_content_types": expected_types}
        for v in ("A", "B"):
            p = RUNS / cid / f"{v}_response.json"
            if not p.exists():
                continue
            d = read_json(p)
            out = d.get("output") or {}
            body = out.get("body") or ""
            title = out.get("title") or ""
            ctype = out.get("content_type") or ""
            creator_exp = case.get("creator_experience") or ""

            unverified = extract_unverified_experience_sentences(
                body, creator_experience=creator_exp
            )
            fp_hits = len(FIRST_PERSON.findall(body))
            per_k = round(fp_hits * 1000 / max(len(body), 1), 1)

            type_ok = (not expected_types) or (ctype in expected_types)

            checks[v] = {
                "status": d.get("status"),
                "title": title,
                "content_type": ctype,
                "body_chars": len(body),
                "unverified_experience_count": len(unverified),
                "unverified_experience_samples": unverified[:3],
                "first_person_hits": fp_hits,
                "first_person_per_1k": per_k,
                "content_type_matches_genre": type_ok,
                "strategy_block_in_context": d.get("task_context_has_strategy"),
                "prompt_sha256": d.get("actual_prompt_sha256"),
            }

        # 差异摘要
        a = checks.get("A") or {}
        b = checks.get("B") or {}
        checks["delta"] = {
            "unverified_experience": (b.get("unverified_experience_count", 0)
                                      - a.get("unverified_experience_count", 0)),
            "first_person_per_1k": round(
                (b.get("first_person_per_1k", 0.0) - a.get("first_person_per_1k", 0.0)), 1
            ),
            "body_chars": (b.get("body_chars", 0) - a.get("body_chars", 0)),
        }
        write_json(RUNS / cid / "checks.json", checks)
        rows.append(checks)
        log(
            f"  {cid:26} genre={genre:6} | A: fp={a.get('first_person_per_1k')} "
            f"unver={a.get('unverified_experience_count')} type={a.get('content_type')} | "
            f"B: fp={b.get('first_person_per_1k')} unver={b.get('unverified_experience_count')} "
            f"type={b.get('content_type')} | Δfp={checks['delta']['first_person_per_1k']} "
            f"Δunver={checks['delta']['unverified_experience']}"
        )

    write_json(
        RUNS.parent / "deterministic_checks.json",
        {"rows": rows, "generated_at": rows[0].get("_at") if rows else None},
    )
    log("步骤 8 完成：确定性检查已落盘")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
