"""
稿件确认前的轻量「未确认个人经历」提示。

不阻断写稿；不对普通观点/共情/假设性场景误报。
不做独立审核服务或多 Agent。
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Sequence


# 可能被读成「创作者亲身经历」的具体叙事（按句抽取）
_CLAIM_PATTERNS = [
    re.compile(
        r"[^。！？\n]*我(去年|前年|上个月|上周|前天|昨天|有段时间)[^。！？\n]{2,}[。！？]?"
    ),
    re.compile(
        r"[^。！？\n]*(去年|前年|上个月|上周|前天|昨天|有段时间)我[^。！？\n]{2,}[。！？]?"
    ),
    re.compile(r"[^。！？\n]*我(曾经|亲自)[^。！？\n]{4,}[。！？]?"),
    re.compile(
        r"[^。！？\n]*(硬啃了|玩了|通关了|通了|试玩了|花了)\s*"
        r"[\d一二三四五六七八九十百千万两]+"
        r"\s*(多)?(来)?(个)?(小时|天|周|个月)[^。！？\n]*[。！？]?"
    ),
    re.compile(r"[^。！？\n]*我(关掉|关闭了|变卖)[^。！？\n]{2,}[。！？]?"),
    re.compile(
        r"[^。！？\n]*(朋友|同事|带教|主管|老板)[^。！？\n]{0,16}"
        r"(拉我|陪我|跟我说|对我说|坐我旁边|教了我)[^。！？\n]*[。！？]?"
    ),
    re.compile(r"[^。！？\n]*我(入职|离职|辞职|转正|加班到)[^。！？\n]{2,}[。！？]?"),
    re.compile(r"[^。！？\n]*治好了我的[^。！？\n]{2,}[。！？]?"),
    re.compile(r"[^。！？\n]*我躲在[^。！？\n]{2,}[。！？]?"),
    re.compile(r"[^。！？\n]*带教[^。！？\n]{0,20}陪我[^。！？\n]*[。！？]?"),
    re.compile(r"[^。！？\n]*我在厕所[^。！？\n]{2,}[。！？]?"),
    re.compile(r"[^。！？\n]*(把)?辞职信[^。！？\n]{0,20}(打了|写了|删)[^。！？\n]*[。！？]?"),
    re.compile(
        r"[^。！？\n]*试用期第[\d一二三四五六七八九十]+(周|天|个月)[^。！？\n]{0,8}我[^。！？\n]{4,}[。！？]?"
    ),
]

# 明显偏观点/共情/互动的句子：即使含「我」也不提示
_SOFT_FIRST_PERSON = re.compile(
    r"(我觉得|我感觉|我想|我懂|我陪|我更|我其实|我不是说|"
    r"有时候|你有没有|如果你|可以先|先别|评论区|"
    r"按我的经验|我一般会|我更在意)"
)

_HINT_INTRO = (
    "这篇稿件使用了第一人称叙事，其中有几处个人经历尚未由你确认。"
    "请检查是否符合你的实际情况；不符合的地方可以修改，"
    "或保留共情表达但换一种说法。"
)


def _split_sentences(text: str) -> List[str]:
    raw = (text or "").strip()
    if not raw:
        return []
    parts = re.split(r"(?<=[。！？\n])", raw)
    out: List[str] = []
    for p in parts:
        s = p.strip()
        if s:
            out.append(s)
    return out


def _normalize(s: str) -> str:
    return re.sub(r"\s+", "", (s or "").strip())


def _covered_by_creator(sentence: str, creator_experience: str) -> bool:
    """创作者素材已覆盖时不提示（宽松：共享较长子串或关键名词重叠）。"""
    exp = _normalize(creator_experience)
    sent = _normalize(sentence)
    if not exp or not sent:
        return False
    if sent in exp or exp in sent:
        return True
    # 抽 4+ 汉字片段：若 ≥2 个命中创作者素材，视为已提供
    chunks = re.findall(r"[\u4e00-\u9fff]{4,8}", sentence)
    hits = sum(1 for c in chunks if c in exp)
    return hits >= 2


def _accepted_covers(sentence: str, accepted_sentences: Sequence[str]) -> bool:
    sent = _normalize(sentence)
    if not sent:
        return False
    for a in accepted_sentences or []:
        ak = _normalize(str(a or ""))
        if not ak:
            continue
        if sent == ak or sent in ak or ak in sent:
            return True
    return False


def extract_unverified_experience_sentences(
    text: str,
    *,
    creator_experience: str = "",
    accepted_sentences: Optional[Sequence[str]] = None,
) -> List[str]:
    """从正文/标题中抽出需确认的具体经历句。"""
    found: List[str] = []
    seen = set()
    accepted = list(accepted_sentences or [])
    for sent in _split_sentences(text):
        if _SOFT_FIRST_PERSON.search(sent) and not any(
            p.search(sent)
            for p in _CLAIM_PATTERNS
            if "我觉得" not in p.pattern and "我感觉" not in p.pattern
        ):
            # 纯软表达：若整句主要是观点且不含硬经历模式，跳过
            hard = any(p.search(sent) for p in _CLAIM_PATTERNS)
            if not hard:
                continue
        matched = False
        for pat in _CLAIM_PATTERNS:
            m = pat.search(sent)
            if m:
                matched = True
                break
        if not matched:
            continue
        if _covered_by_creator(sent, creator_experience):
            continue
        if _accepted_covers(sent, accepted):
            continue
        key = _normalize(sent)
        if key in seen:
            continue
        seen.add(key)
        found.append(sent.strip())
    return found


def build_experience_confirmation(
    writer_result: Optional[Dict[str, Any]],
    *,
    creator_experience: str = "",
    accepted_sentences: Optional[Sequence[str]] = None,
    resolution_log: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """
    基于 Writer 结果生成确认提示。
    无待确认句时：needs_confirmation=False，不展示多余文案。
    accepted_sentences：创作者已「确认真实」的句子，重检时不再提示。
    """
    accepted = [str(x) for x in (accepted_sentences or []) if str(x or "").strip()]
    sentences: List[str] = []
    for block in (writer_result or {}).get("results") or []:
        if not isinstance(block, dict):
            continue
        topic = block.get("topic") if isinstance(block.get("topic"), dict) else {}
        title = str((topic or {}).get("title") or "")
        for c in block.get("contents") or []:
            if not isinstance(c, dict):
                continue
            blob = "\n".join(
                [
                    title,
                    str(c.get("title") or ""),
                    str(c.get("body") or c.get("content") or ""),
                ]
            )
            sentences.extend(
                extract_unverified_experience_sentences(
                    blob,
                    creator_experience=creator_experience,
                    accepted_sentences=accepted,
                )
            )
    # 去重保序
    uniq: List[str] = []
    seen = set()
    for s in sentences:
        k = _normalize(s)
        if k in seen:
            continue
        seen.add(k)
        uniq.append(s)

    log = list(resolution_log or [])
    if not uniq:
        return {
            "needs_confirmation": False,
            "message": "",
            "sentences": [],
            "display_text": "",
            "accepted_sentences": accepted,
            "resolution_log": log,
        }

    lines = [_HINT_INTRO, "", "待确认的句子："]
    for s in uniq[:8]:
        lines.append(f"- 「{s}」")
    display = "\n".join(lines)
    return {
        "needs_confirmation": True,
        "message": _HINT_INTRO,
        "sentences": uniq[:8],
        "display_text": display,
        "accepted_sentences": accepted,
        "resolution_log": log,
    }


def replace_sentence_in_text(text: str, old: str, new: Optional[str]) -> str:
    """替换或删除一处原句；删除后清理多余空白。"""
    src = text or ""
    target = (old or "").strip()
    if not target or target not in src:
        return src
    if new is None:
        out = src.replace(target, "")
    else:
        out = src.replace(target, new)
    out = re.sub(r"[ \t]+\n", "\n", out)
    out = re.sub(r"\n{3,}", "\n\n", out)
    out = re.sub(r"[ \t]{2,}", " ", out)
    return out.strip()


def apply_sentence_change_to_writer_result(
    writer_result: Dict[str, Any],
    *,
    old_sentence: str,
    new_sentence: Optional[str],
) -> Dict[str, Any]:
    """
    就地改写 writer_result 中标题/正文里的原句。
    new_sentence=None 表示删除。
    """
    import copy

    payload = copy.deepcopy(writer_result or {})
    old = (old_sentence or "").strip()
    if not old:
        return payload
    for block in payload.get("results") or []:
        if not isinstance(block, dict):
            continue
        topic = block.get("topic")
        if isinstance(topic, dict) and old in str(topic.get("title") or ""):
            topic["title"] = replace_sentence_in_text(
                str(topic.get("title") or ""), old, new_sentence
            )
        for c in block.get("contents") or []:
            if not isinstance(c, dict):
                continue
            for field in ("title", "body", "content"):
                val = c.get(field)
                if isinstance(val, str) and old in val:
                    c[field] = replace_sentence_in_text(val, old, new_sentence)
    return payload


def format_creator_experience_block(creator_experience: str) -> str:
    text = (creator_experience or "").strip()
    if not text:
        return ""
    return (
        "【创作者提供的真实经历】\n"
        "以下内容由创作者本人确认，写稿时可自然写成第一人称亲身经历；"
        "不要夸大，也不要改成别人的故事。\n"
        f"{text[:2000]}"
    )


DIRECT_AUTHENTICITY_BLOCK = (
    "【第一人称与经历边界】\n"
    "允许：有依据的第一人称观点、口语共情、提问、普遍场景、合理假设；"
    "不默认写成亲历分享，也不默认必须使用第一人称。"
    "禁止：把评论/他人笔记经历改写成创作者亲历；"
    "禁止在无「创作者提供的真实经历」时编造具体时长、私人对话、履历、亲测行程与结果数据。"
    "不要为了避嫌而改成干巴第三人称报告体；缺的是冒充经历，不是缺可读性。"
)

# 【历史复现专用】
# 该块的等价内容已并入全局唯一 Writer Prompt（app/prompts/content_generation_prompt.txt 尾部
# 「——泛化写作规范——」）。生产路径**不消费**此常量（Direct 早已停止向 task_context 追加它），
# 保留仅供历史实验脚本与快照复现使用。任何新代码不得注入此块。
DIRECT_EXPRESSION_NORMS_BLOCK = (
    "【Direct 泛化写作规范】\n"
    "1. 不预设文章体裁与叙述人称。根据创作目标、选题与本次材料特征，自主判断叙述立场"
    "（亲历者/观察者/分析者等）、表达方式（叙事、观点、机制解释、信息整理、评价、教程或分享）"
    "与内容结构；不要先套个人分享体再填材料。\n"
    "2. 研究材料不仅决定写什么，也应影响怎么写：从材料提取表达特征、论证方式与组织线索；"
    "提取规律，不要机械模仿原文或其它博主口吻，也不要把材料拼接成摘要。\n"
    "3. 区分事实、他人观点、创作者观点与已确认的真实个人经历；无依据不编亲测、私人细节或行程履历。"
    "材料不足时可用合理的分析性表达，不为凑某一体裁而造假。\n"
    "4. 最终以读者价值与文章自然度为目标：共鸣题可保留温度；攻略/测评/推荐可走非亲测体；"
    "种草推荐不等于假装亲测。"
)
