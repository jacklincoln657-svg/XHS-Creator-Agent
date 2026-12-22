# -*- coding: utf-8 -*-
"""
外部事实研究服务：独立、有限、可追溯。

定位
----
本模块是**研究角色**，不是 Writer：
  · 输入：已确认的选题/角度/任务目标 + 可选的内容材料与评论线索
  · 输出：ExternalFactBlock（结构化、可追溯的事实结论）
  · 绝��自行生成笔记正文，绝不修改已确认的选题

执行模型
--------
局部使用 LangChain 的 `create_agent` 做**真正有限的 ReAct**：
  · Python 控制边界：生成核验目标、校验 claim_id、执行预算与超时
  · Agent 决定边界内的研究动作：先搜什么、读哪页、是否补充检索

三重预算（互不替代）
--------------------
  1. 模型调用次数：ModelCallLimitMiddleware(run_limit=...)
  2. 工具调用次数：ToolCallLimitMiddleware(web_search / web_fetch)
     **外加** Python 侧按 claim_id 分桶计数与归属校验
  3. 全局截止时间：从任务开始计时，所有步骤读剩余时间

证据收集
--------
每次工具成功立即写入 Python 侧 EvidenceCollector（带 claim_id）。
Agent 被 exit_behavior="end" 打断时，用 collector 构造**部分结果**，
状态标 budget_exhausted。**绝不**把 Agent 的结束提示当作研究结论。
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from app.models.external_facts import (
    EXECUTION_STATUS_EXECUTED,
    EXECUTION_STATUS_PENDING,
    FACT_STATUS_CONFLICTING,
    FACT_STATUS_CONTRADICTED,
    FACT_STATUS_PARTIAL,
    FACT_STATUS_SUPPORTED,
    FACT_STATUS_UNVERIFIED,
    ContentFinding,
    ContentResearchDirection,
    ExternalFactBlock,
    ExternalFactItem,
    ExternalSource,
    TASK_STATUS_BUDGET_EXHAUSTED,
    TASK_STATUS_COMPLETED,
    TASK_STATUS_FAILED,
    TASK_STATUS_PARTIAL,
    TASK_STATUS_SKIPPED,
)

PROMPT_PATH = "app/prompts/external_research_prompt.txt"

# ── 预算默认值（实验起始值，非最优承诺）──────────────────────────────
DEFAULT_WEB_SEARCH_LIMIT = 4
DEFAULT_WEB_FETCH_LIMIT = 3
DEFAULT_MODEL_CALL_LIMIT = 8
DEFAULT_TIMEOUT_SEC = 60.0
# 每个核验目标的配额：**1 次常规 + 1 次补充**（补充须换查询角度）。
# 全局上限（4/3）才是真正约束——3 个目标时全局先耗尽，分桶只防单目标独占。
DEFAULT_PER_CLAIM_SEARCH = 2
DEFAULT_PER_CLAIM_FETCH = 2
# 单目标连续抓取失败上限：达上限后不再占用 CONTENT_FIRST 预留（仍可再试，只是失去保护）
FETCH_FAIL_LIMIT = 2

# 阶段 2.2：HARD_STOP 后收束 / fallback 常量（不扩大 search·fetch·model 总上限）
WRAPUP_MIN_REMAINING_SEC = 15.0
FALLBACK_EXCERPT_MAX_CHARS = 400
FALLBACK_MAX_PAGE_EXCERPTS = 3
FALLBACK_MAX_SEARCH_SNIPPETS = 5
FALLBACK_FINDING_MAX_CHARS = 2000
FALLBACK_ITEM_CONCLUSION_MAX_CHARS = 1200
READABLE_MIN_CHARS = 40
READABLE_PRINTABLE_RATIO = 0.85
# page_excerpt 摘录须落在 Collector 正文中；过短子串（如单字/套话）不视为有效绑定
EXCERPT_BODY_MATCH_MIN_CHARS = 24
TAIL_MAX_MESSAGES = 12
TAIL_MAX_BYTES = 24 * 1024
TAIL_CONTENT_MAX = 2000
# research_meta.agent_tail_messages 仅调试用，不得作为 Writer 输入材料。

# ── 触发规则关键词 ─────────────────────────────────────────────────────
# 命中即进入 LLM 确认；纯主观体验类不命中。
TRIGGER_RULES: Tuple[Tuple[str, Tuple[str, ...]], ...] = (
    ("platform_rule", ("平台规则", "官方规则", "官方规定", "官方说明", "帮助中心", "服务协议", "订购方式")),
    ("operation_flow", (
        "操作流程", "操作步骤", "怎么买", "如何购买", "购票流程", "下单流程",
        "设置步骤", "操作路径", "操作方法", "使用方法", "使用步骤", "使用教程",
        "怎么用", "如何用", "怎么设置", "如何设置", "怎么操作", "如何操作",
        "怎么安装", "如何安装", "怎么配置", "如何配置", "怎么开启", "如何开启",
        "怎么开通", "如何开通", "怎么绑定", "如何绑定", "怎么备份", "如何备份",
        "怎么领取", "如何领取", "怎么领", "如何领", "怎么申请", "如何申请",
        "怎么报名", "如何报名", "怎么填写", "如何填写", "怎么退", "如何退",
        "怎么取消", "如何取消", "怎么查", "如何查", "怎么改", "如何改",
        "教程", "攻略", "指南", "教学", "手把手", "步骤",
    )),
    ("price_benefit", (
        "价格", "票价", "多少钱", "费用", "会员权益", "权益", "折扣", "补贴",
        "涨价", "优惠", "券", "神券", "券包", "满减", "折扣券", "免单",
        "免费领", "福利",
    )),
    ("eligibility", (
        "资格", "限购", "实名", "人脸", "证件", "谁能", "限行", "资格限制",
        "要求", "条件", "适用于", "报考条件", "报名条件", "身份要求", "年龄要求",
    )),
    # 政务/流程办理类：备案、报销、结算、办理、申报等。
    # 这类是**强参考**体裁——材料通常只有个人经历叙述，
    # 流程与材料清单必须查官方，否则成稿必然带错。
    ("procedure", (
        "备案", "报销", "结算", "办理", "申报", "流程", "步骤", "材料清单",
        "需要带", "怎么办理", "怎么报销", "怎么申请", "怎么备案", "怎么结算",
        "政策文件", "解读",
    )),
    ("policy_law", ("政策", "法规", "规定", "合规", "监管", "新规")),
    # 时效类：只认「明确指向近期变化」的词。
    # 「今年/本月」单独看太宽（穿搭、攻略也常用）→ 不作为独立信号，
    # 需与「调整/变化/更新/新规」等**变化语义**共现才命中。
    ("time_sensitive", (
        "最新", "近期调整", "近期变化", "已更新", "刚刚更新", "截止日期",
        "政策变化", "规则调整", "规则变化", "涨价通知", "生效", "截止时间",
    )),
)

# 「变化语义」共现词：与时效词同时出现才算真正的时间敏感。
# 注意不要放「最新」——它本身就是时效词，放这里会让共现条件失效。
_TIME_CHANGE_HINTS = (
    "调整", "变化", "更新", "新规", "改了", "改为", "变了", "调整后", "变化后",
    "生效", "截止", "上涨", "下调", "延长", "取消",
)

# 明显属于主观表达、不应触发的信号
SUBJECTIVE_MARKERS = (
    "感受", "心情", "情绪", "喜欢", "审美", "个人风格", "吐槽", "碎碎念",
    "安慰", "共情", "陪伴", "治愈",
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def load_research_prompt() -> str:
    path = Path(PROMPT_PATH)
    if not path.is_file():
        raise RuntimeError(f"缺少外部研究 Prompt：{PROMPT_PATH}")
    return path.read_text(encoding="utf-8")


# 与 _parse_sources / _parse_findings / _parse_items /
# _enforce_supported_evidence_boundary 对齐的【输出契约】文本。
# 供 wrap-up system_prompt 与 finish_research docstring 共用；
# 不是主研究 Prompt 的整份拷贝，也不改变解析器行为。
_FINISH_OUTPUT_CONTRACT = """【finish_research 输出契约 — 必须与解析器一致】
提交 JSON **对象**字符串，形如：
{"items":[...],"content_findings":[...],"research_advice":"可选"}

一、证据唯一入口：sources[]
每条 item / finding 的证据必须放在 sources 数组。解析器**只读** sources，忽略 evidence / quote / source 等替代键。
每条 source 对象字段：
- title（字符串）
- url（字符串）
- site（可选）
- source_type：official|authority|media|community|user|unknown
- published_at（可选）
- relevant_excerpt：与本条断言直接相关的原文摘录
- kind：仅允许 page_excerpt 或 search_snippet（其它值会被当作 search_snippet）

二、kind 与证据等级（勿混淆）
- page_excerpt：仅当你已对该 URL 做过 web_fetch 且拿到可读正文；relevant_excerpt 必须能在 Collector 对应正文中匹配。不满足时解析器会降为 search_snippet。
- search_snippet：仅搜索摘要级线索。
- status/support_status 标 supported 时，解析器要求至少一条**带可读摘录**的 source（摘录须能覆盖本条断言的事实范围）；仅有来源标题/URL 而无可读摘录时不得保留 supported。

三、content_findings[]
每条须含：
- direction_id：必须是当前任务已有的 d*（禁止自造；空 id 不会算作方向已交付）
- direction（可选，原方向文本）
- subject_label：本条独立对象标签（如曲名）；同方向多候选时用来区分
- finding / why_useful / usable_snippet(可空) / usage_hint
- support_status：supported|partial|conflicting|unverified
- sources[]（同上）
- open_questions[] / coverage_note（可选）
同一 direction_id **允许**多条独立 finding（按创作价值与证据边界拆分）；**不**要求每方向固定条数。材料不足时可少交或写 open_questions / research_advice。

四、items[]
每条须含：
- claim_id：必须是当前任务已有的 c*
- claim / status（supported|partial|contradicted|conflicting|unverified）/ conclusion
- sources[]（同上）
- scope / limitations / conflicts（可选）
禁止把 claim 文案改写成与任务无关的新主张清单来「凑覆盖」。

