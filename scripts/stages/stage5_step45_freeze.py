# -*- coding: utf-8 -*-
"""
阶段五 · 步骤 4-5：冻结 effective_tone + 落盘双 Prompt 副本并锁定 sha

步骤 4：derive_tone_from_strategy 解析一次，写入 frozen/cases/{case}.json
步骤 5：旧基线 Prompt 落 app/prompts/_archive/（生产代码目录内，阶段四已建），
        新基线落 frozen/；两者 LF 归一化 sha 校验必须与计划一致。
"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from stage5_common import (
    ARCHIVE,
    CASES,
    FROZEN,
    FROZEN_CASES,
    NEW_PROMPT,
    OLD_PROMPT_ARCHIVE_NAME,
    OLD_PROMPT_ARCHIVE_REL,
    SHA_NEW_EXPECTED,
    SHA_OLD_EXPECTED,
    STAGE4_OLD,
    derive_effective_tone,
    log,
    read_json,
    sha_lf,
    sha_text,
    utc_now,
    write_json,
)

from app.services.direct_expression_strategy import ExpressionStrategy


def main() -> int:
    # ---------------- 步骤 4：effective_tone ----------------
    log("步骤 4：解析并冻结 effective_tone（纯函数）")
    tone_rows = []
    for c in CASES:
        cid = c["case_id"]
        p = FROZEN_CASES / f"{cid}.json"
        case = read_json(p)
        strat = case.get("strategy")
        if not strat:
            log(f"!! {cid}: 冻结包缺 strategy → 中止")
            return 2
        model = ExpressionStrategy.model_validate(strat)
        et = derive_effective_tone(model)
        if not et:
            log(f"!! {cid}: effective_tone 解析为空 → 中止")
            return 2
        # 幂等校验
        if derive_effective_tone(model) != et:
            log(f"!! {cid}: effective_tone 不幂等 → 中止")
            return 3
        case["effective_tone"] = et
        case["effective_tone_source"] = "derive_tone_from_strategy"
        case["effective_tone_sha256"] = sha_text(et)
        case["tone_aligned_across_variants"] = True
        write_json(p, case)
        tone_rows.append((cid, et, case.get("frozen_tone")))
        log(f"  {cid:26} frozen_tone={case.get('frozen_tone')!r:12} → effective_tone={et!r}")

    # ---------------- 步骤 5：双 Prompt 副本 + sha ----------------
    log("步骤 5：落盘双 Prompt 副本并锁定 sha256")

    old_text = STAGE4_OLD.read_text(encoding="utf-8-sig").replace("\r\n", "\n")
    new_text = NEW_PROMPT.read_text(encoding="utf-8-sig").replace("\r\n", "\n")

    old_sha = sha_text(old_text)
    new_sha = sha_text(new_text)
    log(f"  旧基线 LF sha = {old_sha}")
    log(f"  新基线 LF sha = {new_sha}")
    if old_sha != SHA_OLD_EXPECTED:
        log(f"!! 旧基线 sha 不符预期 {SHA_OLD_EXPECTED} → 中止")
        return 4
    if new_sha != SHA_NEW_EXPECTED:
        log(f"!! 新基线 sha 不符预期 {SHA_NEW_EXPECTED} → 中止")
        return 4
    if old_sha == new_sha:
        log("!! 旧新 sha 相同 → 自变量失效，中止")
        return 5

    # 落盘：旧基线进 app/prompts/_archive/（resolve_prompt_template_path 唯一允许位置）
    ARCHIVE.mkdir(parents=True, exist_ok=True)
    old_archive = ARCHIVE / OLD_PROMPT_ARCHIVE_NAME
    old_archive.write_text(old_text, encoding="utf-8")
    # 新基线副本进 frozen/（证据留档；运行时用默认全局路径）
    frozen_old = FROZEN / "prompt_old.txt"
    frozen_new = FROZEN / "prompt_new.txt"
    frozen_old.write_text(old_text, encoding="utf-8")
    frozen_new.write_text(new_text, encoding="utf-8")

    # 复核落盘副本 sha 一致
    for label, path, expect in (
        ("archive_old", old_archive, old_sha),
        ("frozen_old", frozen_old, old_sha),
        ("frozen_new", frozen_new, new_sha),
    ):
        got = sha_lf(path)
        if got != expect:
            log(f"!! {label} sha 落盘后不一致 → 中止")
            return 6
        log(f"  {label:12} {path.relative_to(ROOT).as_posix()}  sha={got[:16]}  OK")

    # 校验旧 Prompt 可被生产加载路径解析
    from app.services.content_service import resolve_prompt_template_path

    try:
        rp = resolve_prompt_template_path(OLD_PROMPT_ARCHIVE_REL)
        log(f"  旧 Prompt 加载路径校验：OK → {rp.name}")
    except Exception as e:
        log(f"!! 旧 Prompt 无法经生产路径加载：{type(e).__name__}: {e} → 中止")
        return 7

    write_json(
        FROZEN / "prompt_manifest.json",
        {
            "old": {
                "source": str(STAGE4_OLD.relative_to(ROOT)).replace("\\", "/"),
                "runtime_path": OLD_PROMPT_ARCHIVE_REL,
                "sha256_lf": old_sha,
                "bytes": len(old_text.encode("utf-8")),
            },
            "new": {
                "source": "app/prompts/content_generation_prompt.txt",
                "runtime_path": "app/prompts/content_generation_prompt.txt",
                "sha256_lf": new_sha,
                "bytes": len(new_text.encode("utf-8")),
            },
            "tones": [
                {"case_id": c, "frozen_tone": ft, "effective_tone": et}
                for c, et, ft in tone_rows
            ],
            "frozen_at": utc_now(),
        },
    )
    log("步骤 4-5 完成：effective_tone 已冻结，双 Prompt sha 已锁定")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
