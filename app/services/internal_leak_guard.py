# -*- coding: utf-8 -*-
"""后台研究信息泄露护栏：检测 / 升级 / 策略措辞消毒。

产品底线：内部控制信息可指导写稿，不得未经创作转化进入读者正文。
本模块提供确定性辅助（非唯一验收手段）；与 Prompt 纪律配合使用。
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Sequence, Tuple

# 明确的「向读者汇报 Agent 核验/执行过程」标记（组合命中更稳）
_PROCESS_MARKERS = (
    "一手核验",
    "先标待确认",
    "不写成已定",
    "不写成已确认",
    "未获一手",
    "没有一手核验",
    "本次核验",
    "核验支持程度",
    "本文不替官方下结论",
    "支持程度不足",
    "不得写成已确认",
    "标待确认",
    "待确认状态",
    "官方是否明确说明也存疑",
)

# 合理读者向争议/边界（单独出现不构成泄露）
_READER_OK_HINTS = (
    "玩家说法不一",
    "评论区有分歧",
    "说法不一致",
    "以游戏内实际为准",
    "不同攻略写法不同",
    "适用范围",
)

# Strategy 把内部纪律误写成「正文必须汇报」的典型句式
_STRATEGY_BODY_REPORT_RE = re.compile(
    r"(正文中?应?明确标注为?待确认[^。；;]*)"
    r"|(转入边界说明[^。；;]*待确认[^。；;]*)"
    r"|(保持待确认状态[^。；;]*)"
    r"|(应明确标注为待确认状态[^。；;]*)"
)


def looks_like_internal_process_leak(text: str) -> bool:
    """句子是否像在向读者汇报后台核验/执行状态。"""
    s = (text or "").strip()
    if not s or len(s) < 6:
        return False
    hits = sum(1 for m in _PROCESS_MARKERS if m in s)
    if hits >= 1 and any(
        k in s
        for k in (
            "先标",
            "一手核验",
            "本文不替",
            "不写成已定",
            "不写成已确认",
            "本次核验",
            "核验支持",
            "待确认状态",
            "标待确认",
            "也存疑",
        )
    ):
        # 纯读者向争议句：有「玩家/评论分歧」且无过程标记 → 放行
        if hits == 0:
            return False
        return True
    # 软化后的过程腔
    if "本文不替官方下结论" in s:
        return True
    if "官方介绍里是否写清楚目前不好判断" in s:
        return True
    if "目前不好判断" in s and ("官方" in s or "核验" in s or "流程" in s):
        return True
    return False


def find_process_leak_spans(body: str) -> List[str]:
    """从正文中找出疑似过程泄露句（按句号/换行切）。"""
    text = (body or "").strip()
    if not text:
        return []
    parts = re.split(r"(?<=[。！？\n])", text)
    out: List[str] = []
    for p in parts:
        chunk = p.strip()
        if not chunk:
            continue
        if looks_like_internal_process_leak(chunk):
            # 避免把正当读者争议整段误杀：仅含玩家分歧、无过程标记则跳过
            if any(h in chunk for h in _READER_OK_HINTS) and not any(
                m in chunk for m in _PROCESS_MARKERS
            ):
                continue
            out.append(chunk)
    return out


def sanitize_strategy_uncertainty(text: str) -> str:
    """把「要求正文标注待确认」改回内部执行纪律。"""
    s = (text or "").strip()
    if not s:
        return s
    s2 = _STRATEGY_BODY_REPORT_RE.sub(
        "不得写成已确认事实；非文章核心则可省略，勿向读者汇报核验状态",
        s,
    )
    # 常见整句替换
    replacements = (
        (
            "正文中应明确标注为待确认状态",
            "不得写成已确认事实；非核心则可省略，勿向读者汇报核验/待确认状态",
        ),
        (
            "应明确标注为待确认状态",
            "不得写成已确认；非核心可省略，勿汇报核验状态",
        ),
        (
            "保持待确认状态，不写成已确认",
            "不得写成已确认；非核心可省略",
        ),
    )
    for a, b in replacements:
        if a in s2:
            s2 = s2.replace(a, b)
    return s2


def sanitize_strategy_structure(text: str) -> str:
    """去掉 structure 里「必须写边界说明/待确认汇报」的规划。"""
    s = (text or "").strip()
    if not s:
        return s
    # 删除「然后转入边界说明：…不写成已确认」类从句
    s2 = re.sub(
        r"[。；]?\s*然后转入边界说明[：:][^。；]*",
        "。",
        s,
    )
    s2 = sanitize_strategy_uncertainty(s2)
    s2 = re.sub(r"[。；]{2,}", "。", s2).strip("；。 ")
    if s2 and not s2.endswith(("。", "！", "？")):
        s2 += "。"
    return s2 or s


INTERNAL_LEAK_ISSUE_TYPE = "off_brief"


def upgrade_critic_issues_for_internal_leak(
    issues: Sequence[Any],
    *,
    draft_body: str = "",
) -> List[Dict[str, Any]]:
    """将过程泄露相关 issue 升为 must_fix，并补齐遗漏的泄露句。"""
    out: List[Dict[str, Any]] = []
    seen_quotes = set()
    for raw in issues or []:
        if not isinstance(raw, dict):
            continue
        it = dict(raw)
        quote = str(it.get("quote") or "").strip()
        reason = str(it.get("reason") or "")
        blob = f"{quote}\n{reason}\n{it.get('suggested_fix') or ''}"
        if looks_like_internal_process_leak(quote) or looks_like_internal_process_leak(
            blob
        ):
            it["severity"] = "must_fix"
            it["issue_type"] = INTERNAL_LEAK_ISSUE_TYPE
            fix = str(it.get("suggested_fix") or "")
            if looks_like_internal_process_leak(fix) or not fix.strip():
                it["suggested_fix"] = (
                    "删除该句后台核验/执行说明；非文章核心则整段省略；"
                    "勿改写成「本文不替官方下结论」「目前不好判断」等过程腔。"
                )
            if "过程" not in reason and "工作备注" not in reason:
                it["reason"] = (
                    (reason + "；" if reason else "")
                    + "后台核验状态/执行约束进入读者正文，属于必须清除的内部信息泄露。"
                ).strip("；")
        out.append(it)
        if quote:
            seen_quotes.add(quote)

    for span in find_process_leak_spans(draft_body):
        if span in seen_quotes:
            continue
        if any(span in q or q in span for q in seen_quotes if q):
            continue
        out.append(
            {
                "quote": span[:180],
                "issue_type": INTERNAL_LEAK_ISSUE_TYPE,
                "severity": "must_fix",
                "reason": "正文含后台核验/执行过程说明，读者不应看到 Agent 工作备注。",
                "material_support": "内部约束/核验状态，非读者向事实材料",
                "suggested_fix": (
                    "删除该过程说明；有充分依据的事实可正常写，"
                    "无依据且非核心则省略；勿软化成另一句工作备注。"
                ),
            }
        )
        seen_quotes.add(span)
    return out


def reconcile_revise_against_must_fix(
    *,
    must_issues: Sequence[Dict[str, Any]],
    title_a: str,
    body_a: str,
    title_b: str,
    body_b: str,
) -> Dict[str, Any]:
    """按正文真实变化对齐 accepted/rejected，并检测残留过程泄露。"""
    blob_b = f"{title_b or ''}\n{body_b or ''}"
    accepted: List[str] = []
    rejected: List[str] = []
    for it in must_issues or []:
        if not isinstance(it, dict):
            continue
        quote = str(it.get("quote") or "").strip()
        if not quote:
            continue
        if quote in blob_b:
            rejected.append(f"{quote} —— 修订后原文仍在")
        else:
            accepted.append(quote)

    residual = find_process_leak_spans(body_b or "")
    leak_unresolved = bool(residual)
    # 若 must 里本是泄露句但 quote 被改软后仍泄露
    if not leak_unresolved:
        for it in must_issues or []:
            if not isinstance(it, dict):
                continue
            if (it.get("issue_type") or "") != INTERNAL_LEAK_ISSUE_TYPE:
                q = str(it.get("quote") or "")
                if looks_like_internal_process_leak(q):
                    # 原文没了，但要确认没有等价过程腔
                    continue
            else:
                # leak issue：若 quote 不在 B 但 residual 空，算解决
                pass
    if residual:
        for span in residual:
            tip = f"{span[:120]} —— 修订后仍含过程/核验说明"
            if tip not in rejected:
                rejected.append(tip)

    return {
        "accepted_issue_quotes": accepted,
        "rejected_issue_quotes": rejected,
        "residual_leak_spans": residual,
        "leak_unresolved": leak_unresolved,
    }


__all__ = [
    "INTERNAL_LEAK_ISSUE_TYPE",
    "find_process_leak_spans",
    "looks_like_internal_process_leak",
    "reconcile_revise_against_must_fix",
    "sanitize_strategy_structure",
    "sanitize_strategy_uncertainty",
    "upgrade_critic_issues_for_internal_leak",
]
