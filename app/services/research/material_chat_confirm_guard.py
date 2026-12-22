"""material-chat：防止把用户确认方向偷换成模型推荐方向。

纯规则，不调 LLM。在 IntentPack patch 合并前调用。
"""

from __future__ import annotations

import re
from typing import Any, Optional, Tuple

from app.models.schemas import IntentPack

# 局部暂缓/否定结构：确认类词落在否定窗口内时，不得授权保留 confirmed_*
# （结构约束，不是可扩张的否定短语黑名单；禁止开放的「确认.*写稿」跨词授权）
_DEFER_CONFIRM_STRUCT_RE = re.compile(
    r"(?:"
    r"(?:先?不要|先别|暂时不要|别|尚未|还没)"
    r".{0,16}"
    r"(?:确认|写稿|去写稿|锁定)"
    r"|"
    r"(?:确认|写稿|去写稿)"
    r".{0,12}"
    r"(?:还没决定|先不定|先不决定|先不确认)"
    r")",
    re.IGNORECASE,
)

# 明确指定/接受某个方向（肯定）
_POSITIVE_ACCEPT_RE = re.compile(
    r"(?:"
    r"就(?:改成|写成|写|按)|"
    r"就这个|"
    r"按这个(?:方向)?写|"
    r"选定(?:这个|该)?|"
    r"就按你建议"
    r")",
    re.IGNORECASE,
)

# 明确锁定该方向 / 进入写稿（肯定；不含裸「去写稿」「确认.*写稿」）
_POSITIVE_LOCK_RE = re.compile(
    r"(?:"
    r"请?确认(?:这个|该|此)?方向|"
    r"准备去写稿|"
    r"开始写稿|"
    r"锁定(?:这个)?方向"
    r")",
    re.IGNORECASE,
)

# 从用户话里抽出「写什么」片段（终止符不含引号，避免『主题』提前截断）
_DIRECTION_EXTRACT_RE = re.compile(
    r"(?:就改成(?:这个方向)?|就写成|就写|改成(?:这个方向)?|写成|写一篇(?:关于)?|分析一篇)"
    r"[：:\s「『]*"
    r"(.+?)"
    r"(?:[。！？\n]|请确认|准备去|去写稿|$)",
    re.DOTALL,
)
# 回退：写一篇…的文章 / 分析…争议
_DIRECTION_FALLBACK_RE = re.compile(
    r"(?:写一篇|写成一篇|分析)[：:\s「『]*(.+?(?:争议|争论|分析|对照|指南|介绍|吐槽|合集).{0,24})",
    re.DOTALL,
)

# 内容类型冲突：用户要 A 类，确认文本却变成 B 类且丢掉 A
_GENRE_PAIRS = (
    (
        ("争议", "争论", "分歧", "骂战", "两极"),
        ("怎么用", "如何使用", "使用说明", "用法", "怎么玩", "操作指南"),
    ),
    (
        ("争议", "争论", "分歧"),
        ("官方说法与玩家", "官方与玩家经验", "经验对照", "资料对照"),
    ),
    (
        ("辟谣", "辨析", "真假", "是否属实"),
        ("入门介绍", "玩法入门", "新手指南"),
    ),
    (
        ("人物分析", "人物弧光", "角色分析"),
        ("怎么用", "使用说明", "购买指南"),
    ),
)


def user_requests_direction_confirm(user_message: str) -> bool:
    """是否明确授权保留 LLM 已提交的 confirmed_*。

    仅当同时具备「指定/接受方向」与「锁定/去写稿」的肯定语义时为 True。
    局部否定/暂缓结构优先 → False。无法可靠判断 → False（假阴性可接受）。
    """
    msg = (user_message or "").strip()
    if not msg:
        return False
    if _DEFER_CONFIRM_STRUCT_RE.search(msg):
        return False
    has_accept = bool(_POSITIVE_ACCEPT_RE.search(msg))
    has_lock = bool(_POSITIVE_LOCK_RE.search(msg))
    return has_accept and has_lock


def extract_user_direction_phrase(user_message: str) -> str:
    """尽量抽出用户本轮指定的创作方向短语；失败返回空。"""
    msg = (user_message or "").strip()
    if not msg:
        return ""
    m = _DIRECTION_EXTRACT_RE.search(msg)
    if m:
        phrase = " ".join(m.group(1).split()).strip(" ，,。；;：:")
        # 去掉前缀赘语「这个方向：」
        phrase = re.sub(r"^这个方向[：:\s]*", "", phrase).strip()
        if 4 <= len(phrase) <= 80:
            return phrase
    m2 = _DIRECTION_FALLBACK_RE.search(msg)
    if m2:
        phrase = " ".join(m2.group(1).split()).strip(" ，,。；;：:「『」』")
        if 4 <= len(phrase) <= 80:
            return phrase
    # 回退：整句较短时直接用
    compact = " ".join(msg.split())
    if 8 <= len(compact) <= 60 and ("写" in compact or "分析" in compact):
        return compact
    return ""


