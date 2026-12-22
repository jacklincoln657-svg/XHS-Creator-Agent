"""
意图分析（无状态旁路）

输入：用户本次 query + 可选账号 profile + conversation_context
输出：ResearchBrief（含 status 流程门禁）

设计约定：
- Structured Output + 中等 temperature（约 0.55）；口语靠 assistant_reply
- 是否允许检索由 status + 代码门禁决定，不以 confidence 单独开搜
- 生产路径：prepare_gated_request → preview / run（见 research/run_executor.py）
- 选题页主路径：每轮 user_query + conversation_context；勿依赖 clarification 拼接
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple, TypeVar, Union

import yaml
from langchain_core.output_parsers import PydanticOutputParser
from langchain_core.prompts import ChatPromptTemplate
from langchain_openai import ChatOpenAI
from pydantic import ValidationError

from app.core.config import settings
from app.models.schemas import ResearchBrief, SearchCrawlRequest

T = TypeVar("T")

ACCOUNTS_DIR = Path("data/accounts")
BRIEF_TRACE_DIR = Path("data/debug/intent/runs")


class IntentAnalysisError(Exception):
    """解析失败 / Schema 校验失败 / Brief 不完整，下游不得继续检索。"""


class RetrievalGateError(IntentAnalysisError):
    """Brief 不允许进入检索。"""

    def __init__(self, message: str, *, brief: Optional[ResearchBrief] = None):
        super().__init__(message)
        self.brief = brief


def _load_prompt() -> str:
    return Path("app/prompts/intent_analysis_prompt.txt").read_text(encoding="utf-8")


def _load_insight_prompt() -> str:
    """洞察路径的意图分析 prompt（**独立人设**）。

    ⚠️ 创作 prompt 的人设是「博主身边的创作帮手…写成能发的小红书」
    ⇒ 洞察必须用**独立人设**（「帮用户摸清一个领域的研究助手」），
    否则洞察的用户输入会被按创作意图解析（污染 `task_goal` / `creation_goal`）。
    """
    return Path("app/prompts/intent_analysis_insight_prompt.txt").read_text(encoding="utf-8")


def load_account_profile(
    account_id: Optional[str] = None,
    *,
    path: Optional[Union[str, Path]] = None,
) -> Optional[Dict[str, Any]]:
    """可选读取账号 YAML；找不到则返回 None，不报错。"""
    if path is not None:
        p = Path(path)
    elif account_id:
        p = ACCOUNTS_DIR / f"{account_id}.yaml"
        if not p.exists():
            # 允许示例文件名
            alt = ACCOUNTS_DIR / f"{account_id}.example.yaml"
            p = alt if alt.exists() else p
    else:
        return None
    if not p.exists():
        return None
    try:
        data = yaml.safe_load(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def format_account_profile_block(profile: Optional[Dict[str, Any]]) -> str:
    if not profile:
        return "（未提供账号定位）"
    try:
        return yaml.safe_dump(profile, allow_unicode=True, sort_keys=False).strip()
    except Exception:
        return str(profile)


def build_intent_llm(*, temperature: float = 0.55) -> ChatOpenAI:
    """略高温度：澄清话术更自然；门禁仍靠 Schema + status，不靠低温背稿。"""
    kwargs = {
        "model": settings.openai_model,
        "temperature": temperature,
        "api_key": settings.openai_api_key,
    }
    if settings.openai_base_url:
        kwargs["base_url"] = settings.openai_base_url
    return ChatOpenAI(**kwargs)


def validate_brief_or_raise(brief: ResearchBrief) -> ResearchBrief:
    """再次走 Schema 规则；失败则抛 IntentAnalysisError。"""
    try:
        return ResearchBrief.model_validate(brief.model_dump())
    except ValidationError as e:
        raise IntentAnalysisError(f"ResearchBrief 校验失败: {e}") from e


def brief_allows_retrieval(brief: ResearchBrief) -> bool:
    """流程门禁：仅 status=ready 且通过校验时允许检索。confidence 不参与决策。"""
    try:
        validate_brief_or_raise(brief)
    except IntentAnalysisError:
        return False
    return brief.status == "ready"


def assert_brief_allows_retrieval(brief: ResearchBrief) -> None:
    try:
        validate_brief_or_raise(brief)
    except IntentAnalysisError as e:
        raise RetrievalGateError(str(e), brief=brief) from e
    if brief.status != "ready":
        raise RetrievalGateError(
            f"status={brief.status!r}，禁止检索"
            + (
                f"；请先确认：{brief.clarifying_question}"
                if brief.clarifying_question
                else ""
            ),
            brief=brief,
        )


def run_with_retrieval_gate(
    brief: Optional[ResearchBrief],
    retrieve_fn: Callable[[], T],
    *,
    parse_error: Optional[BaseException] = None,
) -> T:
    """
    检索门禁包装：Brief 缺失、解析失败、校验失败或 needs_clarification 时，
    绝不调用 retrieve_fn。

    生产 preview/run 走 prepare_gated_request → assert_brief_allows_retrieval；
    本函数供单测与旁路复用同一套门禁语义。
    """
    if parse_error is not None:
        raise RetrievalGateError(
            f"意图输出无效，禁止检索: {parse_error}"
        ) from parse_error
    if brief is None:
        raise RetrievalGateError("Brief 缺失，禁止检索")
    assert_brief_allows_retrieval(brief)
    return retrieve_fn()


def analyze_intent(
    user_query: str,
    *,
    account_profile: Optional[Dict[str, Any]] = None,
    account_id: Optional[str] = None,
    conversation_context: Optional[str] = None,
    available_material_context: Optional[str] = None,
    temperature: float = 0.55,
    research_path: Optional[str] = None,
) -> ResearchBrief:
    """
    无状态意图分析。成功返回已通过 Schema 校验的 ResearchBrief。
    解析/校验失败抛 IntentAnalysisError（调用方不得开搜）。
    conversation_context：可选近期对话，减轻「每轮失忆」。

    available_material_context（Stage 6 A6-9，可选）：
        后端构造的**当前会话可用材料**的客观描述（数量、标题摘要、是否有评论/正文快照）。
        只用于帮助模型判断 material_mode（用户想用哪类材料），**不是**材料正文，
        也不代表用户已经选定了这些材料 —— 用户意图仍以 user_query 为准。
        留空则该块渲染为「暂无可用材料」，旧调用行为完全不变。
    """
    q = (user_query or "").strip()
    if not q:
        raise IntentAnalysisError("用户输入为空，禁止检索")

    # ⚠️ **P4 · 洞察路径用独立人设**（创作路径**逐字不变**）。
    #    缺省 / "creation" ⇒ 走创作 prompt（行为完全不变）。
    _path = str(research_path or "creation").strip().lower() or "creation"
    is_insight = _path == "insight"

    profile = account_profile
    if profile is None and account_id:
        profile = load_account_profile(account_id)
    # ⚠️ 洞察路径**不注入账号画像** —— 账号定位是创作语义，
    #    注入会让洞察结果被「这个账号该写什么」污染（决策 6 同源污染）。
    if is_insight:
        profile = None

    parser = PydanticOutputParser(pydantic_object=ResearchBrief)
    prompt = ChatPromptTemplate.from_template(
        _load_insight_prompt() if is_insight else _load_prompt()
    )
    llm = build_intent_llm(temperature=temperature)
    chain = prompt | llm | parser
    ctx = (conversation_context or "").strip() or "（无）"
    mat_ctx = (available_material_context or "").strip() or "（当前会话暂无可用材料）"
    # 检索方向上限是产品常量，不跟档位走。
    from app.services.research.budget import MAX_SEARCH_QUERIES

    max_search_queries = MAX_SEARCH_QUERIES

    # ── 能力咨询意图（2026-11-27）────────────────────────────────────
    # ⚠️ 这**只**是一个「告诉 Prompt 这一轮是能力咨询」的**提示位**，
    #    **不**改变门禁语义：能力咨询仍必须 status=needs_clarification
    #    ⇒ 不检索、不建 Handoff、不调 Writer。
    #    能力咨询**不会**因为这个标志而放行检索 —— 门禁只看 status。
    is_capability_query = _looks_like_capability_query(q)
    capability_hint = (
        "本轮用户问的是**能力咨询**（想了解你能做什么）。"
        "请走「能力咨询」分支：直接给能力介绍 + 测试入口，"
        "**不要**启动采集、**不要**索取题材、**不要**进入普通选题流程。"
        if is_capability_query
        else "（本轮不是能力咨询，按普通选题意图处理。）"
    )

    try:
        result: ResearchBrief = chain.invoke(
            {
                "user_query": q,
                "conversation_context": ctx,
                "available_material_context": mat_ctx,
                "account_profile_block": format_account_profile_block(profile),
                "format_instructions": parser.get_format_instructions(),
                "max_search_queries": max_search_queries,
                "capability_hint": capability_hint,
            }
        )
    except ValidationError as e:
        raise IntentAnalysisError(f"ResearchBrief Schema 校验失败: {e}") from e
    except Exception as e:
        raise IntentAnalysisError(f"意图分析解析失败: {e}") from e

    return validate_brief_or_raise(result)


# 仅 compose_intent_query 旧 API 兼容；选题页主路径不走 clarification 拼接。
#
# ⚠️ 宽口径「元问题/闲聊」标记（含「你是谁」这类**不需要**能力介绍的问题）。
#    能力咨询的**独立**判定见下方 `_looks_like_capability_query()`。
_META_INTENT_MARKERS = (
    "你能做什么",
    "你会什么",
    "你会啥",
    "你会做什么",
    "怎么用",
    "如何使用",
    "你是谁",
    "介绍一下你",
    "有什么功能",
    "能帮我做什么",
    # ── 能力咨询（2026-11-27）：扩充问法覆盖 ──────────────────────────
    "有哪些功能",
    "有什么能力",
    "有哪些能力",
    "我应该怎么使用你",
    "我该怎么用你",
    "我可以用你做什么",
    "我能用你做什么",
    "你能帮我做什么",
    "你的能力",
    "你的功能",
    "能做什么事",
    "能帮我做哪些",
    "可以做什么",
    "能帮我做到什么",
)

# ── 能力咨询意图（2026-11-27）─────────────────────────────────────────
#
# ⚠️ **独立于 `_META_INTENT_MARKERS`** —— 后者是「元问题/闲聊」的宽口径，
#    包含「你是谁」这类**不需要**能力介绍的问题。
#    本组是**明确在问「你能做什么」**的问法，需要走**完整能力介绍**分支。
#
# ## 为什么需要独立识别
#    原实现把能力咨询混在「元问题」里，Prompt 只给了「一两句说清三件事 +
#    请他丢个题材过来」一行规则 ⇒ 不同问法产出近似固定话术。
#    现在：能力咨询有**独立的回答规则 + 独立的能力清单**，
#    判定也独立 ⇒ 不同问法都能给出一致的核心能力说明。
#
# ## 为什么不走「纯前端/纯正则」分支
#    能力介绍需要**按语境组织语言**（用户可能已经有一半上下文），
#    仍由 LLM 生成；本函数只负责**判定意图**，
#    让 Prompt 知道「这一轮是能力咨询，请走介绍分支」。
#
_CAPABILITY_QUERY_MARKERS = (
    "你能做什么",
    "你能做到什么",
    "你能做到什么事",
    "你能做到什么事情",
    "你可以做什么",
    "你会做什么",
    "有什么功能",
    "有哪些功能",
    "有啥功能",
    "有什么能力",
    "有哪些能力",
    "有什么本事",
    "有啥本事",
    "有哪些本事",
    "你的功能",
    "你的能力",
    "你都能做什么",
    "能帮我做什么",
    "你能帮我做什么",
    "你能帮我做哪些",
    "我可以用你做什么",
    "我能用你做什么",
    "我能用你做啥",
    "可以做什么",
    "能做什么事",
    "能帮我做到什么",
)

# ⚠️ 「怎么用 / 如何使用 / 你是谁 / 介绍一下你」**不在**本组 ——
#    它们更像「使用说明」或「自我介绍」，不必展开完整能力清单。
#    （若用户明确问「你有哪些功能，我该怎么用你」，前一半会命中本组。）

# 能力咨询的**问句**长度上限（兜底；真正的判别靠下面的残余内容检查）。
_CAPABILITY_QUERY_MAX_LEN = 40

# 命中标记后，允许残留的**纯语气/指代/标点**字符。
# ⚠️ 只要残留里有任何**实义内容**（题材、任务、对象、动作）⇒ 不是能力咨询。
#
# 例：
#   「你有哪些功能？」→「有哪些功能」命中，残留「你？」⇒ 全是允许字符 ⇒ 能力咨询 ✅
#   「你会做什么？我想写《小王子》」→ 残留「？我想写《小王子》」⇒ 含「想/写」⇒ 创作意图 ✅
_CAPABILITY_RESIDUE_ALLOWED_CHARS = set(
    "？?。．！!，、 \t～~"
    "呀啊呢吗哦嗷哈吧呗嘛啦"
    "你我您它他她"
    "的是不"
    "什么哪些哪啥件事儿事"
    "能会可以有用"
    "帮给做用叫"
    "都还请"
)


def _looks_like_capability_query(text: str) -> bool:
    """判定本轮是否**能力咨询**（用户明确在问「你能做什么」）。

    ## 判定口径（三条**同时**满足才算）
    1. 命中 `_CAPABILITY_QUERY_MARKERS` 中任一标记；
    2. **整个输入**长度 ≤ `_CAPABILITY_QUERY_MAX_LEN`（兜底，防超长句误判）；
    3. **残余内容检查**：把命中的标记从原文里去掉后，剩余的每个字符
       都必须落在 `_CAPABILITY_RESIDUE_ALLOWED_CHARS` 里
       （只有语气词/指代/标点），即**没有夹带题材、任务或对象**。

    ## 第 3 条为什么必须有（关键）
    「你会做什么？我想写《小王子》的笔记」长度为 17，**通不过**长度门槛 ——
    但它**不是**能力咨询，是带能力问法的真实创作请求。
    靠「去掉标记后还有实义内容」才能正确区分这两者。

    ## 为什么不靠「关键词是否出现」
    「我想写《小王子》，你能帮我梳理一下吗？」含「你能帮我做什么」的近形，
    但它明确带题材 ⇒ 必须判为**普通创作意图**（要正常澄清、正常采集）。

    ## 与 `_looks_like_meta_intent` 的关系
    - `_looks_like_meta_intent`：**宽**（含「你是谁」），只用于旧 clarification 拼接
    - `_looks_like_capability_query`：**窄**（只含明确的「能做什么」），用于能力介绍分支判定
    """
    t = (text or "").strip().lower()
    if not t:
        return False
    if len(t) > _CAPABILITY_QUERY_MAX_LEN:
        return False

    hit = None
    for m in _CAPABILITY_QUERY_MARKERS:
        if m in t:
            # 取**最长**命中 ⇒ 「你能帮我做什么」优先于「你能做什么」
            if hit is None or len(m) > len(hit):
                hit = m
    if not hit:
        return False

    residue = t.replace(hit, "").strip()
    if not residue:
        return True
    return all(ch in _CAPABILITY_RESIDUE_ALLOWED_CHARS for ch in residue)


def _looks_like_meta_intent(text: str) -> bool:
    """宽口径「元问题/闲聊」判定 —— **仅**用于旧 clarification 拼装
    （`compose_intent_query` 的旧兼容分支）。

    ⚠️ **不用于**能力介绍分支判定 —— 能力咨询的判定见
    `_looks_like_capability_query()`（更窄、更明确）。

    ⚠️ **2026-12-06 说明**：本函数**仍在使用**（不是死代码）——
    `compose_intent_query()` 的 clarification 兼容分支仍调用它，
    且 `tests/test_capability_query_intent.py` 锁定了它的行为。
    选题页主路径不依赖它（新路径靠 prompt + conversation_context）。
    """
    t = (text or "").strip().lower()
    if not t:
        return False
    if len(t) <= 20 and any(m in t for m in _META_INTENT_MARKERS):
        return True
    return any(m in t for m in _META_INTENT_MARKERS) and len(t) < 40


def compose_intent_query(
    user_query: str,
    clarification: Optional[str] = None,
) -> str:
    """组装意图分析用的单轮文本。

    选题页 / 推荐主路径：只传 user_query（最新原话），clarification=None，
    记忆靠 conversation_context，勿依赖本函数的「用户补充澄清」拼接。

    clarification 非空时保留旧 API 行为（测试与 crawl 旧表单兼容）：
    元问题首轮 + 题材补充 → 只保留补充；否则 q + 补充行。
    """
    q = (user_query or "").strip()
    c = (clarification or "").strip()
    if not c:
        return q
    if _looks_like_meta_intent(q):
        return c
    if q:
        return f"{q}\n用户补充澄清：{c}"
    return c


def brief_from_explicit_keywords(keywords: List[str]) -> ResearchBrief:
    """
    兼容旧调用：调用方已直接给出 keywords，视为检索范围已确认（不调 LLM）。
    """
    kws = [str(k).strip() for k in keywords if str(k).strip()]
    if not kws:
        raise IntentAnalysisError("keywords 为空，无法合成 Brief")
    return ResearchBrief(
        status="ready",
        subject=f"关键词检索：{' / '.join(kws[:5])}",
        domain="用户指定关键词",
        task_goal="按用户给定关键词检索候选笔记",
        search_keywords=kws,
        confidence="high",
        need_user_confirm=False,
        ambiguity_notes="来源：调用方显式 keywords（未走自然语言意图分析）",
    )


def persist_brief_trace(
    *,
    composed_query: str,
    brief: ResearchBrief,
    source: str,
    effective_keywords: Optional[List[str]] = None,
) -> Path:
    BRIEF_TRACE_DIR.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    path = BRIEF_TRACE_DIR / f"brief_{ts}.json"
    payload = {
        "ts": ts,
        "source": source,
        "composed_query": composed_query,
        "effective_search_keywords": effective_keywords or list(brief.search_keywords),
        "brief": brief.model_dump(),
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    latest = BRIEF_TRACE_DIR / "brief_latest.json"
    latest.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def resolve_research_brief_for_crawl(
    request: SearchCrawlRequest,
) -> Tuple[ResearchBrief, str]:
    """
    为生产检索解析 Brief。
    返回 (brief, composed_query)。调用方必须再 assert_brief_allows_retrieval。
    """
    ctx = getattr(request, "conversation_context", None)

    if request.research_brief is not None:
        brief = validate_brief_or_raise(request.research_brief)
        q = compose_intent_query(
            request.user_query or brief.subject or "",
            request.clarification,
        )
        return brief, q or brief.subject

    if (request.user_query or "").strip():
        composed = compose_intent_query(request.user_query or "", request.clarification)
        brief = analyze_intent(
            composed,
            account_id=request.account_id,
            conversation_context=ctx,
            # ⚠️ **P4**：透传研究路径 ⇒ 洞察走**独立人设**的意图分析 prompt。
            #    缺省（创作）⇒ 逐字不变（行为零回归）。
            research_path=getattr(request, "research_path", None),
        )
        return brief, composed

    if any(str(k).strip() for k in (request.keywords or [])):
        brief = brief_from_explicit_keywords(list(request.keywords))
        return brief, brief.subject

    raise IntentAnalysisError("无法解析 Brief：缺少 user_query / research_brief / keywords")


def _is_insight_request(request: SearchCrawlRequest) -> bool:
    """是否为评论洞察（研究）路径。缺省/非法值一律视为创作路径。"""
    return str(getattr(request, "research_path", "") or "").strip().lower() == "insight"


def _dedupe_keywords(items: Optional[Sequence[Any]]) -> List[str]:
    """空值清理 + 精确去重，**保序**。

    ⚠️ 只做字符串规范化与精确去重：不做同义词合并、不改写词面、不做语义判断。
    洞察路径的 search_keywords 顺序承载研究角度优先级 ⇒ 这里不得重排。
    """
    out: List[str] = []
    seen = set()
    for raw in items or []:
        t = " ".join(str(raw or "").split())
        if not t:
            continue
        key = t.casefold()
        if key in seen:
            continue
        seen.add(key)
        out.append(t)
    return out


def apply_brief_keywords_to_request(
    request: SearchCrawlRequest,
    brief: ResearchBrief,
) -> SearchCrawlRequest:
    """用 Brief.search_keywords 覆盖检索词；保留 task_goal/subject 于 brief 字段中追溯。"""
    assert_brief_allows_retrieval(brief)
    data = request.model_dump()
    from app.services.retrieval_policy import merge_search_keywords, resolve_policy

    policy = resolve_policy(request)
    from app.services.research.budget import MAX_SEARCH_QUERIES

    max_q = MAX_SEARCH_QUERIES
    # ── 代码边界：检索词数不得超过预算上限 ──────────────────────────────
    # Prompt 只写「不超过 {max_search_queries}」是**软约束**，Schema 不校验条数。
    # 这里对**两条路径**统一收口，超出的词一律截断（不会多花检索预算）。
    if _is_insight_request(request):
        # 洞察：search_keywords 已按研究角度的重要性排好序 ⇒ **只截断、不重排**。
        # 若走 merge_search_keywords，超预算时会被按锚点重排并丢弃角度
        # （洞察的 creation_goal / research_request / content_angle 恒为空，锚点更少）。
        kws = _dedupe_keywords(brief.search_keywords)
    else:
        # 创作：维持既有覆盖度选取语义（精确去重 + 严格同源折叠 + 权重排序）。
        # dropped 经 crawler._build_response → budget_used["dropped_keywords"] 落盘。
        kws = merge_search_keywords(brief, policy, max_queries=max_q)
    data["keywords"] = kws[:max_q]
    # --- CreatorMemory（Stage 4）：选题研究侧注入账号既往经验 ---
    # 仅在用户显式开启且账号已绑定时生效；未开启则完全不读取。
    brief = _attach_creator_memory_context(request, brief)
    data["research_brief"] = brief
    # 已应用 Brief，避免 crawl 内重复调 LLM
    data["user_query"] = None
    data["clarification"] = None
    return SearchCrawlRequest.model_validate(data)


def _attach_creator_memory_context(
    request: SearchCrawlRequest,
    brief: ResearchBrief,
) -> ResearchBrief:
    """把账号既往经验写入 Brief（选题研究侧）。

    - 未开启 `use_creator_memory` → 原样返回（不读、不猜）。
    - 无账号绑定 → 原样返回。
    - 失败一律降级为空（不影响主流程）。
    """
    if not bool(getattr(request, "use_creator_memory", False)):
        return brief
    try:
        from app.services.creator_memory_account import (
            resolve_owner_account_key_from_yaml,
        )
        from app.services.creator_memory_injection import (
            build_research_memory_context,
            load_injectable_memories,
        )

        account_id = (getattr(request, "account_id", "") or "").strip()
        if not account_id:
            return brief
        key = resolve_owner_account_key_from_yaml(account_id)
        if not key:
            return brief
        ctx = build_research_memory_context(
            account_id,
            use_creator_memory=True,
            selected_memory_ids=getattr(request, "selected_memory_ids", None),
            research_subject=brief.subject or "",
            content_angle=brief.content_angle or "",
            task_goal=brief.task_goal or "",
            direction_ids=getattr(request, "current_direction_ids", None),
        )
        if not ctx:
            return brief
        entries = load_injectable_memories(
            key,
            research_subject=brief.subject or "",
            content_angle=brief.content_angle or "",
            task_goal=brief.task_goal or "",
            direction_ids=getattr(request, "current_direction_ids", None),
            selected_memory_ids=getattr(request, "selected_memory_ids", None),
        )
        return brief.model_copy(
            update={
                "creator_memory_context": ctx,
                "creator_memory_ids": [e.memory_id for e in entries],
            }
        )
    except Exception:
        return brief
