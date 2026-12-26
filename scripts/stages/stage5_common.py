# -*- coding: utf-8 -*-
"""
阶段五：跨题材创作质量对照验证 —— 公共底座（步骤 1-5 复用）

只做「冻结与装配」，不含任何正文生成。
生产代码零修改：本文件只读取既有服务与冻结产物，并写入 data/debug/creation_quality_stage5/。
"""

from __future__ import annotations

import hashlib
import json
import shutil
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.core.config import settings
from app.models.schemas import ContentGenerateRequest, NoteItem
from app.services.content_opportunity import format_selected_opportunity_block
from app.services.content_service import DEFAULT_CONTENT_PROMPT_PATH, render_prompt
from app.services.direct_expression_strategy import (
    ExpressionStrategy,
    format_strategy_constraint_block,
)
from app.services.direct.insights_service import items_to_note_items
from app.services.direct_strategy_context import derive_tone_from_strategy
from app.services.experience_confirmation import DIRECT_AUTHENTICITY_BLOCK
from app.services.research.run_store import load_result
from app.services.writing_intent import compose_ammo_goal, merge_writing_context_blocks

OUT = ROOT / "data" / "debug" / "creation_quality_stage5"
FROZEN = OUT / "frozen"
FROZEN_CASES = FROZEN / "cases"
FROZEN_INSIGHTS = FROZEN / "frozen_insights"
RUNS = OUT / "runs"
BLIND = OUT / "blind_review"
ARCHIVE = ROOT / "app" / "prompts" / "_archive"

S3_FROZEN = ROOT / "data" / "debug" / "direct_expression_strategy_ab_s3" / "frozen_inputs"
S3_STRATEGY = ROOT / "data" / "debug" / "direct_expression_strategy_ab_s3" / "strategy_outputs"
STAGE4_OLD = (
    ROOT
    / "data"
    / "debug"
    / "creation_core_merge_stage4"
    / "baseline_snapshot"
    / "app__prompts__content_generation_prompt.txt"
)
NEW_PROMPT = ROOT / "app" / "prompts" / "content_generation_prompt.txt"

OLD_PROMPT_ARCHIVE_NAME = "content_generation_prompt_old_baseline.txt"
OLD_PROMPT_ARCHIVE_REL = f"app/prompts/_archive/{OLD_PROMPT_ARCHIVE_NAME}"

SHA_OLD_EXPECTED = "bc89cd292b67ac4b0204bef81acc519cf1b613f72586c6b6980550d0d6bda7d0"
SHA_NEW_EXPECTED = "49c98a678e37edcdc6307a7bd18813503e72974ef35ef5e526976d964e216fb9"

# 8 个案例：6 个直接复用阶段三冻结包，2 个为待补冻结的新增候选
CASES: List[Dict[str, Any]] = [
    {
        "case_id": "neutral_ln2_design",
        "source": "s3_frozen",
        "genre_slot": "测评/评价分析",
        "counts_for_core": True,
    },
    {
        "case_id": "neutral_vocaloid_release",
        "source": "s3_frozen",
        "genre_slot": "信息整理/清单",
        "counts_for_core": True,
    },
    {
        "case_id": "game_recommendation",
        "source": "s3_frozen",
        "genre_slot": "游戏推荐",
        "counts_for_core": False,
        "note": "topic 含第一人称钩子；作泛化观察，不作核心门槛唯一依据",
    },
    {
        "case_id": "travel_guide",
        "source": "s3_frozen",
        "genre_slot": "攻略/教程",
        "counts_for_core": False,
        "note": "强实测先验边界案；可能 INCONCLUSIVE",
    },
    {
        "case_id": "co_living",
        "source": "s3_frozen",
        "genre_slot": "共鸣/观点表达",
        "counts_for_core": False,
    },
    {
        "case_id": "workplace",
        "source": "s3_frozen",
        "genre_slot": "共鸣/观点表达",
        "counts_for_core": False,
    },
    {
        "case_id": "psych_low_phase",
        "source": "new_candidate",
        "genre_slot": "温和自助/情绪调节",
        "counts_for_core": False,
        "run_id": "cc3e8f4220cb4e7fbbbd1128baa6f0ce",
        "task_id": "dt_1926286e23d449b789245600",
        "subject": "心理低谷期怎么慢慢走出来",
        "audience": "正在熬过低谷、想找一点可执行抓手的人",
        "task_goal": "写一篇温和、可执行的低谷期自我调节分享，给正在熬的人一点具体抓手",
        "content_angle": "从保住作息与身体的日常小动作切入，不写成功学，不诊断读者",
        "tone": "真实分享",
    },
    {
        "case_id": "anime_discussion",
        "source": "new_candidate",
        "genre_slot": "争议讨论/观点分歧",
        "counts_for_core": False,
        "run_id": "6aa1f22938054a9fa8d4b01e1488f717",
        "task_id": "dt_f2098221755f46b68c0954f8",
        "subject": "动漫",
        "audience": "看过几部异世界番、正在纠结要不要继续追的观众",
        "task_goal": "整理近期异世界番的讨论焦点，帮助读者判断这类作品值不值得看",
        "content_angle": "从评论区真实争议点切入，摆事实不做站队，不写成入坑安利",
        "tone": "真实分享",
    },
]