def _norm(text: str) -> str:
    return re.sub(r"\s+", "", (text or "").strip().lower())


def genre_conflict(user_text: str, confirmed_text: str) -> bool:
    """用户方向与确认文本是否发生内容类型偷换。"""
    u = _norm(user_text)
    c = _norm(confirmed_text)
    if not u or not c:
        return False
    for keep_tokens, bad_tokens in _GENRE_PAIRS:
        user_has = any(t in u for t in keep_tokens)
        if not user_has:
            continue
        confirmed_keeps = any(t in c for t in keep_tokens)
        confirmed_swaps = any(t in c for t in bad_tokens)
        if confirmed_swaps and not confirmed_keeps:
            return True
    return False


def topic_anchor_lost(user_text: str, confirmed_text: str) -> bool:
    """用户点名的关键主题词是否从确认文本中消失（启发式）。"""
    u = (user_text or "").strip()
    c = _norm(confirmed_text)
    if not u or not c:
        return False
    # 书名号 / 引号内主题
    quoted = re.findall(r"[「『《]([^」』》]{2,24})[」』》]", u)
    for q in quoted:
        if _norm(q) not in c:
            return True
    return False


def patch_diverges_from_user_direction(
    user_message: str,
    title: str,
    angle: str,
) -> bool:
    confirmed = f"{title}\n{angle}"
    if genre_conflict(user_message, confirmed):
        return True
    if topic_anchor_lost(user_message, confirmed):
        return True
    return False


def build_user_anchored_pack(
    user_message: str,
    base: Optional[IntentPack],
) -> IntentPack:
    """用用户指定短语重建 confirmed_title/angle，保留其他字段。"""
    phrase = extract_user_direction_phrase(user_message) or "用户指定的创作方向"
    data: dict[str, Any] = {}
    if base is not None:
        data = base.model_dump(mode="json")
    data["confirmed_title"] = phrase[:80]
    # angle：保留用户句中的类型词，避免空 angle
    data["confirmed_angle"] = phrase[:120]
    # 证据不足时不要假装可直接写
    if "allow_write_with_samples" not in data:
        data["allow_write_with_samples"] = False
    data["source"] = data.get("source") or "chat_consensus"
    return IntentPack.model_validate(data)


def sanitize_intent_pack_patch(
    user_message: str,
    patch: Optional[IntentPack],
) -> Tuple[Optional[IntentPack], str]:
    """
    返回 (可能改写后的 patch, 原因码)。

    Guard 只校验/清洗/纠正**已有**确认，不从自由文本创造确认：
    - raw patch 为 null，或不含非空 confirmed_* → 一律不补写 confirmed。
    - 用户未确认：若 patch 带 confirmed_* → 清空（可保留 kept/keywords）。
    - patch 已有非空 confirmed_* 且类型/主题偷换 → rewrote_divergent_confirm。
    - `user_requests_direction_confirm` 仅判断能否保留已有 confirmed；
      未授权时拆掉误提交字段（stripped_unconfirmed），绝不补造确认。
    """
    msg = (user_message or "").strip()
    confirming = user_requests_direction_confirm(msg)

    # 收权：null patch 永不从用户原话创造 confirmed_*
    if patch is None:
        return None, "null"

    title = str(patch.confirmed_title or "").strip()
    angle = str(patch.confirmed_angle or "").strip()

    if not confirming:
        if title or angle:
            data = patch.model_dump(mode="json")
            data["confirmed_title"] = ""
            data["confirmed_angle"] = ""
            # 若清空后仍有其他有用字段则保留 patch，否则变 None
            kept = data.get("kept_sample_note_ids") or []
            kws = data.get("targeted_keywords") or []
            wc = str(data.get("writing_constraints") or "").strip()
            if kept or kws or wc or data.get("ready_for_targeted_crawl"):
                return IntentPack.model_validate(data), "stripped_unconfirmed"
            return None, "stripped_unconfirmed_to_null"
        return patch, "ok_no_confirm"

    # 用户话面像确认，但 LLM 未给出非空 confirmed_* → 保持未补写（允许漏确认）
    if not (title or angle):
        return patch, "empty_confirm_fields_kept"

    if patch_diverges_from_user_direction(msg, title, angle):
        return build_user_anchored_pack(msg, patch), "rewrote_divergent_confirm"

    return patch, "ok_confirm"
