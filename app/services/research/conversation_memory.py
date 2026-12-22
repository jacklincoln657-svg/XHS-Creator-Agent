"""选题对齐对话记忆：可见聊天进上下文，暗桩/采集流水不进。不调 LLM 摘要。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from app.services.research.research_state_block import (
    build_research_state_summary,
    research_gaps,
)

CONTEXT_CHAR_LIMIT = 5000
RECENT_FULL_ASSISTANTS = 3
ASSISTANT_HEAD = 250
ASSISTANT_TAIL = 100

SKIP_ACTIONS = {
    "select_opportunity",
    "start_run",
    "targeted_preview",
    "run_done",
    "run_done_targeted",
    "reanalyze",
}
CRAWL_ACTIONS = {
    "start_run",
    "targeted_preview",
    "run_done",
    "run_done_targeted",
}

DEBUG_CONTEXT_PATH = Path("data/debug/intent/last_conversation_context.txt")
DEBUG_TURN_PATH = Path("data/debug/intent/last_material_turn.json")


def clip_assistant(text: str, head: int = ASSISTANT_HEAD, tail: int = ASSISTANT_TAIL) -> str:
    s = str(text or "")
    if len(s) <= head + tail + 1:
        return s
    return s[:head] + "…" + s[-tail:]


def _is_hidden_stake(msg: Dict[str, Any]) -> bool:
    action = str(msg.get("action") or "")
    if action in SKIP_ACTIONS:
        return True
    if str(msg.get("kind") or "") == "status" and action:
        return True
    return False


def _role_label(msg: Dict[str, Any]) -> str:
    raw = str(msg.get("role") or "")
    if raw == "user":
        return "用户"
    if raw == "assistant":
        return "助手"
    return ""


def visible_dialogue_messages(
    messages: Optional[List[Any]],
    *,
    exclude_user_text: str = "",
) -> Tuple[List[Dict[str, str]], bool]:
    """与聊天框可见集对齐后再去掉采集状态原文。返回 (可见对谈, 是否发生过采集)。"""
    skip = (exclude_user_text or "").strip()
    saw_crawl = False
    out: List[Dict[str, str]] = []
    for raw in messages or []:
        if not isinstance(raw, dict):
            continue
        action = str(raw.get("action") or "")
        if action in CRAWL_ACTIONS:
            saw_crawl = True
        if _is_hidden_stake(raw):
            continue
        role = _role_label(raw)
        if role not in ("用户", "助手"):
            continue
        content = str(raw.get("content") or "").strip()
        if not content:
            continue
        if skip and role == "用户" and content == skip:
            continue
        out.append({"role": role, "content": content})
    return out, saw_crawl


def _clip_line(text: str, n: int = 80) -> str:
    s = " ".join(str(text or "").split())
    if len(s) <= n:
        return s
    return s[: n - 1] + "…"


def build_tag_block(session: Optional[Dict[str, Any]]) -> str:
    """已确认业务状态（轻量决策摘要），不是阅读卡。"""
    rec = session or {}
    pack = rec.get("intent_pack") if isinstance(rec.get("intent_pack"), dict) else {}
    sel = rec.get("selected_opportunity") if isinstance(rec.get("selected_opportunity"), dict) else {}
    brief = rec.get("research_brief") if isinstance(rec.get("research_brief"), dict) else {}
    refs = rec.get("material_refs") if isinstance(rec.get("material_refs"), dict) else {}
    title = str(pack.get("confirmed_title") or sel.get("title") or "").strip()
    angle = str(pack.get("confirmed_angle") or "").strip()
    kws = [str(x).strip() for x in (pack.get("targeted_keywords") or []) if str(x).strip()]
    constraints = str(pack.get("writing_constraints") or "").strip()
    audience = str(brief.get("audience_hint") or "").strip()
    goal = str(brief.get("task_goal") or "").strip()
    note_ids = [str(x).strip() for x in (refs.get("note_ids") or []) if str(x).strip()]
    notes_meta = [n for n in (refs.get("notes") or []) if isinstance(n, dict)]
    kept = [
        n for n in notes_meta if n.get("selected_for_writing")
    ]
    lims = [str(x).strip() for x in (rec.get("limitations") or []) if str(x).strip()]
    lines = ["【当前已敲定方向/标签】"]
    if title or angle:
        if title:
            lines.append("题材：" + title)
        if angle:
            lines.append("角度：" + angle)
        if kws:
            lines.append("关键词：" + "、".join(kws[:4]))
    else:
        lines.append("尚未敲定具体题材。")
    if audience:
        lines.append("受众：" + _clip_line(audience, 60))
    if goal:
        lines.append("创作目标：" + _clip_line(goal, 80))
    if constraints:
        lines.append("约束/禁区：" + _clip_line(constraints, 100))
    cov = "证据：参考笔记约 %s 条" % (len(note_ids) or len(notes_meta))
    if kept:
        cov += "，点名保留 %s 条" % len(kept)
    if lims:
        cov += "；已记局限 %s 条" % len(lims)
    else:
        cov += "；局限未单列"
    lines.append(cov)

    # ── S8-B1：研究状态（**只加不改**既有块）────────────────────────
    # ⚠️ 只给**计数与基本情况**，不灌发现正文、不灌原始证据。
    # ⚠️ 无研究结果时**如实说没有** —— 防止 Agent 把普通采集材料
    #    误称为已形成的 Findings。
    research_summary = build_research_state_summary(rec)
    lines.append("研究状态：" + research_summary)
    gaps = research_gaps(rec)
    if gaps:
        lines.append("已知研究缺口：" + _clip_line(gaps[0], 90))

    for item in lims[:3]:
        lines.append("- 局限：" + _clip_line(item, 80))
    lines.append(
        "若用户原话前后矛盾，以时间更晚的用户原话为准；本轮点名的题材应覆盖标签。"
    )
    return "\n".join(lines)


def build_user_utterance_block(dialogue: List[Dict[str, str]]) -> str:
    lines = ["【用户历次原话全集（防遗忘）】"]
    n = 0
    for item in dialogue:
        if item.get("role") != "用户":
            continue
        n += 1
        lines.append(f"{n}. {item.get('content') or ''}")
    if n == 0:
        lines.append("（尚无已落盘的用户原话）")
    return "\n".join(lines)


def assemble_conversation_context(
    session: Optional[Dict[str, Any]],
    *,
    exclude_user_text: str = "",
    max_chars: int = CONTEXT_CHAR_LIMIT,
    assistant_policy: str = "recent_full",
) -> str:
    rec = session or {}
    dialogue, saw_crawl = visible_dialogue_messages(
        rec.get("messages") or [],
        exclude_user_text=exclude_user_text,
    )
    tag = build_tag_block(rec)
    users = build_user_utterance_block(dialogue)

    asst_indices = [i for i, it in enumerate(dialogue) if it.get("role") == "助手"]
    full_asst = set(asst_indices[-RECENT_FULL_ASSISTANTS:])
    # mode: full | clip | drop
    asst_mode: Dict[int, str] = {}
    tight = assistant_policy == "all_clip"
    clip_h, clip_t = (80, 40) if tight else (ASSISTANT_HEAD, ASSISTANT_TAIL)
    for i in asst_indices:
        if tight:
            asst_mode[i] = "clip"
        else:
            asst_mode[i] = "full" if i in full_asst else "clip"

    def render_dialogue() -> str:
        lines = ["【近期聊天框可见问答流】"]
        if not dialogue:
            lines.append("（无）")
        else:
            for i, it in enumerate(dialogue):
                role = it["role"]
                text = it["content"]
                if role == "助手":
                    mode = asst_mode.get(i) or "clip"
                    if mode == "drop":
                        continue
                    if mode == "clip":
                        text = clip_assistant(text, head=clip_h, tail=clip_t)
                lines.append(f"{role}：{text}")
        if saw_crawl:
            lines.append("[已采集参考笔记]")
        return "\n".join(lines)

    def total() -> str:
        return "\n\n".join([tag, users, render_dialogue()])

    def over() -> bool:
        return len(total()) > max_chars

    if over():
        clip_order = [i for i in asst_indices if asst_mode.get(i) == "clip"]
        for i in clip_order:
            asst_mode[i] = "drop"
            if not over():
                break
    if over():
        full_order = [i for i in asst_indices if asst_mode.get(i) == "full"]
        for i in full_order:
            asst_mode[i] = "clip"
            if not over():
                break
    if over():
        remain = [i for i in asst_indices if asst_mode.get(i) in ("clip", "full")]
        for i in remain:
            asst_mode[i] = "drop"
            if not over():
                break

    text = total()
    if not dialogue and "尚未敲定" in tag:
        return text
    return text


def dump_last_conversation_context(text: str) -> None:
    try:
        DEBUG_CONTEXT_PATH.parent.mkdir(parents=True, exist_ok=True)
        DEBUG_CONTEXT_PATH.write_text(text or "", encoding="utf-8")
    except OSError:
        pass


def dump_last_material_turn(diag: Dict[str, Any]) -> None:
    try:
        DEBUG_TURN_PATH.parent.mkdir(parents=True, exist_ok=True)
        DEBUG_TURN_PATH.write_text(
            json.dumps(diag, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    except OSError:
        pass
