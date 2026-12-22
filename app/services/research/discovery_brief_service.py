"""
摸底采后「本轮内容发现」：按 run_id 全量阅读卡，单次 LLM。
不经 build_materials_block / thought_digest；不写 intent_pack。

⚠️ **S8 批次 4.5 · M2-e 结构化方向卡**（2026-12-01）：
    LLM 输出改为「**正文 + 结构化候选**」双段（**不新增 LLM 调用**）——
    正文照旧（前端展示不变），末尾附一段 JSON 围栏 ⇒ 解析成 `direction_candidates`
    ⇒ 前端渲染**可点方向卡**。
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from app.services.note_bundle_store import load_bundle
from app.services.research.handoff_store import _load_run_items_indexed
from app.services.research.sample_cards import (
    format_sample_card,
    resolve_bundle_id,
)


def _load_prompt() -> str:
    return Path("app/prompts/discovery_brief_prompt.txt").read_text(encoding="utf-8")


def _build_llm():
    from langchain_openai import ChatOpenAI

    from app.core.config import settings

    kwargs: Dict[str, Any] = {
        "model": settings.openai_model,
        "temperature": 0.45,
        "api_key": settings.openai_api_key or "empty",
    }
    if settings.openai_base_url:
        kwargs["base_url"] = settings.openai_base_url
    return ChatOpenAI(**kwargs)


def session_owns_run(session: Optional[Dict[str, Any]], run_id: str) -> bool:
    """run_id 是否属于当前研究会话。"""
    rid = str(run_id or "").strip()
    if not rid or not isinstance(session, dict):
        return False
    owned: List[str] = []
    for x in list(session.get("run_ids") or []):
        s = str(x or "").strip()
        if s:
            owned.append(s)
    active = str(session.get("active_run_id") or "").strip()
    if active:
        owned.append(active)
    refs = session.get("material_refs") or {}
    if isinstance(refs, dict):
        for x in list(refs.get("run_ids") or []):
            s = str(x or "").strip()
            if s:
                owned.append(s)
        r0 = str(refs.get("run_id") or "").strip()
        if r0:
            owned.append(r0)
    return rid in set(owned)


def build_run_materials_block(run_id: str) -> Tuple[str, List[str], Optional[str]]:
    """
    按 run 完整 items 组阅读卡文本。
    不使用 session.material_refs.note_ids（避免 retained 收缩）。
    """
    rid = str(run_id or "").strip()
    rows, err = _load_run_items_indexed(rid)
    if err:
        return "", [], err
    lines: List[str] = []
    used: List[str] = []
    for i, row in enumerate(rows, start=1):
        fallback = str(row.get("_note_id") or "").strip()
        nid = resolve_bundle_id(row, fallback)
        bundle = load_bundle(nid) if nid else None
        display = (bundle.note_id if bundle else "") or nid or fallback
        used.append(display)
        lines.append(
            format_sample_card(
                index=i,
                note_id=display,
                item=row,
                bundle=bundle,
            )
        )
    if not lines:
        return "（本轮 run 尚无可解析的笔记正文）", [], None
    return "\n".join(lines), used, None


def build_creator_intent_block(session: Optional[Dict[str, Any]]) -> str:
    """从会话拼出创作者意图；供 Discovery Brief 做选题主依据。"""
    sess = session if isinstance(session, dict) else {}
    bits: List[str] = []

    goal = str(sess.get("user_goal_raw") or "").strip()
    if goal:
        bits.append("原始目标：" + goal)

    brief = sess.get("research_brief") if isinstance(sess.get("research_brief"), dict) else {}
    for key, label in (
        ("subject", "主题"),
        ("creation_goal", "创作目标"),
        ("research_request", "研究请求"),
        ("task_goal", "兼容任务说明"),
        ("content_angle", "素材角度"),
        ("audience", "受众"),
    ):
        val = str(brief.get(key) or "").strip()
        if val:
            bits.append(f"{label}：{val}")
    if str(brief.get("creation_goal") or "").strip():
        bits.append(
            "说明：创作目标决定读者交付；研究请求只指导查证；"
            "素材角度服务于创作目标，不得单独把核验/官方边界升级为文章主卖点。"
        )
    elif str(brief.get("research_request") or "").strip():
        bits.append(
            "说明：**当前是研究任务，不是写稿准备**。用户要的是把这个题目研究清楚，"
            "不是先攒写作素材；不得把研究缺口表达成「素材不足」，"
            "也不得把研究结论提前升级成文章方向。"
        )
    elif str(brief.get("task_goal") or "").strip():
        bits.append(
            "说明：当前无明确创作交付目标；兼容任务说明仅供研究理解，"
            "可给出候选选题建议，但不得标记为用户已确认的创作承诺，"
            "也不得把任务说明自动升级为写稿主轴。"
        )

    pack = sess.get("intent_pack") if isinstance(sess.get("intent_pack"), dict) else {}
    for key, label in (
        ("confirmed_title", "已确认标题方向"),
        ("confirmed_angle", "已确认角度"),
        ("working_title", "工作标题"),
    ):
        val = str(pack.get(key) or "").strip()
        if val:
            bits.append(f"{label}：{val}")

    # 最近几条用户原话（意图常在对话里收窄）
    recent_user: List[str] = []
    for m in list(sess.get("messages") or []):
        if not isinstance(m, dict):
            continue
        if str(m.get("role") or "") != "user":
            continue
        text = str(m.get("content") or "").strip()
        if not text:
            continue
        recent_user.append(text)
    for text in recent_user[-4:]:
        clipped = text if len(text) <= 80 else text[:79] + "…"
        bits.append("用户原话：" + clipped)

    if not bits:
        return "（会话里尚未写清创作意图；请只基于样本做克制发现，不要硬推单一选题。）"
    return "\n".join(bits)


# ── 结构化方向候选解析（M2-e）───────────────────────────────────────────

# ⚠️ 只认「正文之后」的最后一个 JSON 围栏 —— 正文里若出现 ``` 也只取最后一个。
_JSON_FENCE_RE = re.compile(r"```json\s*(\{.*?\})\s*```", re.DOTALL)
_BARE_JSON_RE = re.compile(r"(\{[\s\S]*\"candidates\"[\s\S]*\})")

# 候选条数上限（防止模型乱给十几个）
MAX_CANDIDATES = 4
# 单字段长度上限（防止正文被整段塞进来）
_MAX_FIELD_CHARS = 200


def _clip_field(v: Any, limit: int = _MAX_FIELD_CHARS) -> str:
    """裁剪字段并压空白。"""
    s = str(v or "").strip()
    if len(s) > limit:
        s = s[:limit].rstrip()
    return s


def extract_candidates_json(text: str) -> Optional[Dict[str, Any]]:
    """从模型输出里抽出候选 JSON。

    ⚠️ **解析失败必须返回 None（降级）** —— 宁可没有卡片，
    也不能因为 JSON 解析失败而丢掉**已经生成的正文**。
    """
    raw = str(text or "")
    if not raw.strip():
        return None
    # ① 优先取最后一个 ```json 围栏
    blocks = _JSON_FENCE_RE.findall(raw)
    candidates_raw = blocks[-1] if blocks else None
    if candidates_raw is None:
        # ② 退化：裸 JSON（模型可能忘了围栏）
        m = _BARE_JSON_RE.search(raw)
        candidates_raw = m.group(1) if m else None
    if not candidates_raw:
        return None
    try:
        obj = json.loads(candidates_raw)
    except Exception:  # noqa: BLE001 —— JSON 坏了 ⇒ 降级，不影响正文
        return None
    if not isinstance(obj, dict):
        return None
    if not isinstance(obj.get("candidates"), list):
        return None
    return obj


def strip_candidates_block(text: str) -> str:
    """把结构化 JSON 段从正文里剥掉 ⇒ 前端展示的仍是纯正文。

    ⚠️ 剥不干净也没关系（前端只当普通文字显示），
    但尽量剥干净以免正文末尾出现裸 JSON。
    """
    raw = str(text or "")
    if not raw.strip():
        return raw
    out = _JSON_FENCE_RE.sub("", raw)
    # 若剥围栏后还剩裸 JSON 尾巴 ⇒ 一并去掉
    m = _BARE_JSON_RE.search(out)
    if m:
        # ⚠️ 只在**尾部**才裁（避免误伤正文中间的合法 JSON 片段）
        start = m.start()
        if out[start:].strip().endswith("}"):
            out = out[:start]
    return out.strip()


def parse_direction_candidates(text: str) -> List[Dict[str, str]]:
    """解析出结构化方向候选（失败 ⇒ 空列表，**不影响正文**）。

    ## 返回结构

    每项：`{title, angle, why, evidence, limitation}`，全部是**裁剪后的字符串**。

    ⚠️ **只保留 `title` 非空的候选** —— 没有标题的卡片用户无法点选。
    ⚠️ **去重**：标题相同的只保留第一个。
    """
    obj = extract_candidates_json(text)
    if obj is None:
        return []
    out: List[Dict[str, str]] = []
    seen: set = set()
    for item in (obj.get("candidates") or [])[:MAX_CANDIDATES]:
        if not isinstance(item, dict):
            continue
        title = _clip_field(item.get("title"), 60)
        if not title:
            continue
        if title in seen:
            continue
        seen.add(title)
        out.append(
            {
                "title": title,
                "angle": _clip_field(item.get("angle"), 120),
                "why": _clip_field(item.get("why")),
                "evidence": _clip_field(item.get("evidence")),
                "limitation": _clip_field(item.get("limitation")),
            }
        )
    return out


def run_discovery_brief(
    *, session: Dict[str, Any], run_id: str
) -> Tuple[str, Optional[str], List[Dict[str, str]]]:
    """
    返回 (assistant_text, error, direction_candidates)。

    ⚠️ **S8 批次 4.5 · M2-e**：第三项 = 结构化方向候选（M2-e 可点卡片的数据源）。
    ⚠️ **解析失败 ⇒ 空列表** —— 正文照旧返回，**绝不因卡片解析失败而丢正文**。
    ⚠️ error 非空时 assistant_text 可为降级文案，候选为空列表。
    """
    rid = str(run_id or "").strip()
    if not rid:
        return "", "run_id required", []
    if not session_owns_run(session, rid):
        return "", "run_id 不属于当前研究会话", []

    materials_block, note_ids, err = build_run_materials_block(rid)
    if err:
        return "", err, []
    if not note_ids:
        return (
            "这轮还没整理出可读样本。你可以换个说法再摸底，或直接告诉我你想写的方向。",
            None,
            [],
        )

    creator_intent = build_creator_intent_block(session)
    try:
        from langchain_core.prompts import ChatPromptTemplate

        prompt = ChatPromptTemplate.from_template(_load_prompt())
        chain = prompt | _build_llm()
        msg = chain.invoke(
            {
                "creator_intent": creator_intent,
                "materials_block": materials_block,
            }
        )
        text = getattr(msg, "content", None)
        if isinstance(text, list):
            # 部分模型返回 content blocks
            parts = []
            for block in text:
                if isinstance(block, dict) and block.get("type") == "text":
                    parts.append(str(block.get("text") or ""))
                else:
                    parts.append(str(block))
            text = "".join(parts)
        out = str(text or "").strip()
        if not out:
            return "", "discovery brief 返回为空", []
        # ⚠️ **M2-e**：从**原文**解析候选（剥 JSON 段得正文）
        candidates = parse_direction_candidates(out)
        body = strip_candidates_block(out)
        return body, None, candidates
    except Exception as e:
        n = len(note_ids)
        fallback = (
            f"这轮找到了 {n} 条相关内容，内容发现整理暂时失败（{e}）。"
            "你可以先翻右侧素材，或直接问我哪几条值得写、有什么切入角度。"
            "\n\n仅基于本轮采集样本，不代表全网情况。"
        )
        return fallback, None, []