# ---------------------------------------------------------------- 基础工具


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def sha_text(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def sha_file(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def sha_lf(path: Path) -> str:
    """LF 归一化后的 sha（跨平台可比）。"""
    text = Path(path).read_text(encoding="utf-8-sig")
    return sha_text(text.replace("\r\n", "\n"))


def write_json(path: Path, payload: Any) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return path


def read_json(path: Path) -> Any:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def log(msg: str) -> None:
    print(f"[{utc_now()}] {msg}", flush=True)


# ---------------------------------------------------------------- 案例装配


def load_notes(run_id: str) -> Tuple[List[NoteItem], Dict[str, Any]]:
    payload = load_result(run_id) or {}
    items = payload.get("items") or []
    notes = items_to_note_items(items, max_notes=8)
    meta = {
        "run_id": run_id,
        "item_count": len(items),
        "note_count": len(notes),
        "note_titles": [n.title for n in notes],
    }
    return notes, meta


def build_base_context(case: Dict[str, Any]) -> str:
    """构造 task_context 基础块：写稿要求 + 创作意图 + 机会块 + Authenticity 块。

    与阶段三 _build_base_context 同构，保证 A/B 两组共用同一份基础上下文。
    """
    from app.services.writing_intent import format_task_context

    intent = format_task_context(
        research_subject=case.get("subject") or "",
        task_goal=case.get("task_goal") or "",
        content_angle=case.get("content_angle") or "",
    )
    aligned = merge_writing_context_blocks(
        case.get("aligned_base") or "",
        DIRECT_AUTHENTICITY_BLOCK,
    )
    opp_block = ""
    snap = case.get("opportunity_snapshot")
    if isinstance(snap, dict) and str(snap.get("title") or "").strip():
        try:
            opp_block = format_selected_opportunity_block(snap) or ""
        except Exception:
            opp_block = ""
    return merge_writing_context_blocks(aligned, intent, opp_block)


def load_s3_case(case_id: str) -> Dict[str, Any]:
    """读取阶段三冻结包 + 策略快照，组装成统一 case 结构。"""
    frozen = read_json(S3_FROZEN / f"{case_id}.json")
    strat_raw = read_json(S3_STRATEGY / f"{case_id}.json")
    strategy = ExpressionStrategy.model_validate(strat_raw["strategy"])
    return {
        "case_id": case_id,
        "source": "s3_frozen",
        "run_id": frozen["run_id"],
        "task_id": frozen.get("task_id"),
        "subject": frozen.get("subject") or "",
        "task_goal": frozen.get("task_goal") or "",
        "content_angle": frozen.get("content_angle") or "",
        "audience": frozen.get("audience") or "",
        "tone": frozen.get("tone") or "",
        "creator_experience": frozen.get("creator_experience") or "",
        "writing_constraints": frozen.get("writing_constraints") or "",
        "aligned_base": frozen.get("aligned_base") or "",
        "opportunity_snapshot": frozen.get("opportunity_snapshot"),
        "confirmed_topic": frozen.get("confirmed_topic") or "",
        "confirmed_reason": frozen.get("confirmed_reason") or "",
        "classification": frozen.get("classification"),
        "strategy": strategy,
        "strategy_status": strat_raw.get("status"),
        "strategy_constraint_block": strat_raw.get("constraint_block") or "",
        "strategy_source": "s3_frozen_strategy_output",
        "genre_slot": next(
            (c["genre_slot"] for c in CASES if c["case_id"] == case_id), ""
        ),
        "counts_for_core": next(
            (c.get("counts_for_core", False) for c in CASES if c["case_id"] == case_id),
            False,
        ),
    }


def derive_effective_tone(strategy: ExpressionStrategy) -> str:
    """解析实际 tone（纯函数，无 LLM）。

    derive_tone_from_strategy 接收 dict 形态的策略上下文，
    故这里传 model_dump 后的字典（与生产 direct_critic_service 用法一致）。
    """
    payload = (
        strategy.model_dump(mode="json")
        if isinstance(strategy, ExpressionStrategy)
        else dict(strategy or {})
    )
    return derive_tone_from_strategy({"strategy": payload})


def effective_tone_for(case: Dict[str, Any]) -> str:
    return derive_effective_tone(case["strategy"])
