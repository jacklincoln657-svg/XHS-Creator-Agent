# -*- coding: utf-8 -*-
"""历史实验 Prompt 的按需还原（阶段四后）。

背景
----
阶段四（统一 Writer 核）把 `app/prompts/content_generation_prompt_direct_exp.txt`
的内容并入全局唯一基线 `app/prompts/content_generation_prompt.txt`，并删除了该实验文件。

为了**不丢失历史实验的可复现性**，逐字副本冻结在：

    data/debug/creation_core_merge_stage4/frozen/content_generation_prompt_direct_exp.txt
    sha256 = d540ed6c7864a71f124dc4237006268fd0c16ac34d174a55b0742f614ac0f690

历史 A/B 脚本（run_direct_writer_prompt_ab*.py、run_direct_expression_strategy_ab_s3.py、
run_domain_*_ab_*.py）在需要重跑时调用 `ensure_exp_prompt()`，按需把冻结副本还原到
`app/prompts/_archive/` 下（`resolve_prompt_template_path` 强制 Prompt 必须位于 app/prompts/ 内；
放在子目录而非根目录，是为了让 `app/prompts/` 根目录常态只有一份完整正文 Prompt）。

**还原的是历史证据，不是恢复第二份基线。** 生产环境不调用本模块；
`app/prompts/` 下常态仍只有一份完整正文 Prompt。
"""

from __future__ import annotations

import hashlib
import importlib.util
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FROZEN_REL = "data/debug/creation_core_merge_stage4/frozen/content_generation_prompt_direct_exp.txt"
FROZEN_PATH = ROOT / FROZEN_REL
FROZEN_SHA256 = "d540ed6c7864a71f124dc4237006268fd0c16ac34d174a55b0742f614ac0f690"
# 还原到 app/prompts/_archive/ 子目录（仍在 app/prompts/ 内，满足 Prompt 路径安全校验），
# 使 app/prompts/ 根目录常态只有一份完整正文 Prompt。
EXP_PROMPT_REL = "app/prompts/_archive/content_generation_prompt_direct_exp.txt"
EXP_PROMPT_PATH = ROOT / EXP_PROMPT_REL


def ensure_exp_prompt() -> str:
    """确保历史实验 Prompt 存在于 app/prompts/ 下，返回其相对路径。

    - 已存在 → 直接返回（不校验内容，保证历史脚本可自行复现当时的实验文件）。
    - 不存在 → 从冻结副本还原（校验 sha256）。
    """
    if EXP_PROMPT_PATH.exists():
        return EXP_PROMPT_REL

    if not FROZEN_PATH.exists():
        raise FileNotFoundError(
            f"历史实验 Prompt 已删除且冻结副本缺失，无法重跑该历史实验。\n"
            f"期望冻结副本：{FROZEN_REL}\n"
            f"如需复现，请手工从 data/debug/creation_core_merge_stage4/baseline_snapshot/ "
            f"恢复该文件到 app/prompts/ 下。"
        )

    digest = hashlib.sha256(FROZEN_PATH.read_bytes()).hexdigest()
    if digest != FROZEN_SHA256:
        raise ValueError(
            f"冻结副本 sha256 不匹配：期望 {FROZEN_SHA256}，实际 {digest}"
        )

    EXP_PROMPT_PATH.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(FROZEN_PATH, EXP_PROMPT_PATH)
    return EXP_PROMPT_REL


def load_module(name: str = "archived_exp_prompt"):
    """按文件路径加载本模块（scripts 目录不是包，脚本可能被当作顶层模块运行）。"""
    spec = importlib.util.spec_from_file_location(name, Path(__file__).resolve())
    if spec is None or spec.loader is None:  # pragma: no cover
        raise ImportError(f"cannot load archived_exp_prompt from {__file__}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module
