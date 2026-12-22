"""
材料研讨：对着已同步的参考笔记做开放讨论，收敛 Intent Pack。
笔记正文仅动态注入 Prompt，不写入 session.messages。
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from langchain_core.output_parsers import PydanticOutputParser
from langchain_core.prompts import ChatPromptTemplate
from langchain_openai import ChatOpenAI
from pydantic import BaseModel, Field, ValidationError

from app.core.config import settings
from app.models.schemas import IntentPack
from app.services.note_bundle_store import load_bundle
from app.services.research import handoff_store
from app.services.research.conversation_memory import (
    assemble_conversation_context,
    dump_last_conversation_context,
    dump_last_material_turn,
)
from app.services.research.research_state_block import (
    build_research_state_block,
    research_state_snapshot,
)
from app.services.research.material_turn import (
    explicit_evidence_request,
    infer_material_turn_kind,
    pack_is_locked,
)
from app.services.research.material_turn import infer_material_turn_kind
from app.services.research.sample_cards import (
    enrich_comment_snapshots_for_items,
    format_sample_card,
    mentioned_sample_indices,
    normalize_kept_sample_note_ids,
    resolve_bundle_id,
)


class MaterialChatLLMResult(BaseModel):
    assistant_reply: str = Field(..., min_length=1)
    intent_pack_patch: Optional[IntentPack] = None
    need_supplement_crawl: bool = False
    suggested_supplement_query: Optional[str] = None


class ThoughtDigest(BaseModel):
    """开口前整理：不展示给用户。"""

    user_point: str = Field(..., min_length=1)
    holds: List[str] = Field(default_factory=list)
    thin: str = ""
    say_one_thing: str = ""
    do_not_say: List[str] = Field(default_factory=list)


def _load_prompt(kind: str = "discuss") -> str:
    name = (
        "material_chat_commit_prompt.txt"
        if kind == "commit"
        else "material_chat_prompt.txt"
    )
    return Path("app/prompts").joinpath(name).read_text(encoding="utf-8")


def _load_digest_prompt() -> str:
    return Path("app/prompts/material_chat_digest_prompt.txt").read_text(encoding="utf-8")


def _clip_block(text: str, n: int) -> str:
    """把多行上下文块压成单行并截断（给 Prompt 用，不改写原意）。"""
    s = " ".join(str(text or "").split())
    if len(s) <= n:
        return s
    return s[: n - 1] + "…"


def format_thought_digest(digest: Optional[ThoughtDigest]) -> str:
    if digest is None:
        return "（本轮整理失败，仍只答用户这一句；没有的不要编。）"
    holds = [str(x).strip() for x in (digest.holds or []) if str(x).strip()]
    # ⚠️ `holds` 的上游**有**可靠约束：digest Prompt 明确写「1～2 点」⇒ `[:2]` 有据。
    hold_line = "；".join(holds[:2]) if holds else "（没有站得住的新结论）"
    skip = [str(x).strip() for x in (digest.do_not_say or []) if str(x).strip()]
    # ⚠️ S8-B1：原 `skip[:6]` 会**静默截断**禁用项 —— 后面的条目根本没进 Prompt，
    #    等于「整理层要求别说的，模型仍可能被要求说」。
    # ⚠️ S8-B1 复核（批次 1 收尾）：`do_not_say` 的上游**没有**任何数量约束 ——
    #    Pydantic 字段是无 `max_length` 的 `List[str]`，digest Prompt 也未规定条数。
    #    ⇒ `[:12]` 同样只是**擅自设限**，仍会让第 13 项之后被静默丢弃。
    #    按「无可靠上游约束就不截断」处理：**完整传递**该列表。
    skip_line = "、".join(skip) if skip else "Brief 分类名、表格目录、采集推销"
    return (
        "这轮要答：" + str(digest.user_point or "").strip() + "\n"
        "站得住：" + hold_line + "\n"
        "还薄：" + (str(digest.thin or "").strip() or "（无）") + "\n"
        "先说这句：" + (str(digest.say_one_thing or "").strip() or "（按用户这轮那一件事说）") + "\n"
        "别念：" + skip_line
    )


def _fallback_digest(user_message: str) -> ThoughtDigest:
    msg = (user_message or "").strip() or "用户本轮没说清要什么"
    return ThoughtDigest(
        user_point=msg[:80],
        holds=[],
        thin="",
        say_one_thing="",
        do_not_say=["Brief 分类名", "点下方按钮"],
    )


def run_thought_digest(
    *,
    kind: str,
    user_message: str,
    brief_summary: str,
    conversation_context: str,
    materials_block: str,
    research_state: str = "",
) -> ThoughtDigest:
    """同一轮、同一个模型：先整理，结果不进聊天。失败则退回仅抓住用户这一句。"""
    try:
        parser = PydanticOutputParser(pydantic_object=ThoughtDigest)
        prompt = ChatPromptTemplate.from_template(_load_digest_prompt())
        chain = prompt | _build_llm() | parser
        return chain.invoke(
            {
                "turn_kind": kind,
                "brief_summary": brief_summary or "（无）",
                "conversation_context": conversation_context or "（无）",
                "materials_block": materials_block or "（无）",
                "research_state": research_state or "（无）",
                "user_message": (user_message or "").strip() or "（空）",
                "format_instructions": parser.get_format_instructions(),
            }
        )
    except (ValidationError, Exception):
        return _fallback_digest(user_message)


def _build_llm() -> ChatOpenAI:
    kwargs: Dict[str, Any] = {
        "model": settings.openai_model,
        "temperature": 0.55,
        "api_key": settings.openai_api_key or "empty",
    }
    if settings.openai_base_url:
        kwargs["base_url"] = settings.openai_base_url
    return ChatOpenAI(**kwargs)


def _brief_summary(brief: Optional[Dict[str, Any]]) -> str:
    if not brief or not isinstance(brief, dict):
        return "（尚无 Brief）"
    bits = []
    for k, label in (
        ("subject", "主题"),
        ("creation_goal", "创作目标"),
        ("research_request", "研究请求"),
        ("task_goal", "兼容任务"),
        ("content_angle", "素材角度"),
    ):
        v = str(brief.get(k) or "").strip()
        if v:
            bits.append(f"{label}={v}")
    # CreatorMemory（Stage 4）：用户主动开启且账号已绑定时，brief 里带账号既往经验。
    # 这里必须把它交给 LLM —— 否则「注入」只是字段搬运，对选题判断不起作用。
    mem_ctx = str(brief.get("creator_memory_context") or "").strip()
    if mem_ctx:
        bits.append("账号既往经验=" + _clip_block(mem_ctx, 400))
    return "；".join(bits) if bits else "（Brief 字段为空）"


def _next_move_hint(session: Dict[str, Any], kind: str = "discuss") -> str:
    """可顺口带出的下一步。方向已定时不给可被原文粘贴的推销句（按钮在界面上）。"""
    if kind == "commit":
        return "（无）"
    pack = (session or {}).get("intent_pack") if isinstance((session or {}).get("intent_pack"), dict) else {}
    if (
        pack.get("confirmed_title")
        or pack.get("confirmed_angle")
        or pack.get("ready_for_targeted_crawl")
        or pack.get("allow_write_with_samples")
    ):
        return "（无）"
    if kind == "evidence":
        return "（无）"
    return "想看某几条的评论，或要按风格摊开，直接说就行。不要写成菜单。"


def build_materials_block(
    session: Dict[str, Any],
    *,
    max_notes: int = 12,
) -> Tuple[str, List[str]]:
    """从 session.material_refs 解析笔记摘要。返回 (block, note_ids)。"""
    refs = session.get("material_refs") or {}
    note_ids = [str(x).strip() for x in (refs.get("note_ids") or []) if str(x).strip()]
    run_ids = [str(x).strip() for x in (refs.get("run_ids") or []) if str(x).strip()]
    rid = str(refs.get("run_id") or "").strip()
    if rid and rid not in run_ids:
        run_ids.append(rid)

    # note_id -> row
    by_id: Dict[str, Dict[str, Any]] = {}
    for run_id in run_ids:
        items, err = handoff_store._load_run_items_indexed(run_id)
        if err:
            continue
        for row in items:
            nid = str(row.get("_note_id") or "").strip()
            if nid:
                by_id[nid] = row

    # 若只有 note_ids 顺序，按该序；否则按 run 出现序
    ordered_ids = note_ids[:] if note_ids else list(by_id.keys())
    lines: List[str] = []
    used: List[str] = []
    for i, nid in enumerate(ordered_ids[:max_notes], start=1):
        row = by_id.get(nid) or {}
        bundle_id = resolve_bundle_id(row, nid)
        bundle = load_bundle(bundle_id) if bundle_id else None
        used.append(bundle.note_id if bundle else nid)
        lines.append(
            format_sample_card(index=i, note_id=nid, item=row, bundle=bundle)
        )
    if not lines:
        return "（当前会话尚无可解析的笔记正文）", []
    return "\n".join(lines), used


def merge_intent_pack(
    existing: Optional[Dict[str, Any]],
    patch: Optional[IntentPack],
    *,
    defer_targeted_keywords: bool = False,
) -> Optional[Dict[str, Any]]:
    """合并 Agent 本轮的 `intent_pack_patch`。

    ## ⚠️ `defer_targeted_keywords`（S8 批次 3 补充）

    `True` 时**本轮不把 `targeted_keywords` 写进合并结果** ——
    用于「Agent 只是**提议**补采」的场景。

    ### 为什么

    `intent_pack.targeted_keywords` **参与研究输入指纹**
    （`research_topics_service._input_fingerprint()`）⇒
    Agent 一出词 ⇒ 指纹变 ⇒ 当前研究结果立刻 `stale` ⇒
    **用户已确认的 Findings 选择被清空**（`session_store` 指纹变化规则）。

    ⇒ 阶段 A（提议）必须**不动** `intent_pack.targeted_keywords`。
    关键词改由**建议自身**承载（`research_supplement.keywords`），
    用户确认后（阶段 B）由后端写回 `intent_pack.targeted_keywords`。

    ⚠️ 该标志**只影响本轮新增的词** —— `existing` 里**已有的**词保留不动
    （既有词本就已计入指纹，不构成新的失效）。
    """
    if patch is None:
        return existing
    base = dict(existing or {})
    data = patch.model_dump(mode="json")
    for k, v in data.items():
        if k == "targeted_keywords" and defer_targeted_keywords:
            # ⚠️ 本轮**新增**的补采关键词延后写入（见上方说明）
            continue
        if k in ("kept_sample_note_ids", "targeted_keywords"):
            if v:
                base[k] = list(v)
            elif k not in base:
                base[k] = []
        elif k in ("ready_for_targeted_crawl", "allow_write_with_samples"):
            base[k] = bool(v) or bool(base.get(k))
        elif v is not None and v != "":
            base[k] = v
    # 关键词长度与条数约束
    kws = [str(x).strip() for x in (base.get("targeted_keywords") or []) if str(x).strip()]
    cleaned: List[str] = []
    for kw in kws[:4]:
        # 过长则截断到约 24 字，避免碎检索
        cleaned.append(kw if len(kw) <= 24 else kw[:24])
    base["targeted_keywords"] = cleaned
    base["source"] = base.get("source") or "chat_consensus"
    return base


def proposed_supplement_keywords(
    result: "MaterialChatLLMResult",
) -> List[str]:
    """取 Agent 本轮**提议**的补采关键词（阶段 A 用）。

    ⚠️ **这是「建议词」，不是「执行词」** ——
    执行词仍只在用户确认后由后端写入 `intent_pack.targeted_keywords`，
    再由 `resolve_supplement_keywords()` 读取（P2 / P4）。

    ⚠️ **只取模型本轮给出的词** —— 不与 session 已有的词合并
    （已有词属于既有研究方向，不应被当作「这次要补什么」）。
    """
    if result is None or not result.need_supplement_crawl:
        return []
    patch = getattr(result, "intent_pack_patch", None)
    if patch is None:
        return []
    out: List[str] = []
    seen = set()
    for kw in patch.targeted_keywords or []:
        s = str(kw or "").strip()
        if not s or s in seen:
            continue
        seen.add(s)
        out.append(s)
    return out


def _titles_by_note_id(session: Dict[str, Any]) -> Dict[str, str]:
    refs = session.get("material_refs") or {}
    note_ids = [str(x).strip() for x in (refs.get("note_ids") or []) if str(x).strip()]
    run_ids = [str(x).strip() for x in (refs.get("run_ids") or []) if str(x).strip()]
    rid = str(refs.get("run_id") or "").strip()
    if rid and rid not in run_ids:
        run_ids.append(rid)
    by_id: Dict[str, Dict[str, Any]] = {}
    for run_id in run_ids:
        items, err = handoff_store._load_run_items_indexed(run_id)
        if err:
            continue
        for row in items:
            nid = str(row.get("_note_id") or "").strip()
            if nid:
                by_id[nid] = row
    titles: Dict[str, str] = {}
    for nid in note_ids or list(by_id.keys()):
        row = by_id.get(nid) or {}
        bundle = load_bundle(resolve_bundle_id(row, nid))
        title = str((bundle.title if bundle else "") or row.get("title") or "")
        real = (bundle.note_id if bundle else nid)
        titles[real] = title
        if nid != real:
            titles[nid] = title
    return titles


def normalize_pack_kept_ids(pack: Optional[Dict[str, Any]], session: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    if not pack:
        return pack
    refs = session.get("material_refs") or {}
    ordered = [str(x).strip() for x in (refs.get("note_ids") or []) if str(x).strip()]
    kept = normalize_kept_sample_note_ids(
        pack.get("kept_sample_note_ids") or [],
        ordered_note_ids=ordered,
        titles_by_id=_titles_by_note_id(session),
    )
    pack = dict(pack)
    pack["kept_sample_note_ids"] = kept
    return pack


def intent_pack_to_selected_opportunity(pack: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    title = str(pack.get("confirmed_title") or "").strip()
    angle = str(pack.get("confirmed_angle") or "").strip()
    if not title and not angle:
        return None
    snap = {
        "index": 0,
        "title": title or angle,
        "audience_need": angle or title,
        "novelty": "",
        "limitations": "来自样本研讨共识（chat_consensus）",
        "claim_type": "interpretation",
        "evidence_strength": "medium",
        "evidence": [],
    }
    return {
        "preview_id": None,
        "index": 0,
        "title": snap["title"],
        "snapshot": snap,
    }


def apply_kept_notes_to_refs(
    material_refs: Optional[Dict[str, Any]],
    kept_ids: List[str],
) -> Dict[str, Any]:
    """将点名保留的摸底样本标为 selected_for_writing=True。

    ## 职责边界（方案 C · S8_DEFECT_001）

    本函数**只**负责更新「写稿选材状态」（`notes[].selected_for_writing`）。
    它**不得**创建、覆盖或缩减研究侧的 `refs["note_ids"]`。

    | 字段 | 语义 | 本函数可否改动 |
    |---|---|---|
    | `refs["note_ids"]` | **当前研究材料集合**（研究身份的组成部分） | ❌ **不可** |
    | `refs["run_id"]` / `refs["run_ids"]` | 采集轮次引用 | ❌ 不可 |
    | `refs["notes"][]` | 材料元信息 + `selected_for_writing` 标记 | ✅ 仅改此标记 |

    ## 历史缺陷

    旧实现末尾有 `if "note_ids" not in refs: refs["note_ids"] = list(by_id.keys())`。
    `by_id` **只含 kept 的那几条**，一旦 refs 缺少 `note_ids` 键，
    研究材料集合就会被悄悄替换成「写稿选材集合」——
    直接导致研究输入指纹变化、研究结果变 `stale`、后续 Handoff 报 409。

    现实现：**永不触碰 `refs["note_ids"]`**。
    refs 缺 `note_ids` 时**不补**（保持缺失，由调用方按语义决定）；
    kept 中存在但 notes 里没有的条目，仍会补进 `notes`（元信息齐全），
    但**不会**因此改变研究集合。
    """
    refs = dict(material_refs or {})
    notes = list(refs.get("notes") or [])
    by_id = {
        str(n.get("note_id") or "").strip(): dict(n)
        for n in notes
        if isinstance(n, dict) and str(n.get("note_id") or "").strip()
    }
    kept = {str(x).strip() for x in kept_ids if str(x).strip()}
    for nid in kept:
        meta = by_id.get(nid) or {
            "note_id": nid,
            "crawl_phase": "exploratory",
            "selected_for_writing": False,
            "run_id": None,
        }
        meta["selected_for_writing"] = True
        by_id[nid] = meta
    # ⚠️ 只写回 notes；`note_ids` / `run_id` / `run_ids` **原样保留**。
    refs["notes"] = list(by_id.values())
    return refs


def _strip_markdown_tables(text: str) -> str:
    lines = []
    skipped = False
    for line in (text or "").splitlines():
        if line.strip().startswith("|"):
            skipped = True
            continue
        lines.append(line)
    out = "\n".join(lines).strip()
    if skipped:
        out = re.sub(r"\n{3,}", "\n\n", out).strip()
    return out or (text or "").strip()


def tighten_spoken_reply(text: str, kind: str) -> str:
    raw = (text or "").strip()
    if kind != "commit":
        return raw
    return _strip_markdown_tables(raw)


def run_material_chat(
    *,
    session: Dict[str, Any],
    user_message: str,
    conversation_context: Optional[str] = None,
) -> MaterialChatLLMResult:
    kind = infer_material_turn_kind(session, user_message or "")
    refs = session.get("material_refs") or {}
    run_ids = [str(x).strip() for x in (refs.get("run_ids") or []) if str(x).strip()]
    rid = str(refs.get("run_id") or "").strip()
    if rid and rid not in run_ids:
        run_ids.append(rid)
    crawl_items: List[Dict[str, Any]] = []
    for run_id in run_ids:
        rows, err = handoff_store._load_run_items_indexed(run_id)
        if err:
            continue
        crawl_items.extend(rows)
    note_ids = [str(x).strip() for x in (refs.get("note_ids") or []) if str(x).strip()]
    prioritize: List[str] = []
    for idx in mentioned_sample_indices(user_message):
        if 1 <= idx <= len(note_ids):
            prioritize.append(note_ids[idx - 1])
    if kind != "commit":
        try:
            enrich_comment_snapshots_for_items(
                crawl_items,
                prioritize_ids=prioritize,
            )
        except Exception:
            pass
        materials_block, _ids = build_materials_block(session)
        # 阶段 2：只读 session 已存外部事实；普通轮次不隐式联网
        try:
            from app.models.external_facts import ExternalFactBlock
            from app.services.research.external_research_session import (
                build_discussion_external_facts_block,
            )

            raw_block = session.get("external_fact_block")
            if isinstance(raw_block, dict) and (
                raw_block.get("items") or raw_block.get("content_findings")
            ):
                fact = ExternalFactBlock.model_validate(raw_block)
                ext_text = build_discussion_external_facts_block(fact)
                if ext_text:
                    materials_block = (
                        (materials_block or "").rstrip() + "\n\n" + ext_text
                    ).strip()
        except Exception:
            pass
    else:
        materials_block = "（本轮不注入阅读卡；已敲定方向见 conversation_context 标签块。）"
    policy = "all_clip" if kind == "commit" else "recent_full"
    assembled = assemble_conversation_context(
        session,
        exclude_user_text=user_message or "",
        assistant_policy=policy,
    )
    ctx = (assembled or "").strip() or (conversation_context or "").strip() or "（无）"
    dump_last_conversation_context(ctx)
    hint = _next_move_hint(session, kind)
    brief_for_prompt = (
        "（本轮不要把 Brief/三类分类名写进回复）"
        if kind == "commit"
        else _brief_summary(session.get("research_brief"))
    )
    # ── S8-B1：让 Agent 看得见**真实**研究结果 ──────────────────────
    # ⚠️ 只读 `session.research_topics` —— 唯一权威来源。
    # ⚠️ 没有研究结果时，状态块会**显式声明"没有"**，
    #    防止 Agent 把普通采集材料误称为已形成的 Findings。
    research_snapshot = research_state_snapshot(session)
    research_state = build_research_state_block(session)
    digest = run_thought_digest(
        kind=kind,
        user_message=user_message or "",
        brief_summary=brief_for_prompt,
        conversation_context=ctx,
        materials_block=materials_block,
        research_state=research_state,
    )
    digest_text = format_thought_digest(digest)
    dump_last_material_turn(
        {
            "turn_kind": kind,
            "direction_locked": pack_is_locked(session),
            "explicit_evidence_request": explicit_evidence_request(user_message or ""),
            "materials_block_injected": kind != "commit",
            "comment_enrichment_called": kind != "commit",
            "assistant_history_policy": policy,
            "next_move_hint_enabled": bool(hint) and hint != "（无）",
            "research_state_injected": True,
            "research_has_result": research_snapshot.get("has_result", False),
            "research_findings_count": research_snapshot.get("findings_total", 0),
            "thought_digest_used": True,
            "thought_digest": digest.model_dump(mode="json"),
            "user_message_preview": (user_message or "")[:80],
        }
    )
    try:
        parser = PydanticOutputParser(pydantic_object=MaterialChatLLMResult)
        prompt = ChatPromptTemplate.from_template(_load_prompt(kind))
        chain = prompt | _build_llm() | parser
        result: MaterialChatLLMResult = chain.invoke(
            {
                "brief_summary": brief_for_prompt,
                "thought_digest": digest_text,
                "materials_block": materials_block,
                "conversation_context": ctx,
                "research_state": research_state,
                "user_message": (user_message or "").strip(),
                "next_move_hint": hint,
                "format_instructions": parser.get_format_instructions(),
            }
        )
        result.assistant_reply = tighten_spoken_reply(result.assistant_reply, kind)
        # B2.3：确认语义硬闸——未确认不得落 confirmed_*；确认时不得偷换内容类型
        from app.services.research.material_chat_confirm_guard import (
            sanitize_intent_pack_patch,
        )

        sanitized, _reason = sanitize_intent_pack_patch(
            user_message or "",
            result.intent_pack_patch,
        )
        result.intent_pack_patch = sanitized
        # ⚠️ **S8 批次 3：代码级约束**（计划 §6.6 改动③）
        #
        # `need_supplement_crawl=true` ⇒ **必须**同时有可用的 `targeted_keywords`。
        # ⚠️ **不**只靠 Prompt 要求模型给词 —— Prompt 是建议，**代码才是约束**。
        # ⚠️ 缺词时**不得自行猜测** —— 直接把标志**降为 false**，
        #    并清掉展示文案（前端据此不展示补采入口）。
        #
        # ⚠️ 这里只判**模型本轮给出的**词；与 session 已有词合并后的最终判定
        #    在路由层做（那里才知道最终持久化的 `intent_pack`）。
        if result.need_supplement_crawl:
            kw_source = result.intent_pack_patch
            kws = (
                [str(k).strip() for k in (kw_source.targeted_keywords or []) if str(k).strip()]
                if kw_source is not None
                else []
            )
            if not kws:
                result.need_supplement_crawl = False
                result.suggested_supplement_query = None
        return result
    except (ValidationError, Exception) as e:
        # 兜底：至少给人可读回复
        return MaterialChatLLMResult(
            assistant_reply=(
                "我先根据当前样本说几句，不过这轮结构化解析不太稳："
                f"{e}\n\n你可以换种问法，例如「按风格把这几篇里的游戏归个类并列表」。"
            ),
            intent_pack_patch=None,
            need_supplement_crawl=False,
            suggested_supplement_query=None,
        )