五、禁止
- 用 evidence[{source,type,quote}] 代替 sources
- 把搜索摘要标成 page_excerpt
- 无对应可读摘录依据时自称 supported
- 编造未出现在已收集材料中的事实"""


def finish_output_contract_text() -> str:
    """返回 finish 输出契约原文（供 wrap-up / 测试断言）。"""
    return _FINISH_OUTPUT_CONTRACT


def wrapup_system_prompt() -> str:
    """HARD_STOP 后收束 Agent 的 system prompt：短纪律 + 输出契约。"""
    return (
        "你处于研究收束阶段。禁止 search/fetch。"
        "只能调用 finish_research，基于已收集材料提交诚实的 partial 结果。"
        "不得编造未收集到的事实。\n\n"
        + finish_output_contract_text()
    )


# ── 触发判定 ───────────────────────────────────────────────────────────
def detect_trigger(*texts: str) -> List[str]:
    """纯规则触发：返回命中的规则名列表。

    命中只是**候选**，是否真的需要外部事实，仍由 LLM 确认。
    主观表达类直接不触发。
    """
    blob = " ".join(t for t in texts if t)
    if not blob.strip():
        return []
    if any(m in blob for m in SUBJECTIVE_MARKERS):
        return []
    hits: List[str] = []
    for name, keywords in TRIGGER_RULES:
        if name == "time_sensitive":
            # 时效需要「时效词」与「变化语义」**共现**才算命中。
            # 否则「今年秋冬穿搭怎么选颜色」这类会误伤。
            has_time = any(k in blob for k in keywords)
            has_change = any(h in blob for h in _TIME_CHANGE_HINTS)
            if has_time and has_change:
                hits.append(name)
            continue
        if any(k in blob for k in keywords):
            hits.append(name)
    return hits


# ── 证据收集器 ─────────────────────────────────────────────────────────
@dataclass
class EvidenceCollector:
    """Python 侧证据收集器：工具每次成功立即写入。

    这是「预算耗尽时仍能交付部分证据」的唯一可靠来源。
    执行时间线 events 用于验收「内容优先」是否真正发生。
    """

    cards: List[Dict[str, Any]] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)
    events: List[Dict[str, Any]] = field(default_factory=list)
    # finish_research：list（旧 claim 数组）或 dict（items+content_findings）
    submission: Optional[Any] = None
    # 观测：每次 finish 调用一条（脱敏审计字段）；完整 raw 仅存 finish_raw_by_index
    finish_attempts: List[Dict[str, Any]] = field(default_factory=list)
    finish_raw_by_index: Dict[int, str] = field(default_factory=dict)

    def add(self, card: Dict[str, Any]) -> None:
        self.cards.append(dict(card))

    def add_error(self, msg: str) -> None:
        self.errors.append(msg)

    def add_event(self, kind: str, target_id: str = "", **extra: Any) -> None:
        ev: Dict[str, Any] = {
            "ts": _now_iso(),
            "kind": kind,
            "target_id": target_id or "",
        }
        ev.update(extra)
        self.events.append(ev)

    def has_submission(self) -> bool:
        return self.submission is not None

    def by_claim(self, claim_id: str) -> List[Dict[str, Any]]:
        return [
            c
            for c in self.cards
            if (c.get("claim_id") or c.get("target_id") or "") == claim_id
        ]

    def count(self, kind: str) -> int:
        return sum(1 for c in self.cards if c.get("kind") == kind)


# ── 预算 ───────────────────────────────────────────────────────────────
class BudgetExceeded(Exception):
    """预算耗尽：工具层拒绝继续调用。"""


@dataclass
class ResearchBudget:
    """三层预算：全局截止时间 + 工具全局上限 + 按 target_id（c*/d*）分桶。"""

    timeout_sec: float = DEFAULT_TIMEOUT_SEC
    web_search_limit: int = DEFAULT_WEB_SEARCH_LIMIT
    web_fetch_limit: int = DEFAULT_WEB_FETCH_LIMIT
    per_claim_search: int = DEFAULT_PER_CLAIM_SEARCH
    per_claim_fetch: int = DEFAULT_PER_CLAIM_FETCH

    started_at: float = field(default_factory=time.monotonic)
    search_calls: int = 0
    fetch_calls: int = 0  # 当前占用的可用额度（失败退还后会下降）
    fetch_requests: int = 0  # 实际发起的抓取次数（含失败，退还不减）
    fetch_successes: int = 0  # 可读正文成功次数
    fetch_failures: Dict[str, int] = field(default_factory=dict)  # 按 target 累计失败
    per_claim: Dict[str, Dict[str, int]] = field(default_factory=dict)
    # 兼容旧字段名；与 valid_target_ids 同步
    valid_claim_ids: Tuple[str, ...] = ()
    valid_target_ids: Tuple[str, ...] = ()
    # 内容优先：这些 high d* 在预算紧张时优先保留 search 配额
    priority_direction_ids: Tuple[str, ...] = ()
    # wrap-up 期间冻结采集：search/fetch 一律拒绝，仅允许 finish_research
    gathering_frozen: bool = False

    def __post_init__(self) -> None:
        if self.valid_target_ids and not self.valid_claim_ids:
            self.valid_claim_ids = self.valid_target_ids
        elif self.valid_claim_ids and not self.valid_target_ids:
            self.valid_target_ids = self.valid_claim_ids
        if not isinstance(self.fetch_failures, dict):
            self.fetch_failures = {}

    # ── 时间 ──
    def remaining_sec(self) -> float:
        return max(0.0, self.timeout_sec - (time.monotonic() - self.started_at))

    def elapsed_ms(self) -> int:
        return int((time.monotonic() - self.started_at) * 1000)

    def expired(self) -> bool:
        return self.remaining_sec() <= 0.0

    # ── target 归属 ──
    def _bucket(self, target_id: str) -> Dict[str, int]:
        return self.per_claim.setdefault(target_id, {"search": 0, "fetch": 0})

    def _validate_target(self, target_id: str) -> None:
        if not target_id:
            raise BudgetExceeded("target_id (or claim_id) is required")
        valid = self.valid_target_ids or self.valid_claim_ids
        if valid and target_id not in valid:
            raise BudgetExceeded(
                f"unknown target_id '{target_id}'; valid={list(valid)}"
            )

    def directions_needing_fetch_reserve(self) -> List[str]:
        """仍需 CONTENT_FIRST fetch 预留的高优 d*：已 search、当前无占用 fetch、未达失败上限。"""
        return [
            d
            for d in self.priority_direction_ids
            if self.per_claim.get(d, {}).get("search", 0) >= 1
            and self.per_claim.get(d, {}).get("fetch", 0) < 1
            and int(self.fetch_failures.get(d, 0)) < FETCH_FAIL_LIMIT
        ]

    def _content_first_gate(self, target_id: str, tool: str) -> None:
        """内容优先闸门。

        - search：保险丝——有 high d* 尚未 search 且剩余配额不够时，拒 c*
        - fetch：无条件预留——只要存在 need_fetch，非 need_fetch 内的 target 一律拒绝
          （d* 自身短路；达 FETCH_FAIL_LIMIT 的方向不再占用预留）
        """
        if not self.priority_direction_ids:
            return
        if target_id.startswith("d"):
            return
        if tool == "search":
            unmet = [
                d
                for d in self.priority_direction_ids
                if self.per_claim.get(d, {}).get("search", 0) < 1
            ]
            if not unmet:
                return
            remaining = self.web_search_limit - self.search_calls
            if remaining <= len(unmet):
                raise BudgetExceeded(
                    f"CONTENT_FIRST: prioritize direction(s) {unmet} before "
                    f"claim '{target_id}'. Do a d* web_search first."
                )
        elif tool == "fetch":
            need_fetch = self.directions_needing_fetch_reserve()
            if need_fetch and target_id not in need_fetch:
                raise BudgetExceeded(
                    f"CONTENT_FIRST_RESERVED: reserve fetch for direction(s) "
                    f"{need_fetch}; target '{target_id}' blocked."
                )

    def freeze_gathering(self) -> None:
        """禁止继续 search/fetch（wrap-up 收束专用）。"""
        self.gathering_frozen = True

    # ── 工具配额 ──
    def consume_search(self, claim_id: str) -> None:
        self._validate_target(claim_id)
        if self.gathering_frozen:
            raise BudgetExceeded(
                "HARD_STOP: gathering frozen for wrap-up; call finish_research only."
            )
        self._content_first_gate(claim_id, "search")
        if self.expired():
            raise BudgetExceeded("global deadline exceeded")
        if self.search_calls >= self.web_search_limit:
            raise BudgetExceeded(
                f"HARD_STOP: web_search budget exhausted (limit={self.web_search_limit}). "
                "Do NOT search again. Report what you already have."
            )
        bucket = self._bucket(claim_id)
        if bucket["search"] >= self.per_claim_search:
            raise BudgetExceeded(
                f"HARD_STOP: per-target search quota exhausted for '{claim_id}' "
                f"(limit={self.per_claim_search}). Use a different query angle or stop."
            )
        bucket["search"] += 1
        self.search_calls += 1

    def consume_fetch(self, claim_id: str) -> None:
        self._validate_target(claim_id)
        if self.gathering_frozen:
            raise BudgetExceeded(
                "HARD_STOP: gathering frozen for wrap-up; call finish_research only."
            )
        self._content_first_gate(claim_id, "fetch")
        if self.expired():
            raise BudgetExceeded("global deadline exceeded")
        # 请求累计上限：退还可用额度后仍不可无限重试（M12-7）
        if self.fetch_requests >= self.web_fetch_limit:
            raise BudgetExceeded(
                f"HARD_STOP: web_fetch request budget exhausted "
                f"(limit={self.web_fetch_limit}). "
                "Do NOT fetch more pages. Report what you already have."
            )
        if self.fetch_calls >= self.web_fetch_limit:
            raise BudgetExceeded(
                f"HARD_STOP: web_fetch budget exhausted (limit={self.web_fetch_limit}). "
                "Do NOT fetch more pages. Report what you already have."
            )
        bucket = self._bucket(claim_id)
        if bucket["fetch"] >= self.per_claim_fetch:
            raise BudgetExceeded(
                f"HARD_STOP: per-target fetch quota exhausted for '{claim_id}' "
                f"(limit={self.per_claim_fetch}). Stop and report current evidence."
            )
        bucket["fetch"] += 1
        self.fetch_calls += 1
        self.fetch_requests += 1

    def refund_fetch(self, claim_id: str) -> None:
        """网络/HTTP/不可读失败后退还可用额度；不减 fetch_requests。"""
        bucket = self.per_claim.get(claim_id)
        if bucket is not None and int(bucket.get("fetch", 0)) > 0:
            bucket["fetch"] -= 1
        if self.fetch_calls > 0:
            self.fetch_calls -= 1

    def record_fetch_failure(self, claim_id: str) -> int:
        """累计单目标失败次数；返回更新后的失败计数。"""
        n = int(self.fetch_failures.get(claim_id, 0)) + 1
        self.fetch_failures[claim_id] = n
        return n

    def record_fetch_success(self) -> None:
        self.fetch_successes += 1

    def snapshot(self) -> Dict[str, Any]:
        return {
            "timeout_sec": self.timeout_sec,
            "elapsed_ms": self.elapsed_ms(),
            "remaining_ms": int(self.remaining_sec() * 1000),
            "web_search_limit": self.web_search_limit,
            "web_search_used": self.search_calls,
            "web_fetch_limit": self.web_fetch_limit,
            "web_fetch_used": self.fetch_calls,
            "fetch_calls": self.fetch_calls,
            "fetch_requests": self.fetch_requests,
            "fetch_successes": self.fetch_successes,
            "fetch_failures": dict(self.fetch_failures),
            "per_claim": {k: dict(v) for k, v in self.per_claim.items()},
            "per_target": {k: dict(v) for k, v in self.per_claim.items()},
            "priority_direction_ids": list(self.priority_direction_ids),
            "expired": self.expired(),
            "gathering_frozen": self.gathering_frozen,
        }


def _resolve_target_id(target_id: str = "", claim_id: str = "") -> str:
    return (target_id or claim_id or "").strip()


# ── 阶段 2.2：共享模型调用账本 / 材料语义 / 调试尾部 ──────────────────
@dataclass
class SharedModelCallLedger:
    """跨 primary / wrap-up 的**模型调用尝试**预算账本（权威）。

    语义：统计 LangChain AgentMiddleware `before_model` 放行的调用尝试次数
    （在模型请求发出前记账）。与 AIMessage 条数分离；**不**声称覆盖
    模型客户端内部的不可观测重试（HTTP retry 等）。
    """

    limit: int
    used: int = 0
    reliable: bool = True
    # 观测边界说明，写入 research_meta
    semantics: str = "langchain_before_model_attempts"

    @property
    def remaining(self) -> int:
        return max(0, int(self.limit) - int(self.used))

    def record_attempt(self) -> None:
        self.used = int(self.used) + 1


class SharedModelCallLedgerExceeded(Exception):
    """共享账本触顶：拒绝再发起模型调用。"""


def _build_shared_ledger_middleware(ledger: SharedModelCallLedger) -> Any:
    """挂到 create_agent：before 检查并记账尝试；after 不再加计（防漏计异常路径）。"""
    from langchain.agents.middleware.types import AgentMiddleware

    class _SharedLedgerMiddleware(AgentMiddleware):
        def before_model(self, state: Any, runtime: Any) -> Any:
            if ledger.used >= ledger.limit:
                raise SharedModelCallLedgerExceeded(
                    f"shared model call limit exceeded ({ledger.used}/{ledger.limit})"
                )
            # 在模型调用进入执行前记账，避免调用已发起但 after_model 未跑导致低估
            ledger.record_attempt()
            return None

        async def abefore_model(self, state: Any, runtime: Any) -> Any:
            return self.before_model(state, runtime)

        def after_model(self, state: Any, runtime: Any) -> Any:
            return None

        async def aafter_model(self, state: Any, runtime: Any) -> Any:
            return None

    return _SharedLedgerMiddleware()


def _card_kind(card: Dict[str, Any]) -> str:
    kind = str(card.get("kind") or "search_snippet").strip()
    return kind if kind in ("page_excerpt", "search_snippet") else "search_snippet"


def _card_excerpt_text(card: Dict[str, Any]) -> str:
    return str(card.get("snippet") or card.get("relevant_excerpt") or "")


def _is_readable_text(text: str) -> bool:
    t = (text or "").strip()
    if len(t) < READABLE_MIN_CHARS:
        return False
    printable = sum(1 for ch in t if ch.isprintable() or ch in "\n\r\t")
    return (printable / max(len(t), 1)) >= READABLE_PRINTABLE_RATIO


def _is_discovered_source_card(card: Dict[str, Any]) -> bool:
    """已发现来源：有标题或 URL 元数据（不等于已读正文）。"""
    if not isinstance(card, dict):
        return False
    if _card_kind(card) not in ("search_snippet", "page_excerpt"):
        return False
    return bool(
        str(card.get("title") or "").strip() or str(card.get("url") or "").strip()
    )


def _is_readable_page_card(card: Dict[str, Any]) -> bool:
    return _card_kind(card) == "page_excerpt" and _is_readable_text(
        _card_excerpt_text(card)
    )


def _is_valid_collection_card(card: Dict[str, Any]) -> bool:
    """有效收集材料（用于方向/claim「是否采到东西」）。

    - search_snippet：须有 title/url，且 snippet 非空（纯空壳元数据不算）
    - page_excerpt：须通过可读性过滤（空正文/二进制垃圾不算）
    """
    if not isinstance(card, dict):
        return False
    kind = _card_kind(card)
    if kind == "search_snippet":
        if not (
            str(card.get("title") or "").strip() or str(card.get("url") or "").strip()
        ):
            return False
        return bool(_card_excerpt_text(card).strip())
    if kind == "page_excerpt":
        return _is_readable_page_card(card)
    return False


def has_discovered_source(cards: Sequence[Dict[str, Any]]) -> bool:
    return any(_is_discovered_source_card(c) for c in cards)


def has_collected_material(cards: Sequence[Dict[str, Any]]) -> bool:
    """已取得有效收集材料（线索文本或可读正文）；不是「研究完成」。"""
    return any(_is_valid_collection_card(c) for c in cards)


def has_readable_evidence(cards: Sequence[Dict[str, Any]]) -> bool:
    """已取得可读正文证据。"""
    return any(_is_readable_page_card(c) for c in cards)


def _saw_hard_stop_or_tool_quota(
    budget: ResearchBudget, collector: EvidenceCollector
) -> bool:
    if budget.search_calls >= budget.web_search_limit:
        return True
    if budget.fetch_calls >= budget.web_fetch_limit:
        return True
    for ev in collector.events:
        reason = str(ev.get("reason") or "")
        if "HARD_STOP" in reason:
            return True
    for err in collector.errors:
        if "HARD_STOP" in str(err):
            return True
    return False


def decide_wrapup(
    *,
    budget: ResearchBudget,
    collector: EvidenceCollector,
    ledger: SharedModelCallLedger,
    agent_error: str,
) -> str:
    """返回 'proceed' 或 skipped_* / 不可 wrap-up 原因。"""
    if collector.has_submission():
        return "skipped_already_submitted"
    err = agent_error or ""
    if "ModelCallLimit" in err or "SharedModelCallLedgerExceeded" in err:
        return "skipped_primary_limit"
    if budget.expired():
        return "skipped_expired"
    if budget.remaining_sec() < WRAPUP_MIN_REMAINING_SEC:
        return "skipped_insufficient_time"
    if not ledger.reliable:
        return "skipped_budget_unknown"
    if ledger.remaining < 1:
        return "skipped_no_remaining"
    if not _saw_hard_stop_or_tool_quota(budget, collector):
        return "skipped_no_hard_stop"
    return "proceed"


_SENSITIVE_QUERY_KEYS = {
    "sig",
    "signature",
    "access_token",
    "token",
    "key",
    "api_key",
    "apikey",
    "auth",
    "authorization",
    "cookie",
}
_SENSITIVE_FIELD_RE = re.compile(
    r"(?i)(authorization|cookie|token|api[_-]?key|access[_-]?token)\s*[:=]\s*\S+"
)


def _redact_url(url: str) -> str:
    from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

    raw = str(url or "")
    if not raw:
        return raw
    try:
        parts = urlsplit(raw)
        q = []
        for k, v in parse_qsl(parts.query, keep_blank_values=True):
            if k.lower() in _SENSITIVE_QUERY_KEYS:
                q.append((k, "***"))
            else:
                q.append((k, v))
        return urlunsplit(
            (parts.scheme, parts.netloc, parts.path, urlencode(q), parts.fragment)
        )
    except Exception:
        return raw


def _redact_text(text: str) -> str:
    t = _SENSITIVE_FIELD_RE.sub(r"\1=***", str(text or ""))
    # 粗粒度再扫 URL
    def _url_sub(m: re.Match[str]) -> str:
        return _redact_url(m.group(0))

    return re.sub(r"https?://[^\s\"'<>]+", _url_sub, t)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(str(text or "").encode("utf-8")).hexdigest()


_SENSITIVE_JSON_KEYS = frozenset(
    k.lower() for k in _SENSITIVE_QUERY_KEYS
) | frozenset({"password", "secret", "passwd"})


def _redact_json_structure(
    obj: Any, path: str, redacted_paths: List[str]
) -> Any:
    """递归脱敏 JSON 值，保留全部键与数组长度/元素个数。"""
    if isinstance(obj, dict):
        out: Dict[str, Any] = {}
        for k, v in obj.items():
            p = f"{path}.{k}" if path else str(k)
            if str(k).lower() in _SENSITIVE_JSON_KEYS:
                out[k] = "***"
                redacted_paths.append(p)
            else:
                out[k] = _redact_json_structure(v, p, redacted_paths)
        return out
    if isinstance(obj, list):
        return [
            _redact_json_structure(v, f"{path}[{i}]", redacted_paths)
            for i, v in enumerate(obj)
        ]
    if isinstance(obj, str):
        new_v = _redact_text(obj)
        if new_v != obj:
            redacted_paths.append(path or "$")
        return new_v
    return obj


def _build_finish_results_audit_copy(results_json: str) -> Tuple[str, str, List[str]]:
    """返回 (redacted_text, redaction_status, redacted_paths)。

    合法 JSON：loads → 递归脱敏值 → dumps（不截断）。
    非法 JSON：整串文本脱敏；不要求仍为合法 JSON。
    """
    raw = str(results_json if results_json is not None else "")
    try:
        parsed = json.loads(raw)
    except Exception:
        return _redact_text(raw), "text_only", []
    if not isinstance(parsed, (dict, list)):
        return _redact_text(raw), "text_only", []
    paths: List[str] = []
    try:
        redacted_obj = _redact_json_structure(parsed, "", paths)
        return json.dumps(redacted_obj, ensure_ascii=False), "ok", paths
    except Exception:
        return _redact_text(raw), "failed", list(paths)


def _append_finish_attempt(
    collector: EvidenceCollector,
    results_json: str,
    *,
    status: str,
    accepted: bool,
    error: str = "",
) -> Dict[str, Any]:
    """在 finish_research 入参层记账：先算原文指纹，再生成脱敏审计副本。"""
    raw = results_json if isinstance(results_json, str) else str(results_json)
    idx = len(collector.finish_attempts)
    redacted, redaction_status, paths = _build_finish_results_audit_copy(raw)
    attempt: Dict[str, Any] = {
        "attempt_index": idx,
        "ts": _now_iso(),
        "status": status,
        "accepted": bool(accepted),
        "error": (error or "")[:500],
        "raw_captured": True,
        "raw_persisted": False,
        "redacted_audit_copy_attached": False,
        "redacted_audit_copy_persisted": False,
        "raw_capture_kind": "tool_arg_string",
        "raw_char_len": len(raw),
        "raw_sha256": _sha256_text(raw),
        "results_json_redacted": redacted,
        "redaction_status": redaction_status,
        "redacted_paths": paths[:200],
    }
    collector.finish_attempts.append(attempt)
    collector.finish_raw_by_index[idx] = raw
    return attempt


def _build_finish_parsed_summary(
    *,
    attempt_index: Optional[int],
    items: List[ExternalFactItem],
    findings: List[ContentFinding],
    research_advice: str,
) -> Dict[str, Any]:
    return {
        "attempt_index": attempt_index,
        "items": [
            {
                "claim_id": i.claim_id,
                "status": i.status,
                "source_count": len(i.sources or []),
                "source_kinds": [s.kind for s in (i.sources or [])],
            }
            for i in items
        ],
        "findings": [
            {
                "direction_id": f.direction_id,
                "subject_label": f.subject_label,
                "support_status": f.support_status,
                "source_count": len(f.sources or []),
                "coverage_note": f.coverage_note,
            }
            for f in findings
        ],
        "research_advice_present": bool((research_advice or "").strip()),
    }


def _mount_finish_observability(
    meta: Dict[str, Any],
    collector: EvidenceCollector,
    *,
    parsed_summary: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """将观测挂载到 research_meta（attached≠persisted）。"""
    attempts_out: List[Dict[str, Any]] = []
    accepted_idx: Optional[int] = None
    for a in collector.finish_attempts:
        out = dict(a)
        out["redacted_audit_copy_attached"] = True
        out["redacted_audit_copy_persisted"] = False
        out["raw_persisted"] = False
        attempts_out.append(out)
        if out.get("accepted") and accepted_idx is None:
            accepted_idx = int(out.get("attempt_index") or 0)
    obs: Dict[str, Any] = {
        "schema": "finish_obs_v1",
        "raw_capture_kind": "tool_arg_string",
        "raw_persisted": False,
        "redacted_audit_copy_attached": bool(attempts_out),
        "redacted_audit_copy_persisted": False,
        "attempts": attempts_out,
        "accepted_attempt_index": accepted_idx,
        "finish_parsed_summary": parsed_summary,
        "notes": [
            "results_json_redacted is a redacted audit copy, NOT the model raw submission",
            "attached_to_research_meta != persisted_to_disk",
            "Writer must not consume finish_observability",
        ],
    }
    meta["finish_observability"] = obs
    return obs


def _truncate_str(text: str, limit: int) -> str:
    t = str(text or "")
    if len(t) <= limit:
        return t
    return t[: max(0, limit - 1)] + "…"


def _estimate_aimessage_count(agent_result: Any) -> Tuple[int, bool]:
    """观测用 AIMessage 计数；不可靠时 reliable=False。"""
    if agent_result is None:
        return 0, False
    messages = None
    if isinstance(agent_result, dict):
        messages = agent_result.get("messages")
    if messages is None:
        return 0, False
    n = 0
    for m in messages:
        name = type(m).__name__
        role = getattr(m, "type", None) or getattr(m, "role", None)
        if name == "AIMessage" or role in ("ai", "assistant"):
            n += 1
    return n, True


def _serialize_tail_messages(agent_result: Any) -> Tuple[Optional[List[Dict[str, Any]]], str]:
    """返回 (tail_or_none, status)。不可用时不为 []。"""
    if agent_result is None:
        return None, "messages_unavailable"
    messages = None
    if isinstance(agent_result, dict):
        messages = agent_result.get("messages")
    if not isinstance(messages, list) or not messages:
        return None, "messages_unavailable"

    tail_src = messages[-TAIL_MAX_MESSAGES:]
    out: List[Dict[str, Any]] = []
    total = 0
    truncated = False
    for m in tail_src:
        role = getattr(m, "type", None) or getattr(m, "role", None) or type(m).__name__
        content = getattr(m, "content", "")
        if not isinstance(content, str):
            try:
                content = json.dumps(content, ensure_ascii=False)[:TAIL_CONTENT_MAX]
            except Exception:
                content = str(content)[:TAIL_CONTENT_MAX]
        content = _redact_text(_truncate_str(content, TAIL_CONTENT_MAX))
        entry: Dict[str, Any] = {"role": str(role), "content": content}
        tool_calls = getattr(m, "tool_calls", None)
        if tool_calls:
            slim_calls = []
            for tc in tool_calls[:5]:
                if isinstance(tc, dict):
                    name = tc.get("name") or tc.get("tool")
                    args = tc.get("args") or tc.get("arguments") or {}
                else:
                    name = getattr(tc, "name", None)
                    args = getattr(tc, "args", {}) or {}
                arg_s = _redact_text(_truncate_str(json.dumps(args, ensure_ascii=False), 400))
                slim_calls.append({"name": name, "args_preview": arg_s})
            entry["tool_calls"] = slim_calls
        raw = json.dumps(entry, ensure_ascii=False)
        if total + len(raw.encode("utf-8")) > TAIL_MAX_BYTES:
            truncated = True
            break
        out.append(entry)
        total += len(raw.encode("utf-8"))
    if not out:
        return None, "messages_unavailable"
    return out, ("truncated" if truncated or len(messages) > TAIL_MAX_MESSAGES else "ok")


def _sources_from_cards(cards: Sequence[Dict[str, Any]]) -> List[ExternalSource]:
    sources: List[ExternalSource] = []
    for card in cards:
        if not _is_valid_collection_card(card):
            continue
        excerpt = _card_excerpt_text(card)
        if _card_kind(card) == "page_excerpt" and not _is_readable_text(excerpt):
            # 保留来源元数据，摘录清空，避免二进制垃圾进入 FactBlock
            excerpt = ""
        sources.append(
            ExternalSource(
                title=str(card.get("title") or ""),
                url=_redact_url(str(card.get("url") or "")),
                site=str(card.get("site") or ""),
                source_type=str(card.get("source_type") or "unknown"),
                checked_at=_now_iso(),
                relevant_excerpt=_truncate_str(excerpt, FALLBACK_EXCERPT_MAX_CHARS),
                kind=_card_kind(card),
            )
        )
    return sources


def _format_fallback_finding_text(
    cards: Sequence[Dict[str, Any]],
) -> Tuple[str, str, List[str]]:
    """返回 (finding_text, support_status, open_questions)。无 LLM。"""
    readable = [c for c in cards if _is_readable_page_card(c)][:FALLBACK_MAX_PAGE_EXCERPTS]
    snippets = [
        c for c in cards if _is_valid_collection_card(c) and _card_kind(c) == "search_snippet"
    ][:FALLBACK_MAX_SEARCH_SNIPPETS]
    unreadable_pages = [
        c
        for c in cards
        if _card_kind(c) == "page_excerpt" and not _is_readable_text(_card_excerpt_text(c))
    ]
    open_q: List[str] = ["内容价值与证据对应关系未经 Agent 结构化提交（collector_fallback）"]
    lines: List[str] = [
        "[collector_fallback] 以下为已收集材料的公开来源摘录，未经模型逐条核验整理。"
    ]
    # 搜索摘要也是公开来源片段，可作为「有出处的线索」呈现。
    snippet_excerpts = [
        c for c in snippets if _is_readable_text(_card_excerpt_text(c))
    ][:FALLBACK_MAX_SEARCH_SNIPPETS]
    if snippet_excerpts:
        lines.append(f"已取得公开来源摘要 {len(snippet_excerpts)} 条：")
        for c in snippet_excerpts:
            title = str(c.get("title") or "").strip() or "(无标题)"
            url = _redact_url(str(c.get("url") or ""))
            excerpt = _truncate_str(
                _card_excerpt_text(c).strip(), FALLBACK_EXCERPT_MAX_CHARS
            )
            lines.append(f"- {title} | {url}")
            lines.append(f"  摘录：「{excerpt}」")
    if readable:
        lines.append(f"已取得可读正文来源 {len(readable)} 个：")
        for c in readable:
            title = str(c.get("title") or "").strip() or "(无标题)"
            url = _redact_url(str(c.get("url") or ""))
            excerpt = _truncate_str(_card_excerpt_text(c).strip(), FALLBACK_EXCERPT_MAX_CHARS)
            lines.append(f"- {title} | {url}")
            lines.append(f"  摘录：「{excerpt}」")
        status = FACT_STATUS_PARTIAL
    else:
        status = FACT_STATUS_UNVERIFIED
        if not snippets and not unreadable_pages:
            return (
                "预算内未取得该方向的公开材料。",
                FACT_STATUS_UNVERIFIED,
                ["该方向尚未取得可追溯来源"],
            )
        lines.append("未取得可读正文；下列搜索线索不得视为已核实事实。")

    if snippets:
        titles = []
        for c in snippets:
            t = str(c.get("title") or "").strip() or _redact_url(str(c.get("url") or ""))
            titles.append(t)
        lines.append("搜索线索：" + "；".join(titles))
    if unreadable_pages:
        open_q.append(
            f"{len(unreadable_pages)} 个 page_excerpt 不可读（已排除出正文证据）"
        )
    text = "\n".join(lines)
    return _truncate_str(text, FALLBACK_FINDING_MAX_CHARS), status, open_q


def _format_fallback_claim_conclusion(cards: Sequence[Dict[str, Any]]) -> Tuple[str, str, List[str]]:
    """Claim 侧结论：不套用 ContentFinding 模板；最高 partial，永不 supported。"""
    readable = [c for c in cards if _is_readable_page_card(c)][:FALLBACK_MAX_PAGE_EXCERPTS]
    snippets = [
        c for c in cards if _is_valid_collection_card(c) and _card_kind(c) == "search_snippet"
    ][:FALLBACK_MAX_SEARCH_SNIPPETS]
    limitations = ["collector_fallback：研究在结论整理阶段中断，来源与主张未经逐条核验"]
    if readable:
        bits = []
        for c in readable:
            title = str(c.get("title") or "").strip() or "(无标题)"
            url = _redact_url(str(c.get("url") or ""))
            excerpt = _truncate_str(_card_excerpt_text(c).strip(), FALLBACK_EXCERPT_MAX_CHARS)
            bits.append(f"{title} ({url}) 摘录：「{excerpt}」")
        conclusion = (
            "已取得可读正文来源，但仍不足以完成对该主张的逐条核验（非 supported）。"
            + " ".join(bits)
        )
        return (
            _truncate_str(conclusion, FALLBACK_ITEM_CONCLUSION_MAX_CHARS),
            FACT_STATUS_PARTIAL,
            limitations,
        )
    if snippets:
        titles = [
            str(c.get("title") or "").strip() or _redact_url(str(c.get("url") or ""))
            for c in snippets
        ]
        conclusion = (
            "仅收集到搜索线索、无可读正文，不能视为已核验："
            + "；".join(titles)
        )
        return (
            _truncate_str(conclusion, FALLBACK_ITEM_CONCLUSION_MAX_CHARS),
            FACT_STATUS_UNVERIFIED,
            limitations,
        )
    return (
        "预算内未取得该主张的公开依据（不等于事实为假）。",
        FACT_STATUS_UNVERIFIED,
        limitations,
    )


def _direction_execution_map(
    directions: Sequence[Dict[str, str]], collector: EvidenceCollector
) -> Dict[str, str]:
    """executed = 尝试过（含 failed/rejected），不代表成功采集。"""
    attempted_kinds = {
        "search",
        "fetch",
        "search_failed",
        "fetch_failed",
        "search_rejected",
        "fetch_rejected",
    }
    out: Dict[str, str] = {}
    for d in directions:
        did = d.get("direction_id") or ""
        hit = any(
            (ev.get("target_id") or "") == did
            and (ev.get("kind") or "") in attempted_kinds
            for ev in collector.events
        )
        out[did] = EXECUTION_STATUS_EXECUTED if hit else EXECUTION_STATUS_PENDING
    return out


def _collector_digest_for_wrapup(collector: EvidenceCollector, limit: int = 3500) -> str:
    """Wrap-up 材料摘要。target_id 仅为方向/claim 锚点，不代表已通过证据校验。"""
    lines: List[str] = []
    for card in collector.cards[:20]:
        if not _is_valid_collection_card(card):
            continue
        kind = _card_kind(card)
        # 与 by_claim 一致：工具层常写 target_id，web client 常写 claim_id
        tid = str(card.get("target_id") or card.get("claim_id") or "?").strip() or "?"
        title = str(card.get("title") or "")[:80]
        url = _redact_url(str(card.get("url") or ""))
        head = f"- [target={tid}|{kind}] {title} | {url}"
        if kind == "page_excerpt" and _is_readable_page_card(card):
            ex = _truncate_str(_card_excerpt_text(card).strip(), 180)
            lines.append(f"{head}\n  {ex}")
        else:
            lines.append(head)
    blob = "\n".join(lines) if lines else "（collector 无可读卡片摘要）"
    return _truncate_str(blob, limit)


# ── 工具封装（LangChain @tool）────────────────────────────────────────
def _build_tools(
    budget: ResearchBudget,
    collector: EvidenceCollector,
    *,
    finish_only: bool = False,
) -> List[Any]:
    """把 web client 包成 LangChain 工具，并挂上预算与证据收集。

    每次调用：
      1. 校验 target_id（兼容 claim_id）属于当前任务的 c*/d*
      2. 扣减预算（全局 + 按 target 分桶 + 内容优先闸门）
      3. 成功后**立即**写入 collector，并记执行时间线

    finish_only=True 时仅暴露 finish_research（wrap-up 收束）。
    """
    from langchain_core.tools import tool

    from app.services.external_web_client import (
        slim_evidence_payload,
        web_fetch as _web_fetch,
        web_search as _web_search,
    )

    @tool
    def web_search(
        query: str,
        target_id: str = "",
        claim_id: str = "",
        include_domains: Optional[str] = None,
        max_results: int = 5,
    ) -> str:
        """搜索网页，返回精简证据卡列表。

        Args:
            query: 搜索查询词（不要与之前完全同义重复）。
            target_id: 当前目标 id（d* 或 c*），必须来自给定列表。
            claim_id: 兼容旧参数名；与 target_id 二选一。
            include_domains: 可选，逗号分隔的域名白名单。
            max_results: 返回条数，默认 5。
        """
        tid = _resolve_target_id(target_id, claim_id)
        try:
            budget.consume_search(tid)
        except BudgetExceeded as e:
            collector.add_error(f"web_search rejected: {e}")
            collector.add_event("search_rejected", tid, reason=str(e), query=query)
            return f"HARD_STOP: {e}"
        domains = None
        if include_domains:
            domains = [d.strip() for d in include_domains.split(",") if d.strip()]
        try:
            payload = _web_search(
                query,
                max_results=max_results,
                include_domains=domains,
                claim_id=tid,
            )
        except Exception as e:
            collector.add_error(f"web_search failed: {type(e).__name__}: {e}")
            collector.add_event("search_failed", tid, query=query, error=str(e))
            return f"web_search failed: {e}"
        cards = payload.get("cards") or []
        for card in cards:
            if isinstance(card, dict) and not card.get("target_id"):
                card["target_id"] = tid
            collector.add(card)
        collector.add_event(
            "search",
            tid,
            query=query,
            result_count=len(cards),
            urls=[str(c.get("url") or "") for c in cards[:5] if isinstance(c, dict)],
        )
        return json.dumps(
            slim_evidence_payload(cards, query=query),
            ensure_ascii=False,
        )

    @tool
    def web_fetch(
        url: str,
        target_id: str = "",
        claim_id: str = "",
    ) -> str:
        """抓取单个网页正文，返回一张证据卡。

        仅在 web_search 之后使用；只抓搜索结果里出现的具体内容页。
        若返回 ok=false，说明该页无可读正文（多为 JS 渲染），应换一个 URL 再试。

        Args:
            url: 要抓取的网页地址（必须来自搜索结果）。
            target_id: 当前目标 id（d* 或 c*）。
            claim_id: 兼容旧参数名。
        """
        tid = _resolve_target_id(target_id, claim_id)
        try:
            budget.consume_fetch(tid)
        except BudgetExceeded as e:
            collector.add_error(f"web_fetch rejected: {e}")
            collector.add_event("fetch_rejected", tid, reason=str(e), url=url)
            return f"HARD_STOP: {e}"

        def _fail_fetch(reason: str, *, event: str, extra: Optional[Dict[str, Any]] = None) -> str:
            budget.refund_fetch(tid)
            fails = budget.record_fetch_failure(tid)
            if fails >= FETCH_FAIL_LIMIT:
                collector.add_error(
                    f"web_fetch fail limit reached for {tid} "
                    f"(failures={fails}); CONTENT_FIRST reserve released"
                )
                collector.add_event(
                    "fetch_reserve_released",
                    tid,
                    failures=fails,
                    fail_limit=FETCH_FAIL_LIMIT,
                    reason=reason,
                )
            payload_extra = dict(extra or {})
            collector.add_event(event, tid, url=url, reason=reason, failures=fails, **payload_extra)
            return json.dumps(
                {
                    "ok": False,
                    "url": url,
                    "reason": reason,
                    "hint": "该页无可读正文，换一个具体内容页 URL 再试；不要用记忆补内容。",
                },
                ensure_ascii=False,
            )

        try:
            payload = _web_fetch(url, claim_id=tid)
        except Exception as e:
            budget.refund_fetch(tid)
            fails = budget.record_fetch_failure(tid)
            if fails >= FETCH_FAIL_LIMIT:
                collector.add_error(
                    f"web_fetch fail limit reached for {tid} "
                    f"(failures={fails}); CONTENT_FIRST reserve released"
                )
                collector.add_event(
                    "fetch_reserve_released",
                    tid,
                    failures=fails,
                    fail_limit=FETCH_FAIL_LIMIT,
                    reason=f"{type(e).__name__}: {e}",
                )
            collector.add_error(f"web_fetch failed: {type(e).__name__}: {e}")
            collector.add_event(
                "fetch_failed", tid, url=url, error=str(e), failures=fails
            )
            return f"web_fetch failed: {e}"
        if not payload.get("ok"):
            return _fail_fetch(
                str(payload.get("empty_reason") or "empty"),
                event="fetch_empty",
            )
        cards = list(payload.get("cards") or [])
        for card in cards:
            if isinstance(card, dict) and not card.get("target_id"):
                card["target_id"] = tid
        readable_cards = [c for c in cards if isinstance(c, dict) and _is_readable_page_card(c)]
        if not readable_cards:
            return _fail_fetch("unreadable_body", event="fetch_unreadable")
        for card in readable_cards:
            collector.add(card)
        budget.record_fetch_success()
        collector.add_event(
            "fetch",
            tid,
            url=payload.get("final_url") or url,
            ok=True,
        )
        return json.dumps(
            {
                "ok": True,
                "url": payload.get("final_url") or url,
                "card": readable_cards[0],
            },
            ensure_ascii=False,
        )

    @tool
    def finish_research(results_json: str) -> str:
        """提交最终研究结果。**研究结束时必须调用一次。**

        Args:
            results_json: JSON 对象字符串（推荐）或旧式 claim 数组。
              对象形如：
              {"items":[{...}],"content_findings":[{...}],"research_advice":"可选"}

              【证据唯一入口】每条 item/finding 使用 sources[]；字段为
              title, url, site?, source_type, published_at?, relevant_excerpt, kind。
              kind 仅 page_excerpt|search_snippet。解析器忽略 evidence/quote/source。

              【findings】须含当前任务已有 direction_id（d*）、finding、support_status、
              sources[]；同 direction_id 允许多条独立 finding（非固定条数）。
              空 direction_id 不会算作该方向已交付。

              【items】须含当前任务已有 claim_id（c*）、status、conclusion、sources[]。

              【降级】缺 sources → 来源为空。自称 supported 但无 Collector 可读
              page_excerpt 支撑时，现有逻辑会降为 unverified（本工具不做额外校验）。

              旧式数组：[{"claim_id":"c1",...}, ...] 仍可解析。
        """
        # 入参层先捕获完整字符串（观测）；再分支。不改变对模型返回文案语义。
        raw_arg = (
            results_json if isinstance(results_json, str) else str(results_json)
        )
        if collector.has_submission():
            _append_finish_attempt(
                collector,
                raw_arg,
                status="duplicate_ignored",
                accepted=False,
            )
            return (
                "finish_research already submitted once; duplicate ignored. "
                "Do not call finish_research again."
            )
        try:
            parsed = json.loads(raw_arg)
        except Exception as e:
            collector.add_error(f"finish_research invalid json: {e}")
            _append_finish_attempt(
                collector,
                raw_arg,
                status="invalid_json",
                accepted=False,
                error=f"{type(e).__name__}: {e}",
            )
            return "invalid JSON; please pass a JSON object or array string."
        if not isinstance(parsed, (list, dict)):
            _append_finish_attempt(
                collector,
                raw_arg,
                status="invalid_type",
                accepted=False,
                error=f"type={type(parsed).__name__}",
            )
            return "expected a JSON object or array."
        collector.submission = parsed
        _append_finish_attempt(
            collector, raw_arg, status="accepted", accepted=True
        )
        collector.add_event("finish_research", "", payload_type=type(parsed).__name__)
        if isinstance(parsed, list):
            return f"OK: {len(parsed)} claim result(s) recorded. Research finished."
        n_items = len(parsed.get("items") or []) if isinstance(parsed.get("items"), list) else 0
        n_findings = (
            len(parsed.get("content_findings") or [])
            if isinstance(parsed.get("content_findings"), list)
            else 0
        )
        return (
            f"OK: {n_items} claim item(s), {n_findings} content finding(s) recorded. "
            "Research finished."
        )

    if finish_only:
        return [finish_research]
    return [web_search, web_fetch, finish_research]


# ── 核验目标生成 ───────────────────────────────────────────────────────
def _default_claims(topic: str, angle: str, task_goal: str) -> List[Dict[str, str]]:
    """无 LLM 时的兜底核验目标（规则触发后至少给一个目标）。"""
    subject = (topic or task_goal or angle or "").strip()
    return [
        {
            "claim_id": "c1",
            "claim": f"{subject} 相关的官方规则与操作限制是什么",
            "priority": "high",
            "purpose": "确认写作所需的可核验事实基础",
        }
    ]


def _parse_claims(raw: str) -> List[Dict[str, str]]:
    """解析 LLM 生成的核验目标（JSON 数组或 JSON 对象）。"""
    text = (raw or "").strip()
    if not text:
        return []
    fence = re.search(r"```(?:json)?\s*(.+?)```", text, re.S)
    if fence:
        text = fence.group(1).strip()
    start = text.find("[")
    end = text.rfind("]")
    if start == -1 or end == -1 or end <= start:
        start = text.find("{")
        end = text.rfind("}")
        if start == -1 or end == -1 or end <= start:
            return []
        try:
            obj = json.loads(text[start : end + 1])
            obj = obj.get("claims") if isinstance(obj, dict) else obj
            if isinstance(obj, list):
                return [c for c in obj if isinstance(c, dict)]
        except Exception:
            return []
        return []
    try:
        items = json.loads(text[start : end + 1])
        return [c for c in items if isinstance(c, dict)]
    except Exception:
        return []


def generate_claims(
    *,
    topic: str,
    angle: str,
    task_goal: str,
    material_claims: Sequence[str] = (),
    comment_leads: Sequence[str] = (),
    max_claims: int = 3,
    llm: Optional[Any] = None,
) -> List[Dict[str, str]]:
    """生成有限的核验目标（一次 LLM 调用）。

    材料中的事实主张与评论里的风险线索只能作为**补充核验问题**，
    不能取代本次创作主题本身的研究目标。
    """
    from app.services.content_service import build_llm

    prompt = (
        "你是创作前置的事实核验规划者。给定一次小红书创作任务，"
        "列出**最多 {n} 个**需要外部信息才能准确表达的事实核验目标。\n"
        "只输出 JSON 数组，每项含 claim_id（c1/c2/c3...）、claim、priority（high/medium）、purpose。\n"
        "不要输出 markdown 代码块以外的内容。\n\n"
        "【选题】{topic}\n【创作角度】{angle}\n【任务目标】{goal}\n"
        "【内容材料中的事实主张（可能需要核验）】\n{material}\n"
        "【评论中的风险线索（可能需要核验）】\n{comments}\n"
    ).format(
        n=max_claims,
        topic=topic or "(无)",
        angle=angle or "(无)",
        goal=task_goal or "(无)",
        material="\n".join(f"- {c}" for c in list(material_claims)[:8]) or "(无)",
        comments="\n".join(f"- {c}" for c in list(comment_leads)[:8]) or "(无)",
    )

    try:
        client = llm if llm is not None else build_llm()
        resp = client.invoke(prompt)
        content = getattr(resp, "content", "") or str(resp)
    except Exception:
        return _default_claims(topic, angle, task_goal)

    claims = _parse_claims(content)
    if not claims:
        return _default_claims(topic, angle, task_goal)

    out: List[Dict[str, str]] = []
    for i, c in enumerate(claims[:max_claims], 1):
        out.append(
            {
                "claim_id": str(c.get("claim_id") or f"c{i}"),
                "claim": str(c.get("claim") or "").strip(),
                "priority": str(c.get("priority") or "medium"),
                "purpose": str(c.get("purpose") or "").strip(),
            }
        )
    return [c for c in out if c["claim"]]


# ── 结果整理 ───────────────────────────────────────────────────────────
def _build_items_from_collector(
    claims: List[Dict[str, str]],
    collector: EvidenceCollector,
) -> List[ExternalFactItem]:
    """从收集到的证据构造事实条目（Agent 未提交结果时的降级路径）。

    不套用 ContentFinding 模板；最高 partial，永不 supported。
    """
    items: List[ExternalFactItem] = []
    for c in claims:
        cid = c.get("claim_id") or ""
        cards = collector.by_claim(cid)
        sources = _sources_from_cards(cards)
        conclusion, status, limitations = _format_fallback_claim_conclusion(cards)
        items.append(
            ExternalFactItem(
                claim_id=cid,
                claim=c.get("claim") or "",
                status=status,
                conclusion=conclusion,
                sources=sources,
                scope="",
                limitations=limitations,
                conflicts=[],
            )
        )
    return items


def _extract_payload_text(raw: Any) -> str:
    """从 Agent 返回值里取出最终文本。

    create_agent 返回 {"messages": [...]},最后一条 AIMessage 的 content
    承载 Agent 提交的结构化结果。
    """
    if raw is None:
        return ""
    if isinstance(raw, str):
        return raw
    if isinstance(raw, dict):
        msgs = raw.get("messages")
        if isinstance(msgs, list) and msgs:
            last = msgs[-1]
            content = getattr(last, "content", None)
            if content is None and isinstance(last, dict):
                content = last.get("content")
            if isinstance(content, str):
                return content
            if isinstance(content, list):
                parts = []
                for seg in content:
                    if isinstance(seg, dict) and isinstance(seg.get("text"), str):
                        parts.append(seg["text"])
                return "\n".join(parts)
        # 非 messages 结构：可能直接就是结果体
        for key in ("items", "results", "claims"):
            if key in raw:
                return json.dumps(raw[key], ensure_ascii=False)
        return json.dumps(raw, ensure_ascii=False)
    return str(raw)


def _parse_agent_result(raw: Any) -> List[ExternalFactItem]:
    """解析 Agent 最终消息中的结构化结果（仅 items；findings 走 submission）。"""
    text = _extract_payload_text(raw)
    if not text.strip():
        return []
    fence = re.search(r"```(?:json)?\s*(.+?)```", text, re.S)
    if fence:
        text = fence.group(1).strip()
    # 优先对象
    obj_start = text.find("{")
    obj_end = text.rfind("}")
    if obj_start != -1 and obj_end > obj_start:
        try:
            obj = json.loads(text[obj_start : obj_end + 1])
            if isinstance(obj, dict):
                items, _findings, _advice = _split_submission(obj)
                return items
        except Exception:
            pass
    start = text.find("[")
    end = text.rfind("]")
    if start == -1 or end == -1 or end <= start:
        return []
    try:
        arr = json.loads(text[start : end + 1])
    except Exception:
        return []
    if not isinstance(arr, list):
        return []
    return _parse_items(arr)


def normalize_directions(
    directions: Sequence[Any],
    *,
    max_directions: int = 3,
) -> List[Dict[str, str]]:
    """把 ContentResearchDirection / dict 规范化为 d1..dn。"""
    out: List[Dict[str, str]] = []
    for i, raw in enumerate(list(directions)[:max_directions], 1):
        if isinstance(raw, ContentResearchDirection):
            direction = (raw.direction or "").strip()
            if not direction:
                continue
            out.append(
                {
                    "direction_id": f"d{i}",
                    "direction": direction,
                    "purpose": (raw.purpose or "").strip(),
                    "expected_value": (raw.expected_value or "").strip(),
                    "priority": raw.priority if raw.priority in ("high", "medium") else "medium",
                }
            )
            continue
        if isinstance(raw, dict):
            direction = str(raw.get("direction") or raw.get("text") or "").strip()
            if not direction:
                continue
            priority = str(raw.get("priority") or "medium").strip() or "medium"
            if priority not in ("high", "medium"):
                priority = "medium"
            out.append(
                {
                    "direction_id": str(raw.get("direction_id") or f"d{i}"),
                    "direction": direction,
                    "purpose": str(raw.get("purpose") or "").strip(),
                    "expected_value": str(raw.get("expected_value") or "").strip(),
                    "priority": priority,
                }
            )
            continue
        if isinstance(raw, str) and raw.strip():
            out.append(
                {
                    "direction_id": f"d{i}",
                    "direction": raw.strip(),
                    "purpose": "",
                    "expected_value": "",
                    "priority": "medium",
                }
            )
    # 稳定重编号，避免模型自带杂 id
    for i, d in enumerate(out, 1):
        d["direction_id"] = f"d{i}"
    return out


def _normalize_url_for_match(url: str) -> str:
    from urllib.parse import urlsplit, urlunsplit

    raw = str(url or "").strip()
    if not raw:
        return ""
    try:
        parts = urlsplit(raw)
        path = parts.path.rstrip("/") or ""
        netloc = (parts.netloc or "").lower()
        return urlunsplit((parts.scheme.lower(), netloc, path, "", ""))
    except Exception:
        return raw.rstrip("/").lower()


def _normalize_excerpt_for_match(text: str) -> str:
    """空白规范化后再做正文包含匹配。"""
    return re.sub(r"\s+", " ", str(text or "").strip())


def _collector_readable_bodies_by_url(
    collector: Optional[EvidenceCollector],
) -> Dict[str, str]:
    """归一化 URL → Collector 可读 page_excerpt 正文（取较长 snippet）。"""
    out: Dict[str, str] = {}
    if collector is None:
        return out
    for card in collector.cards:
        if not _is_readable_page_card(card):
            continue
        body = _card_excerpt_text(card)
        for key in ("url", "final_url"):
            u = _normalize_url_for_match(str(card.get(key) or ""))
            if not u:
                continue
            prev = out.get(u) or ""
            if len(body) >= len(prev):
                out[u] = body
    return out


def _excerpt_matches_collector_body(excerpt: str, body: str) -> bool:
    """摘录须以足够长度出现在对应正文中（防伪造 / 极短套话误命中）。"""
    ne = _normalize_excerpt_for_match(excerpt)
    nb = _normalize_excerpt_for_match(body)
    if len(ne) < EXCERPT_BODY_MATCH_MIN_CHARS:
        return False
    if not nb:
        return False
    return ne in nb


def _collector_search_snippet_bodies_by_url(
    collector: Optional[EvidenceCollector],
) -> Dict[str, str]:
    """归一化 URL → Collector 记录的 search_snippet 摘要正文。"""
    out: Dict[str, str] = {}
    if collector is None:
        return out
    for card in collector.cards:
        if _card_kind(card) != "search_snippet":
            continue
        body = _card_excerpt_text(card)
        if not body.strip():
            continue
        for key in ("url", "final_url"):
            u = _normalize_url_for_match(str(card.get(key) or ""))
            if not u:
                continue
            prev = out.get(u) or ""
            if len(body) >= len(prev):
                out[u] = body
    return out


def _parse_sources(
    raw_sources: Any,
    collector: Optional[EvidenceCollector] = None,
) -> List[ExternalSource]:
    """解析来源列表。

    自称 page_excerpt 须同时满足：
      1) URL 对应 Collector 中可读抓取正文；
      2) relevant_excerpt 可读；
      3) 规范化后摘录能在对应正文中匹配（非极短套话）。
    否则降为 search_snippet。

    search_snippet 同样做**来源落地校验**：摘录须能在 Collector 记录的
    该 URL 的搜索摘要里匹配上，防止 Agent 凭空编造摘录或引用从未检索过的 URL。
    """
    bodies_by_url = _collector_readable_bodies_by_url(collector)
    snippet_bodies_by_url = _collector_search_snippet_bodies_by_url(collector)
    srcs: List[ExternalSource] = []
    for s in raw_sources or []:
        if not isinstance(s, dict):
            continue
        kind = str(s.get("kind") or "").strip() or "search_snippet"
        if kind not in ("page_excerpt", "search_snippet"):
            kind = "search_snippet"
        url = _redact_url(str(s.get("url") or ""))
        excerpt = str(s.get("relevant_excerpt") or "")[:800]
        if kind == "page_excerpt":
            body = bodies_by_url.get(_normalize_url_for_match(url), "")
            if (
                not body
                or not _is_readable_text(excerpt)
                or not _excerpt_matches_collector_body(excerpt, body)
            ):
                # 自称抓取正文但落地校验不通过 → 降为搜索摘要，
                # 并**继续走搜索摘要的落地校验**（否则伪造摘录会被当成可支撑证据）。
                kind = "search_snippet"
        if kind == "search_snippet":
            # 搜索摘要也须来源落地：摘录必须能在 Collector 记录的该 URL 摘要里找到。
            body = snippet_bodies_by_url.get(_normalize_url_for_match(url), "")
            if not (
                body
                and _is_readable_text(excerpt)
                and _excerpt_matches_collector_body(excerpt, body)
            ):
                # 落地校验不通过 → 该来源不可作正文依据（保持 snippet 但清空摘录）
                excerpt = ""
        srcs.append(
            ExternalSource(
                title=str(s.get("title") or ""),
                url=url,
                site=str(s.get("site") or ""),
                source_type=str(s.get("source_type") or "unknown"),
                published_at=(str(s.get("published_at")) if s.get("published_at") else None),
                checked_at=_now_iso(),
                relevant_excerpt=excerpt,
                kind=kind,
            )
        )
    return srcs


def _has_readable_excerpt_evidence(sources: List[ExternalSource]) -> bool:
    """supported 所需：至少一条来源带**可读摘录**。

    搜索摘要（search_snippet）也算 —— 摘要本身即公开页面的原文片段，
    与联网检索的常规用法一致。摘录是否真实落地，由 `_parse_sources` 保证。
    """
    return any(_is_readable_text(s.relevant_excerpt or "") for s in sources)


def _enforce_supported_evidence_boundary(
    status: str,
    sources: List[ExternalSource],
) -> str:
    """结构保护：supported 必须有真实可读、且已落地的原文摘录支撑。

    这里只管**溯源**（这段话是否真的来自某个检索到的 URL），
    不管「能否当确定事实写进正文」——那是材料块三态分级的职责。

    **冲突优先**：Agent 明确标了 conflicts（来源之间不一致）时，
    即使摘录齐全也不得留在 supported —— 交给上层并列展示双方说法。
    """
    if status != FACT_STATUS_SUPPORTED:
        return status
    if _has_readable_excerpt_evidence(sources):
        return status
    return FACT_STATUS_UNVERIFIED


def _parse_items(
    arr: List[Any],
    collector: Optional[EvidenceCollector] = None,
) -> List[ExternalFactItem]:
    """把 dict 列表转成 ExternalFactItem 列表（跳过带 direction_id 的 finding）。"""
    items: List[ExternalFactItem] = []
    for obj in arr:
        if not isinstance(obj, dict):
            continue
        # 混在数组里的 content finding：交给 _parse_findings
        if obj.get("direction_id") and not obj.get("claim_id"):
            continue
        status = str(obj.get("status") or FACT_STATUS_UNVERIFIED)
        if status not in (
            FACT_STATUS_SUPPORTED,
            FACT_STATUS_PARTIAL,
            FACT_STATUS_CONTRADICTED,
            FACT_STATUS_CONFLICTING,
            FACT_STATUS_UNVERIFIED,
        ):
            status = FACT_STATUS_UNVERIFIED
        sources = _parse_sources(obj.get("sources"), collector=collector)
        status = _enforce_supported_evidence_boundary(status, sources)
        conflicts = [str(x) for x in (obj.get("conflicts") or [])]
        # 来源之间被明确记录为不一致时，不得留在 supported（冲突优先）。
        if status == FACT_STATUS_SUPPORTED and conflicts:
            status = FACT_STATUS_CONFLICTING
        items.append(
            ExternalFactItem(
                claim_id=str(obj.get("claim_id") or ""),
                claim=str(obj.get("claim") or ""),
                status=status,
                conclusion=str(obj.get("conclusion") or ""),
                sources=sources,
                scope=str(obj.get("scope") or ""),
                limitations=[str(x) for x in (obj.get("limitations") or [])],
                conflicts=conflicts,
            )
        )
    return items


def _parse_findings(
    arr: List[Any],
    collector: Optional[EvidenceCollector] = None,
) -> List[ContentFinding]:
    findings: List[ContentFinding] = []
    for obj in arr:
        if not isinstance(obj, dict):
            continue
        # 仅接受 direction_id 或以 finding 字段为主的对象
        if not (obj.get("direction_id") or obj.get("finding") or obj.get("direction")):
            continue
        if obj.get("claim_id") and not obj.get("direction_id"):
            continue
        status = str(
            obj.get("support_status") or obj.get("status") or FACT_STATUS_UNVERIFIED
        )
        if status not in (
            FACT_STATUS_SUPPORTED,
            FACT_STATUS_PARTIAL,
            FACT_STATUS_CONFLICTING,
            FACT_STATUS_UNVERIFIED,
        ):
            status = FACT_STATUS_UNVERIFIED
        sources = _parse_sources(obj.get("sources"), collector=collector)
        status = _enforce_supported_evidence_boundary(status, sources)
        open_questions = [str(x) for x in (obj.get("open_questions") or [])]
        # 显式记录了冲突（或遗留冲突标记）时，不得留在 supported。
        if status == FACT_STATUS_SUPPORTED and (
            open_questions and any("冲突" in q for q in open_questions)
        ):
            status = FACT_STATUS_CONFLICTING
        findings.append(
            ContentFinding(
                direction_id=str(obj.get("direction_id") or ""),
                direction=str(obj.get("direction") or ""),
                subject_label=str(obj.get("subject_label") or ""),
                finding=str(obj.get("finding") or ""),
                why_useful=str(obj.get("why_useful") or ""),
                usable_snippet=str(obj.get("usable_snippet") or ""),
                usage_hint=str(obj.get("usage_hint") or ""),
                support_status=status,
                sources=sources,
                open_questions=open_questions,
                coverage_note=str(obj.get("coverage_note") or ""),
            )
        )
    return findings


def _split_submission(
    submission: Any,
    collector: Optional[EvidenceCollector] = None,
) -> Tuple[List[ExternalFactItem], List[ContentFinding], str]:
    """解析 finish_research 提交：对象或旧数组。传入 collector 以校验来源落地。"""
    advice = ""
    if isinstance(submission, dict):
        advice = str(submission.get("research_advice") or "")
        items_raw = submission.get("items")
        findings_raw = submission.get("content_findings")
        items = (
            _parse_items(items_raw, collector=collector)
            if isinstance(items_raw, list)
            else []
        )
        findings = (
            _parse_findings(findings_raw, collector=collector)
            if isinstance(findings_raw, list)
            else []
        )
        # 兼容：把顶层误放的 finding 数组键也吃掉
        if not findings and isinstance(submission.get("findings"), list):
            findings = _parse_findings(
                submission.get("findings") or [], collector=collector
            )
        return items, findings, advice
    if isinstance(submission, list):
        items = _parse_items(submission, collector=collector)
        findings = _parse_findings(submission, collector=collector)
        return items, findings, ""
    return [], [], ""


def _build_findings_from_collector(
    directions: List[Dict[str, str]],
    collector: EvidenceCollector,
) -> List[ContentFinding]:
    """Agent 未提交 findings 时的降级路径（有证据边界的 partial，非 LLM Writer）。"""
    out: List[ContentFinding] = []
    for d in directions:
        did = d.get("direction_id") or ""
        cards = collector.by_claim(did)
        sources = _sources_from_cards(cards)
        finding, status, open_q = _format_fallback_finding_text(cards)
        out.append(
            ContentFinding(
                direction_id=did,
                direction=d.get("direction") or "",
                finding=finding,
                why_useful=d.get("expected_value") or d.get("purpose") or "",
                usable_snippet="",  # 可读性过滤 ≠ 可引用完整句；fallback 默认不填
                support_status=status,
                sources=sources,
                open_questions=open_q,
                coverage_note="collector_fallback",
            )
        )
    return out


# ── 主入口 ─────────────────────────────────────────────────────────────
def run_external_research(
    *,
    topic: str,
    angle: str = "",
    task_goal: str = "",
    material_claims: Sequence[str] = (),
    comment_leads: Sequence[str] = (),
    max_claims: int = 3,
    max_directions: int = 3,
    timeout_sec: float = DEFAULT_TIMEOUT_SEC,
    web_search_limit: int = DEFAULT_WEB_SEARCH_LIMIT,
    web_fetch_limit: int = DEFAULT_WEB_FETCH_LIMIT,
    model_call_limit: int = DEFAULT_MODEL_CALL_LIMIT,
    per_claim_search: int = DEFAULT_PER_CLAIM_SEARCH,
    per_claim_fetch: int = DEFAULT_PER_CLAIM_FETCH,
    force: bool = False,
    llm: Optional[Any] = None,
    precomputed_claims: Optional[Sequence[Dict[str, str]]] = None,
    content_directions: Optional[Sequence[Any]] = None,
    skip_trigger_gate: bool = False,
    decision_source: str = "",
    assessment_decision: str = "",
) -> ExternalFactBlock:
    """执行一次外部研究（核验 c* + 内容方向 d*，共享预算，内容优先）。

    返回 ExternalFactBlock。**永不抛异常**——失败时返回 status=failed 的块。

    Assessment 路径：
      · precomputed_claims / content_directions + skip_trigger_gate=True
      · 仅有 content_directions 也可启动 ReAct（不再短路）
    legacy：不传上述参数时仍走规则闸门 + generate_claims。

    证据口径：**单一规则**（内容创作定位）。
    supported 需要「至少一条带可读摘录、且已落地到 Collector 的来源」——
    搜索摘要与抓取正文同等可用。能否作为确定事实写入正文，
    由材料块的三态分级（可直接陈述 / 线索性参考 / 冲突或不可用）决定。
    """
    started = _now_iso()
    meta: Dict[str, Any] = {"started_at": started, "errors": []}
    if decision_source:
        meta["decision_source"] = decision_source
    if assessment_decision:
        meta["assessment_decision"] = assessment_decision

    # ── 触发判定（legacy 硬闸；Assessment 路径仅作诊断命中记录）──
    trigger_hits = detect_trigger(topic, angle, task_goal)
    meta["trigger_hits"] = trigger_hits
    meta["trigger_gate_skipped"] = bool(skip_trigger_gate or force)
    if not skip_trigger_gate and not trigger_hits and not force:
        meta["reason"] = "no_external_fact_gap_triggered"
        return ExternalFactBlock(
            status=TASK_STATUS_SKIPPED,
            items=[],
            research_meta=meta,
            triggered_by="",
            budget_used={},
        )

    # ── 内容方向 ──
    directions = normalize_directions(
        list(content_directions or []),
        max_directions=max_directions,
    )
    meta["directions"] = directions
    meta["direction_count"] = len(directions)

    # ── 核验目标 ──
    claims: List[Dict[str, str]] = []
    if precomputed_claims:
        for i, c in enumerate(list(precomputed_claims)[:max_claims], 1):
            if not isinstance(c, dict):
                continue
            claim = str(c.get("claim") or "").strip()
            if not claim:
                continue
            claims.append(
                {
                    "claim_id": str(c.get("claim_id") or f"c{i}"),
                    "claim": claim,
                    "priority": str(c.get("priority") or "medium"),
                    "purpose": str(c.get("purpose") or "").strip(),
                }
            )
        meta["claims_source"] = "precomputed"
    if not claims and not directions:
        claims = generate_claims(
            topic=topic,
            angle=angle,
            task_goal=task_goal,
            material_claims=material_claims,
            comment_leads=comment_leads,
            max_claims=max_claims,
            llm=llm,
        )
        meta["claims_source"] = "generate_claims"
    if not claims and not directions:
        meta["reason"] = "no_claims_or_directions"
        return ExternalFactBlock(
            status=TASK_STATUS_SKIPPED,
            items=[],
            research_meta=meta,
            triggered_by=",".join(trigger_hits) or assessment_decision or decision_source,
            budget_used={},
        )
    meta["claims"] = claims
    meta["claim_count"] = len(claims)

    valid_ids = tuple(
        [c["claim_id"] for c in claims] + [d["direction_id"] for d in directions]
    )
    priority_dirs = tuple(
        d["direction_id"] for d in directions if d.get("priority") == "high"
    )
    # 若全部方向都是 medium，仍把所有 d* 当作优先保护，避免被 c* 抢光
    if directions and not priority_dirs:
        priority_dirs = tuple(d["direction_id"] for d in directions)

    budget = ResearchBudget(
        timeout_sec=timeout_sec,
        web_search_limit=web_search_limit,
        web_fetch_limit=web_fetch_limit,
        per_claim_search=per_claim_search,
        per_claim_fetch=per_claim_fetch,
        valid_target_ids=valid_ids,
        valid_claim_ids=valid_ids,
        priority_direction_ids=priority_dirs if claims and directions else (),
    )
    collector = EvidenceCollector()
    ledger = SharedModelCallLedger(limit=int(model_call_limit))
    meta["model_call_limit"] = int(model_call_limit)

    # ── Agent ──
    agent_result: Optional[Any] = None
    agent_error = ""
    research_advice = ""
    wrapup_attempted = False
    wrapup_result = ""
    model_calls_primary = 0
    model_calls_wrapup = 0
    try:
        from langchain.agents import create_agent
        from langchain.agents.middleware import ModelCallLimitMiddleware

        from app.services.content_service import build_llm

        dir_text = (
            "\n".join(
                f"- id={d['direction_id']}｜优先级={d['priority']}｜方向：{d['direction']}"
                + (f"｜目的：{d['purpose']}" if d.get("purpose") else "")
                + (
                    f"｜预期价值：{d['expected_value']}"
                    if d.get("expected_value")
                    else ""
                )
                for d in directions
            )
            if directions
            else "（无内容方向；本轮以核验为主）"
        )
        claim_text = (
            "\n".join(
                f"- id={c['claim_id']}｜优先级={c['priority']}｜主张：{c['claim']}"
                + (f"｜目的：{c['purpose']}" if c.get("purpose") else "")
                for c in claims
            )
            if claims
            else "（无预设核验目标）"
        )
        prompt_text = (
            load_research_prompt()
            .replace("{directions}", dir_text)
            .replace("{claims}", claim_text)
        )

        tools = _build_tools(budget, collector)
        model = llm if llm is not None else build_llm()
        shared_mw = _build_shared_ledger_middleware(ledger)
        agent = create_agent(
            model=model,
            tools=tools,
            system_prompt=prompt_text,
            middleware=[
                shared_mw,
                ModelCallLimitMiddleware(
                    run_limit=model_call_limit, exit_behavior="error"
                ),
            ],
            debug=False,
        )
        n_targets = len(claims) + len(directions)
        mode_hint = []
        if directions:
            mode_hint.append(f"{len(directions)} 个内容方向（优先）")
        if claims:
            mode_hint.append(f"{len(claims)} 个核验目标")
        agent_result = agent.invoke(
            {
                "messages": [
                    {
                        "role": "user",
                        "content": (
                            f"开始研究，共 {n_targets} 个目标："
                            + "；".join(mode_hint)
                            + "。请遵守内容优先，结束后调用 finish_research。"
                        ),
                    }
                ]
            }
        )
        model_calls_primary = int(ledger.used)
    except Exception as e:
        agent_error = f"{type(e).__name__}: {e}"
        meta["errors"].append(f"agent_error: {agent_error}")
        model_calls_primary = int(ledger.used)

    # ── HARD_STOP 后一次受限收束（不扩大 model 总上限；expired 默认跳过）──
    if not collector.has_submission():
        decision = decide_wrapup(
            budget=budget,
            collector=collector,
            ledger=ledger,
            agent_error=agent_error,
        )
        if decision == "proceed":
            wrapup_attempted = True
            before_wrap = int(ledger.used)
            remaining = ledger.remaining
            wrap_run_limit = max(1, min(2, remaining))
            try:
                from langchain.agents import create_agent
                from langchain.agents.middleware import ModelCallLimitMiddleware

                from app.services.content_service import build_llm

                budget.freeze_gathering()
                wrap_tools = _build_tools(budget, collector, finish_only=True)
                wrap_model = llm if llm is not None else build_llm()
                wrap_agent = create_agent(
                    model=wrap_model,
                    tools=wrap_tools,
                    system_prompt=wrapup_system_prompt(),
                    middleware=[
                        _build_shared_ledger_middleware(ledger),
                        ModelCallLimitMiddleware(
                            run_limit=wrap_run_limit, exit_behavior="error"
                        ),
                    ],
                    debug=False,
                )
                digest = _collector_digest_for_wrapup(collector)
                wrap_result = wrap_agent.invoke(
                    {
                        "messages": [
                            {
                                "role": "user",
                                "content": (
                                    "预算已 HARD_STOP 或工具配额触顶。请立即调用一次 "
                                    "finish_research，整理下列已收集材料（可留空未覆盖项）：\n"
                                    + digest
                                ),
                            }
                        ]
                    }
                )
                model_calls_wrapup = int(ledger.used) - before_wrap
                if isinstance(wrap_result, dict) and agent_result is None:
                    agent_result = wrap_result
                elif isinstance(wrap_result, dict) and isinstance(agent_result, dict):
                    # 仅合并 messages 供尾部观测；不覆盖主结果解析优先级
                    am = list(agent_result.get("messages") or [])
                    wm = list(wrap_result.get("messages") or [])
                    agent_result = {**agent_result, "messages": am + wm}
                if collector.has_submission():
                    wrapup_result = "submitted"
                    collector.add_event("wrapup_finish", "", ok=True)
                else:
                    wrapup_result = "no_submission"
                    collector.add_event("wrapup_no_submission", "")
            except Exception as e:
                model_calls_wrapup = int(ledger.used) - before_wrap
                wrapup_result = f"error:{type(e).__name__}"
                collector.add_event("wrapup_error", "", error=str(e)[:300])
                meta["errors"].append(f"wrapup_error: {type(e).__name__}: {e}")
        else:
            wrapup_result = decision

    # ── 结果整理 ──
    # meta 提前挂载观测骨架（attached≠persisted）；非磁盘落盘
    if collector.finish_attempts:
        _mount_finish_observability(meta, collector, parsed_summary=None)

    items: List[ExternalFactItem] = []
    findings: List[ContentFinding] = []
    if collector.has_submission():
        items, findings, research_advice = _split_submission(
            collector.submission, collector=collector
        )
        meta["result_source"] = "finish_research_tool"
    elif agent_result is not None:
        items = _parse_agent_result(agent_result)
        meta["result_source"] = "final_message" if items else "none"
    if claims and not items:
        items = _build_items_from_collector(claims, collector)
        meta.setdefault("result_source", "collector_fallback")
    if directions and not findings:
        findings = _build_findings_from_collector(directions, collector)
        meta["findings_source"] = "collector_fallback"
    else:
        meta["findings_source"] = meta.get("result_source", "none")

    # 补齐未覆盖的 claim / direction（占位行仍可存在，但不算材料覆盖）
    covered_claims = {i.claim_id for i in items if i.claim_id}
    for c in claims:
        if c["claim_id"] not in covered_claims:
            items.append(
                ExternalFactItem(
                    claim_id=c["claim_id"],
                    claim=c["claim"],
                    status=FACT_STATUS_UNVERIFIED,
                    conclusion="本次研究未覆盖该核验目标（不等于事实为假）。",
                    sources=[],
                    scope="",
                    limitations=["研究预算内未完成该目标的检索"],
                    conflicts=[],
                )
            )
    covered_dirs = {f.direction_id for f in findings if f.direction_id}
    for d in directions:
        if d["direction_id"] not in covered_dirs:
            findings.append(
                ContentFinding(
                    direction_id=d["direction_id"],
                    direction=d["direction"],
                    finding="本次研究未覆盖该内容方向。",
                    why_useful=d.get("expected_value") or d.get("purpose") or "",
                    support_status=FACT_STATUS_UNVERIFIED,
                    open_questions=["预算内未完成该方向的发现"],
                    coverage_note="uncovered_placeholder",
                )
            )

    # ── 状态判定 ──
    # all_*_covered = 各目标是否有「有效收集材料」（线索或可读正文），
    # **不是**「研究方向已完成 / 已有结构化核验结论」。
    # COMPLETED 另要求全部 supported 且无 unverified。
    claim_material = {
        c["claim_id"]: has_collected_material(collector.by_claim(c["claim_id"]))
        for c in claims
    }
    dir_material = {
        d["direction_id"]: has_collected_material(collector.by_claim(d["direction_id"]))
        for d in directions
    }
    dir_readable = {
        d["direction_id"]: has_readable_evidence(collector.by_claim(d["direction_id"]))
        for d in directions
    }
    all_claims_covered = (not claims) or all(claim_material.values())
    all_dirs_covered = (not directions) or all(dir_material.values())
    all_covered = all_claims_covered and all_dirs_covered
    # 与 wrap-up 共用同一 HARD_STOP / 配额触顶判定（含单目标 per-target）
    hard_stop = (
        agent_error != ""
        or budget.expired()
        or (
            _saw_hard_stop_or_tool_quota(budget, collector) and not all_covered
        )
    )
    any_unverified = any(i.status == FACT_STATUS_UNVERIFIED for i in items) or any(
        f.support_status == FACT_STATUS_UNVERIFIED for f in findings
    )

    if not items and not findings:
        status = TASK_STATUS_BUDGET_EXHAUSTED if hard_stop else TASK_STATUS_PARTIAL
        meta["degraded"] = "empty_results"
    elif hard_stop:
        status = TASK_STATUS_BUDGET_EXHAUSTED
    elif (
        all_covered
        and not any_unverified
        and (not items or all(i.status == FACT_STATUS_SUPPORTED for i in items))
        and (
            not findings
            or all(f.support_status == FACT_STATUS_SUPPORTED for f in findings)
        )
    ):
        status = TASK_STATUS_COMPLETED
    else:
        status = TASK_STATUS_PARTIAL

    aim_est, aim_ok = _estimate_aimessage_count(agent_result)
    tail_msgs, tail_status = _serialize_tail_messages(agent_result)

    meta["collector_card_count"] = len(collector.cards)
    meta["collector_errors"] = collector.errors[:10]
    meta["execution_timeline"] = collector.events
    meta["agent_error"] = agent_error
    meta["finished_at"] = _now_iso()
    meta["content_priority"] = bool(directions)
    # executed = 尝试过（含 rejected/failed），不代表成功采集
    meta["direction_execution_status"] = _direction_execution_map(directions, collector)
    meta["model_calls_used"] = int(ledger.used)
    meta["model_calls_primary"] = int(model_calls_primary)
    meta["model_calls_wrapup"] = int(model_calls_wrapup)
    meta["model_calls_semantics"] = ledger.semantics
    meta["model_calls_observation_bound"] = (
        "counts LangChain before_model attempts only; "
        "client-internal HTTP retries are not observed"
    )
    meta["aimessage_count_estimate"] = int(aim_est)
    meta["aimessage_count_reliable"] = bool(aim_ok)
    meta["wrapup_attempted"] = bool(wrapup_attempted)
    meta["wrapup_result"] = wrapup_result
    meta["agent_tail_status"] = tail_status
    # 调试专用：Writer / 素材拼装不得读取 agent_tail_messages
    meta["agent_tail_messages"] = tail_msgs
    meta["material_coverage"] = {
        "claims": claim_material,
        "directions": dir_material,
        "directions_readable": dir_readable,
    }
    # 补全 finish 观测：解析摘要 + 再次确认挂载（仍非磁盘持久化）
    if collector.finish_attempts:
        accepted_idx = next(
            (
                int(a["attempt_index"])
                for a in collector.finish_attempts
                if a.get("accepted")
            ),
            None,
        )
        parsed_summary = _build_finish_parsed_summary(
            attempt_index=accepted_idx,
            items=items,
            findings=findings,
            research_advice=research_advice,
        )
        _mount_finish_observability(
            meta, collector, parsed_summary=parsed_summary
        )
    if collector.has_submission():
        meta["termination_reason"] = "finish_research"
    elif budget.expired():
        meta["termination_reason"] = "timeout_budget"
    elif "ModelCallLimit" in agent_error or "SharedModelCallLedgerExceeded" in agent_error:
        meta["termination_reason"] = "model_call_limit_error"
    elif agent_error:
        meta["termination_reason"] = "agent_exception"
    elif _saw_hard_stop_or_tool_quota(budget, collector):
        meta["termination_reason"] = "no_submission_after_hard_stop"
    else:
        meta["termination_reason"] = "no_submission"

    triggered = (
        assessment_decision
        or decision_source
        or ",".join(trigger_hits)
        or ("forced" if force else "")
    )
    return ExternalFactBlock(
        status=status,
        items=items,
        content_findings=findings,
        research_advice=research_advice,
        research_meta=meta,
        triggered_by=triggered,
        budget_used=budget.snapshot(),
    )


__all__ = [
    "BudgetExceeded",
    "DEFAULT_MODEL_CALL_LIMIT",
    "DEFAULT_TIMEOUT_SEC",
    "DEFAULT_WEB_FETCH_LIMIT",
    "DEFAULT_WEB_SEARCH_LIMIT",
    "EvidenceCollector",
    "ResearchBudget",
    "SharedModelCallLedger",
    "SharedModelCallLedgerExceeded",
    "WRAPUP_MIN_REMAINING_SEC",
    "decide_wrapup",
    "detect_trigger",
    "finish_output_contract_text",
    "generate_claims",
    "has_collected_material",
    "has_discovered_source",
    "has_readable_evidence",
    "load_research_prompt",
    "normalize_directions",
    "run_external_research",
    "wrapup_system_prompt",
]
