"""材料研讨回合分流：问「已定方向是什么」不再走倒样本填表链路。"""

from __future__ import annotations

import re
from typing import Any, Dict, Optional

# 明确要证据 / 清单（不含单独的「表格」，以免「别给我表格」误入）
_EVIDENCE_RE = re.compile(
    r"对照表|分类|归类|对比|评论区|(?<!别给我)(?<!不要)(?<!不用)评论|"
    r"哪些笔记|样本里|摊开|"
    r"第\s*[0-9一二三四五六七八九十两]+\s*[条篇个款]|"
    r"结合.{0,12}(笔记|评论)"
)
_TABLE_NEG_RE = re.compile(r"(别|不要|不用).{0,10}(对照表|表格|表)")
_COMMIT_RE = re.compile(
    r"(具体|到底)?.{0,12}方向.{0,12}(是什么|什么样|怎么定|怎么写|哪一种)|"
    r"(往|按)哪个方向写|"
    r"你打算(怎么写|做什么方向)|"
    r"这篇(到底)?(怎么写|写什么|往哪)|"
    r"为什么(值得写|这么写|定这个|写这个)|"
    r"直接说.{0,8}(结论|这篇|方向|写什么)|"
    r"(别|不要).{0,8}(给)?(表|对照表).{0,12}(结论|写什么|方向)?"
)


def pack_is_locked(session: Optional[Dict[str, Any]]) -> bool:
    rec = session or {}
    pack = rec.get("intent_pack") if isinstance(rec.get("intent_pack"), dict) else {}
    sel = rec.get("selected_opportunity") if isinstance(rec.get("selected_opportunity"), dict) else {}
    return bool(
        str(pack.get("confirmed_title") or "").strip()
        or str(pack.get("confirmed_angle") or "").strip()
        or str(sel.get("title") or "").strip()
    )


def explicit_evidence_request(user_message: str) -> bool:
    msg = (user_message or "").strip()
    if not msg:
        return False
    table_neg = bool(_TABLE_NEG_RE.search(msg))
    hit = bool(_EVIDENCE_RE.search(msg))
    if table_neg and not re.search(
        r"评论|第\s*[0-9一二三四五六七八九十两]+\s*[条篇个款]|哪些笔记|分类|归类|结合",
        msg,
    ):
        return False
    return hit


def infer_material_turn_kind(
    session: Optional[Dict[str, Any]],
    user_message: str,
) -> str:
    """evidence=要清单/评论；commit=问已定方向；discuss=开放研讨。

    已锁定后问「方向/怎么写」优先走 commit，避免和对照表要求叠成一份报告。
    """
    msg = (user_message or "").strip()
    if not msg:
        return "discuss"
    locked = pack_is_locked(session)
    if locked and _COMMIT_RE.search(msg):
        return "commit"
    if explicit_evidence_request(msg):
        return "evidence"
    if locked and len(msg) <= 48 and ("方向" in msg or "怎么写" in msg):
        return "commit"
    return "discuss"
