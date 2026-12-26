"""S4 编排层：选题研究双路径统一调度。

## 职责边界（**只做编排，不重做已冻结能力**）

本模块**唯一**负责：

1. `needs_clarification` 门禁（不采集、不分析、不综合）
2. 按 `ResearchBrief.material_mode` **统一判定路径**（后端唯一调度点）
3. 解析本次研究材料集合（去重、尊重已有筛选）
4. 加载 Bundle → 构造 `works` / `singles`（**同一批**）
5. 调用 S3 的 `compute_scope_comment_stats` / `synthesize_findings` /
   `build_research_topics_result`
6. 写 `session.research_topics` + `agent_trace`

**明确不做**：

- ❌ 不重写采集器（复用 `run_executor.submit_crawl_run`）
- ❌ 不重写评论分析（复用 `sample_cards.enrich_comment_snapshots_for_items`）
- ❌ 不实现自己的综合逻辑（全部委托 S3 的三个函数）
- ❌ 不引入 LangGraph / 多 Agent / 通用 Planner / 预算框架

## 幂等与恢复

| 场景 | 行为 |
|---|---|
| 输入未变（brief / material_mode / note_ids 都没变） | **复用**已有结果，不重复综合（不重复消耗 LLM） |
| **输入已变**（补材料 / 改需求 / 换 material_mode） | **重新综合**（旧结果被覆盖） |
| `active_run_id` 指向仍在执行的 run | **接上同一 run**，不重新采集 |
| run 已完成但上次综合超时 | **继续**综合，不重新采集 |
| 历史 session（无指纹） | 视为输入未知 → 重新综合（安全默认） |

**幂等依据是 Session + Run 存储**（`session.research_topics` /
`session.research_topics_input_fingerprint` / `session.active_run_id`），
**不是** trace —— trace 是 best-effort 诊断产物，**不得**作为唯一状态来源。

⚠️ **不能只看「有没有 research_topics」** —— 必须比对**输入指纹**
（见 `_input_fingerprint`），否则用户补材料后仍拿到旧结果。

## LLM 调用边界

- 先验证材料集合非空，**再**创建并注入 LLM
- 整批材料调用 **1 次** `synthesize_findings()`（**不**逐篇）
- **不**因模型失败自动重试（失败即返回降级状态）
- **不**触发发现简报 / 材料研讨 / 外部事实核验（独立端点，按需使用）
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import secrets
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from app.services.research import creation_commit

logger = logging.getLogger(__name__)

# ── 轮询参数（C6：异步、有上限）────────────────────────────────────────────
#
# ⚠️ 采集墙钟预算为 OPENCLI_DEEP_FETCH_WALL_SEC = 600.0 秒
#    （app/services/research/opencli_limits.py）
#    轮询上限必须覆盖它，否则会在采集完成前误判超时。
POLL_INTERVAL_SEC = 1.0
AWAIT_RUN_TIMEOUT_SEC = 660.0

#: run 终态（与 `run_store.TERMINAL_STATUSES` 对齐；`partial` 也算终态）
_TERMINAL_RUN_STATUSES = frozenset({"done", "succeeded", "partial", "failed", "interrupted"})

#: agent_trace 落地目录（C5：独立 JSON，不改 Schema、不污染用户可见字段）
TRACE_DIR = Path("data/debug/research_traces")

# ── 补采被拒的**用户可读**原因（S8 批次 3）───────────────────────────────
#
# ⚠️ 计划 §七「不静默降级路径」：用户明确要求补采而系统没补 ⇒ 必须说清原因。
_SUPPLEMENT_REJECT_MESSAGES = {
    "no_pending_supplement": "现在没有待确认的补采建议 —— 请先让助手指出研究缺口。",
    "supplement_round_limit": (
        "这一轮研究已经补采过一次了。若还想换个方向继续，"
        "可以让我重新开始一轮研究。"
    ),
    "supplement_no_keywords": (
        "还没有确定补采的检索词 —— 请先和助手敲定补什么方向。"
    ),
    "supplement_version_mismatch": (
        "研究结果已经更新了，之前那条补采建议对不上当前结果 —— "
        "我按最新结果重新给个方向。"
    ),
    "supplement_task_mismatch": (
        "这条补采建议属于上一轮研究 —— 我按当前这轮的缺口重新给个方向。"
    ),
    "supplement_already_done": "这次补采已经做过了。",
}


# ── 通用小工具 ────────────────────────────────────────────────────────────


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _as_dict(obj: Any) -> Dict[str, Any]:
    if isinstance(obj, dict):
        return dict(obj)
    if hasattr(obj, "model_dump"):
        try:
            return obj.model_dump(mode="json")
        except Exception:
            pass
    return {}


def _brief_of(session: Dict[str, Any]) -> Dict[str, Any]:
    brief = session.get("research_brief")
    return brief if isinstance(brief, dict) else {}


def brief_status_of(brief: Dict[str, Any]) -> str:
    """读 brief 的 `status`（空 dict ⇒ 空串）。"""
    return str((brief or {}).get("status") or "").strip()


def _material_mode(session: Dict[str, Any]) -> str:
    """读 `material_mode`；缺省（None）→ **等价 new_crawl**（S1 兼容）。"""
    raw = str(_brief_of(session).get("material_mode") or "").strip().lower()
    if raw in ("reuse", "new_crawl", "reuse_then_supplement"):
        return raw
    return "new_crawl"


def _write_trace(session_id: str, trace: Dict[str, Any]) -> None:
    """写 agent_trace。

    ⚠️ **best-effort**：写入失败**不得**导致研究任务失败 —— 全部异常吞掉。
    ⚠️ trace **不是**状态来源（幂等依据是 Session + Run 存储）。
    """
    try:
        TRACE_DIR.mkdir(parents=True, exist_ok=True)
        path = TRACE_DIR / f"{session_id}.json"
        path.write_text(
            json.dumps(trace, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    except Exception as exc:  # noqa: BLE001 —— 诊断产物，不得影响主流程
        logger.warning("[research_topics] trace 写入失败（已忽略）: %s", exc)


def _trace_stub(
    path: str,
    *,
    material_mode: str,
    brief_status: str,
    **overrides: Any,
) -> Dict[str, Any]:
    """构造一条 trace 骨架（各分支共用同一结构）。

    ⚠️ 收敛点：主流程有 7 处分支需要 trace 骨架，
    逐处内联会重复 ~12 行 × 7 —— 统一走本助手，保证字段一致。

    ## ⚠️ `crawl` / `gate` 键的语义（S8 批次 4）
    计划 §8.1 G1 要求：三种材料模式**必须**能通过 trace 区分实际执行路径 ——
    `reuse` 的 trace **不得**含 `crawl` / `gate` 执行记录；
    `new_crawl` 的 trace **必须**含真实的 `crawl` 与 `gate` 记录。

    ⚠️ **不伪造**：这两个键**只在真的走过对应环节时**才写入，
    且记录的是**实际发生的事**（run_id / 状态 / 关键词来源 / 门禁判定），
    不是固定布尔值。
    """
    trace: Dict[str, Any] = {
        "path": path,
        "material_mode": material_mode,
        "brief_status": brief_status,
        "materials": {"requested_note_ids": 0, "loaded_ok": 0, "load_failed": 0},
        "comment_analysis": {"mode": "skipped", "reused": 0, "supplemented": 0},
        "synthesis": {"called": False, "success": False},
        "supplement_suggested": False,
    }
    for key, value in overrides.items():
        if isinstance(value, dict) and isinstance(trace.get(key), dict):
            trace[key].update(value)
        else:
            trace[key] = value
    return trace


def _crawl_trace(
    *,
    run_id: str = "",
    status: str = "",
    action: str = "",
    keyword_source: str = "",
    keywords: Optional[List[str]] = None,
    reused: bool = False,
) -> Dict[str, Any]:
    """构造 `crawl` 段的 trace（**只记录真实发生的事**）。

    ⚠️ **不伪造**：仅在本次确实发生了采集动作时调用。
    `action` 取值：
    - `started` —— 本次真正发起了新采集
    - `reused`  —— 复用了**本次授权已有**的 run（未新发起采集）
    - `awaited` —— 本次等待了某个 run 的终态
    """
    out: Dict[str, Any] = {
        "action": action or "",
        "run_id": str(run_id or ""),
        "status": str(status or ""),
        "reused": bool(reused),
    }
    if keyword_source:
        out["keyword_source"] = str(keyword_source)
    if keywords:
        out["keywords"] = [str(k) for k in keywords]
    return out


def _gate_trace(
    *,
    stage: str,
    passed: bool,
    brief_status: str = "",
    question: str = "",
) -> Dict[str, Any]:
    """构造 `gate` 段的 trace（**只记录真实发生的事**）。

    ⚠️ **不伪造**：仅在本次真的经过意图门禁判定时调用。
    `stage` 取值：
    - `needs_clarification` —— 门禁要求澄清（未采集、未分析、未综合）
    - `retrieval_allowed`   —— 门禁放行，允许采集
    """
    out: Dict[str, Any] = {
        "stage": str(stage or ""),
        "passed": bool(passed),
        "brief_status": str(brief_status or ""),
    }
    if question:
        out["question"] = str(question)
    return out


def _input_fingerprint(
    session: Dict[str, Any],
    note_ids: Sequence[str],
) -> str:
    """计算本次研究的**输入指纹**。

    ## 用途（幂等边界）

    旧结果的复用**必须**基于「输入是否变化」，**不是**「结果是否存在」：

    | 情况 | 指纹 | 行为 |
    |---|---|---|
    | brief 需求 / `material_mode` 变了 | 变 | **重新综合**（旧结果不再复用） |
    | `material_refs.note_ids` 变了 | 变 | **重新综合** |
    | 输入完全没变 | 不变 | **复用旧结果**（不重复消耗 LLM） |

    ## 参与计算的字段

    | 来源 | 字段 |
    |---|---|
    | `research_brief` | `status` / `subject` / `domain` / `task_goal` / `content_angle` / `search_keywords` / `material_mode` |
    | `intent_pack` | `confirmed_title` / `confirmed_angle` / `kept_sample_note_ids` / `targeted_keywords` |
    | `material_refs` | 去重保序后的 `note_ids` |

    ⚠️ **不**纳入：注释/正文内容、run 内部状态、trace。
    （那些变了不影响「研究什么」，只影响「材料内容」—— 后者由 note_ids 代表。）
    """
    brief = _brief_of(session)
    pack = session.get("intent_pack")
    pack = pack if isinstance(pack, dict) else {}

    # ⚠️ 用「字段名列表」而非逐字段展开 —— 新增 brief 字段时不必改这里，
    #    且列表顺序固定 → 指纹稳定。
    brief_fields = (
        "status",
        "subject",
        "domain",
        "task_goal",
        "content_angle",
        "search_keywords",
        "material_mode",
    )
    pack_fields = (
        "confirmed_title",
        "confirmed_angle",
        "kept_sample_note_ids",
        "targeted_keywords",
    )
    payload = {
        "brief": {k: brief.get(k) for k in brief_fields},
        "intent_pack": {k: pack.get(k) for k in pack_fields},
        "note_ids": list(note_ids),
    }
    blob = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def compute_current_input_fingerprint(session: Dict[str, Any]) -> str:
    """当前研究输入的指纹（**公开入口**）。

    ## 为什么需要这个公开封装

    S6 的新鲜度判定必须在**读取路径**上重算「当前输入指纹」，
    并与研究结果生成时保存的指纹比对。

    - 前端**不**复制指纹算法（会漂移）
    - 其他服务**不**调用私有 `_input_fingerprint`（私有名不该成为跨模块 API）
    - 本函数是「当前输入身份」的**唯一公开入口**，
      内部仍走 `resolve_material_note_ids` + `_input_fingerprint`
      —— 与 `run_research` **完全相同**的计算路径，保证永不漂移。

    ## 与 S4 行为的关系

    `run_research` 内部**仍然**直接调用 `_input_fingerprint`，
    本函数**不改变** S4 的任何调度 / 分支 / 复用规则。
    """
    note_ids = resolve_material_note_ids(session)
    return _input_fingerprint(session, note_ids)


# ── 材料集合解析（§八 规则）───────────────────────────────────────────────


def resolve_material_note_ids(session: Dict[str, Any]) -> List[str]:
    """解析本次研究要用的材料 `note_ids`（**唯一权威来源**）。

    ## 规则（审查裁定）

    | # | 规则 |
    |---|---|
    | 1 | 以 `session.material_refs.note_ids` 为**基础集合**（采集入选集） |
    | 2 | **不**从 `run_store` 拉全量 items 补充 —— 那是「发现简报」的语义 |
    | 3 | `selected_for_writing` **只**表示「是否选入创作」，**不是**研究排除 |
    | 4 | 按**原顺序**去重保序 |
    | 5 | 真正被移除的材料（不在 `note_ids` 里）→ **不参与**研究 |

    ⚠️ `discovery_brief_service.build_run_materials_block` 走的是 **run 全量**
    （其注释明写「不使用 session.material_refs.note_ids（避免 retained 收缩）」）。
    **本函数不得照抄那一点** —— 那是「发现简报」要全貌，
    本函数要尊重用户已有的材料筛选。
    """
    refs = session.get("material_refs")
    if not isinstance(refs, dict):
        return []
    out: List[str] = []
    seen: Set[str] = set()
    for raw in refs.get("note_ids") or []:
        nid = str(raw or "").strip()
        if nid and nid not in seen:
            seen.add(nid)
            out.append(nid)
    return out


def _role_markers(session: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """`note_id` → 角色标记（`crawl_phase` / `selected_for_writing`）。"""
    refs = session.get("material_refs")
    if not isinstance(refs, dict):
        return {}
    out: Dict[str, Dict[str, Any]] = {}
    for n in refs.get("notes") or []:
        if not isinstance(n, dict):
            continue
        nid = str(n.get("note_id") or "").strip()
        if nid:
            out[nid] = {
                "crawl_phase": n.get("crawl_phase"),
                "selected_for_writing": bool(n.get("selected_for_writing")),
            }
    return out


# ── 加载材料 ──────────────────────────────────────────────────────────────


def _load_materials(
    note_ids: Sequence[str],
) -> Tuple[List[Any], List[Any], List[str]]:
    """加载 Bundle → `(works, singles, failed_note_ids)`。

    ⚠️ `works` 与 `singles` **必须来自同一批 note_ids** ——
    统计与综合器共用这同一份，口径结构性一致。
    ⚠️ 加载失败的篇**排除**出两个列表（不计入任何统计）。
    """
    from app.services.note_bundle_store import load_bundle
    from app.services.research.research_synthesis import (
        bundle_to_work,
        snapshot_to_single,
    )

    works: List[Any] = []
    singles: List[Any] = []
    failed: List[str] = []
    for nid in note_ids:
        try:
            bundle = load_bundle(nid)
        except Exception:
            bundle = None
        if bundle is None:
            failed.append(nid)
            continue
        try:
            works.append(bundle_to_work(bundle))
            singles.append(snapshot_to_single(bundle))
        except Exception:
            failed.append(nid)
    return works, singles, failed


# ── 评论分析（复用现有能力）───────────────────────────────────────────────


def _ensure_comment_snapshots(
    note_ids: Sequence[str],
    items: Optional[Sequence[Dict[str, Any]]] = None,
) -> Dict[str, int]:
    """对缺快照的笔记补跑评论分析（**复用现有服务**）。

    ⚠️ `sample_cards.enrich_comment_snapshots_for_items` 内部已经：
    - 跳过已有快照（`comment_snapshot is not None` → continue）→ **不重复分析**
    - 受 `COMMENT_ANALYZE_MAX = 20` 约束（默认参数）→ **不绕过预算**
    - 并发执行（ThreadPoolExecutor）

    ⚠️ 本函数**不传** `max_analyze` → 用服务默认值（20）。
    ⚠️ 本函数**不复制**任何分析实现。
    """
    from app.services.research.sample_cards import enrich_comment_snapshots_for_items

    payload = list(items or [])
    if not payload:
        payload = [{"note_id": nid} for nid in note_ids]
    if not payload:
        return {"analyzed": 0, "failed": 0, "skipped": 0, "with_comments_raw": 0}
    try:
        stats = enrich_comment_snapshots_for_items(payload)
    except Exception as exc:  # noqa: BLE001 —— 补跑失败不应中断研究
        logger.warning("[research_topics] 评论快照补跑失败: %s", exc)
        return {"analyzed": 0, "failed": 0, "skipped": 0, "with_comments_raw": 0}
    return {
        "analyzed": int(stats.get("analyzed", 0) or 0),
        "failed": int(stats.get("failed", 0) or 0),
        "skipped": int(stats.get("skipped", 0) or 0),
        "with_comments_raw": int(stats.get("with_comments_raw", 0) or 0),
    }


# ── run 等待（异步、有上限）───────────────────────────────────────────────


async def _await_run(
    run_id: str,
    *,
    timeout_sec: float = AWAIT_RUN_TIMEOUT_SEC,
) -> Tuple[str, Optional[Dict[str, Any]]]:
    """轮询 run 状态直到终态或超时。

    返回 `(status, run_record)`：
    - 终态 → `("done"|"partial"|"failed"|"interrupted", record)`
    - 超时但仍在跑 → `("running", record)`

    ⚠️ **必须**用 `await asyncio.sleep()` —— 不得用 `time.sleep()`
    （会阻塞整个事件循环，导致其它请求卡死）。
    ⚠️ 超时**不是失败** —— 调用方须返回 `running` + `run_id`，
    不得误报失败，也不得丢失后续综合的机会。
    """
    from app.services.research.run_store import load_run

    deadline = time.monotonic() + max(1.0, float(timeout_sec))
    while True:
        record = load_run(run_id)
        status = str((record or {}).get("status") or "").strip().lower()
        if status in _TERMINAL_RUN_STATUSES:
            return status, record
        if time.monotonic() >= deadline:
            return "running", record
        await asyncio.sleep(POLL_INTERVAL_SEC)


# ── 采集（复用现有 run 执行机制）──────────────────────────────────────────


async def _start_crawl(
    session: Dict[str, Any],
    *,
    crawl_fn: Optional[Any] = None,
    keywords_override: Optional[List[str]] = None,
    detail_out: Optional[Dict[str, Any]] = None,
) -> Tuple[Optional[str], Optional[str]]:
    """按 `new_crawl` 启动既有采集流程。

    返回 `(run_id, error)`。

    ⚠️ **复用** `run_executor.submit_crawl_run`：
    - 内部已做意图门禁（`assert_brief_allows_retrieval`）
    - 内部已用 `ResearchBudget` / `XHSCrawler`
    - 同步返回 run 记录，采集在后台 `asyncio.create_task` 执行

    ⚠️ 本函数**不重写采集器**。

    ## `detail_out`（S8 批次 4 · trace 用）

    调用方可传入一个 dict；本函数会把**真实发生的事**写进去：
    - `keyword_source` —— 实际使用的关键词来源
    - `keywords`      —— 实际执行的关键词
    - `gate`          —— 门禁判定结果（**真的跑过门禁**才写）

    ⚠️ **不伪造**：门禁失败（`ClarificationRequired`）时 `gate.passed=False`；
    非门禁原因失败时 `gate` 里记 `stage="unknown"`。
    ⚠️ **不改变**既有返回值签名（仍是 `(run_id, error)`）——
    `detail_out` 是纯**输出**参数，不影响控制流。

    ## 关键词来源（M4 / P4）

    | 来源 | 何时用 | 说明 |
    |---|---|---|
    | `keywords_override` | 补采确认后 | **后端重新读取的那一份**（= 用户看到的） |
    | `research_brief.search_keywords` | 常规 `new_crawl` | 用户最初确认的检索词 |
    | `intent_pack.targeted_keywords` | 上面都为空时 | **回落**（M4）：定向关键词也能进入采集流程 |

    ⚠️ **P4**：实际执行的关键词**必须**与用户看到的完全相同 ——
    回落读的是**持久化**的 `intent_pack.targeted_keywords`，不是调用方现编的词。
    """
    from app.services.research.run_executor import submit_crawl_run

    brief = _brief_of(session)

    # ── M4：关键词来源优先级 ──────────────────────────────────────────
    keywords = [
        str(k).strip() for k in (keywords_override or []) if str(k).strip()
    ]
    keyword_source = "supplement_confirmed" if keywords else ""

    if not keywords:
        keywords = [
            str(k).strip() for k in (brief.get("search_keywords") or []) if str(k).strip()
        ]
        if keywords:
            keyword_source = "research_brief"

    if not keywords:
        # ⚠️ **M4 回落**：brief 没有检索词时，用**已持久化**的定向关键词。
        from app.services.research import research_supplement as sup_mod

        keywords = sup_mod.resolve_supplement_keywords(session)
        if keywords:
            keyword_source = "intent_pack.targeted_keywords"

    if not keywords:
        return None, (
            "research_brief.search_keywords 与 intent_pack.targeted_keywords 均为空，"
            "无法启动采集"
        )

    try:
        from app.models.schemas import SearchCrawlRequest
    except Exception as exc:  # noqa: BLE001
        return None, f"SearchCrawlRequest 不可用: {exc}"

    # ⚠️ 优先传 session 的 `research_brief`（用户已确认的那份）：
    #   - `resolve_research_brief_for_crawl` 会直接用它，**不重复调 LLM**
    #   - `apply_brief_keywords_to_request` 用它的 `search_keywords` 覆盖检索词
    #   - 门禁 `assert_brief_allows_retrieval` 判的是**用户确认过的** brief
    # 仅在 brief 不可用时才退回「纯 keywords」路径。
    brief_obj = None
    if isinstance(brief, dict) and brief:
        try:
            from app.models.schemas import ResearchBrief

            brief_obj = ResearchBrief.model_validate(brief)
        except Exception:
            brief_obj = None

    # ⚠️ 模块 C（P2 · 2.0a）：**清掉 brief 里已注入的 CreatorMemory 痕迹**。
    #    ⚠️ `_brief_of(session)` 读的是**已持久化**的 brief ⇒ 可能**已经带着**
    #    `creator_memory_context` ⇒ 只清 request 上的开关**不够**，
    #    已被注入的上下文会照样进 `material_gate` 的材料筛选。
    #    ⇒ 洞察路径 ⇒ 一律清空；创作路径 ⇒ **原样保留**。
    _session_path = str(session.get("research_path") or "creation").strip().lower() or "creation"
    if brief_obj is not None and _session_path == "insight":
        try:
            from app.services.research.research_path_guard import (
                strip_brief_creation_context,
            )

            brief_obj = strip_brief_creation_context(
                brief_obj, research_path=_session_path
            )
        except Exception:  # noqa: BLE001
            pass

    # ⚠️ **P4 关键**：`apply_brief_keywords_to_request` 会用 brief 的
    #    `search_keywords` **覆盖**请求里的 keywords。
    #    ⇒ 回落词（`intent_pack.targeted_keywords`）必须**写进 brief**，
    #    否则请求里的词会被 brief 的空词列表清掉 ⇒ 采集检索不到任何东西。
    if keyword_source != "research_brief" and keywords:
        if brief_obj is not None:
            brief_obj = brief_obj.model_copy(update={"search_keywords": keywords})
        else:
            # ⚠️ brief 不可用（缺字段 / 校验不过）⇒ 用**显式关键词**合成一份
            #    可用的 brief（`brief_from_explicit_keywords` 不调 LLM）。
            try:
                from app.services.intent_analyzer import brief_from_explicit_keywords

                brief_obj = brief_from_explicit_keywords(keywords)
            except Exception:  # noqa: BLE001
                brief_obj = None

    try:
        payload: Dict[str, Any] = {"keywords": keywords}
        if brief_obj is not None:
            payload["research_brief"] = brief_obj
        # ⚠️ 模块 C（P2 · 2.0a）：**透传研究路径**。
        #    ⚠️ 此前这条路径**根本没传** `research_path` ⇒ 洞察会话走这里时
        #    路径信息丢失（默认 `creation`）⇒ 服务端守卫够不到 ⇒ CreatorMemory
        #    / 参考档案**不会被剥离**。
        #    ⇒ 缺省仍是 `creation` ⇒ **创作路径行为完全不变**。
        payload["research_path"] = str(
            session.get("research_path") or "creation"
        ).strip().lower() or "creation"
        if payload["research_path"] == "insight":
            for _key in (
                "insight_first_collect",
                "insight_per_note_cap",
                "insight_global_cap",
            ):
                _val = session.get(_key)
                if _val is not None:
                    payload[_key] = _val
        request = SearchCrawlRequest(**payload)
    except Exception as exc:  # noqa: BLE001
        return None, f"采集请求构造失败: {exc}"

    # ⚠️ 模块 C（P2 · 2.0a）：**服务层**强制剥离创作参考档案与 CreatorMemory。
    #    ⚠️ 放在**这里**而不是只放在 `/local-crawl` 路由层 ——
    #    因为本路径**绕过**那个路由（自己构造 request）。
    #    ⇒ 洞察路径 ⇒ 参考档案与 CreatorMemory 一律不生效。
    #    ⇒ 创作路径 ⇒ **不做任何赋值** ⇒ 行为与指纹完全不变。
    try:
        from app.services.research.research_path_guard import strip_creation_context

        strip_creation_context(request)
    except Exception:  # noqa: BLE001
        pass

    try:
        record = submit_crawl_run(request, crawl_fn=crawl_fn)
    except Exception as exc:  # noqa: BLE001
        # ⚠️ **S8 批次 4**：门禁失败（`ClarificationRequired`）是**真实**的门禁判定结果，
        #    必须如实记录 —— **不得**把它当成普通失败而丢失门禁信息。
        if detail_out is not None:
            from app.services.research.run_executor import ClarificationRequired

            if isinstance(exc, ClarificationRequired):
                detail_out["gate"] = _gate_trace(
                    stage="retrieval_blocked",
                    passed=False,
                    brief_status=brief_status_of(brief),
                    question=str(exc),
                )
            else:
                detail_out["gate"] = _gate_trace(
                    stage="unknown",
                    passed=False,
                    brief_status=brief_status_of(brief),
                )
            detail_out["keyword_source"] = keyword_source
            detail_out["keywords"] = list(keywords)
        return None, f"采集启动失败: {exc}"

    run_id = str((record or {}).get("run_id") or "").strip()
    if not run_id:
        return None, "采集启动后未拿到 run_id"
    # ⚠️ 记录**实际执行**的关键词来源（诊断用；不是状态来源）。
    try:
        record["keyword_source"] = keyword_source
    except Exception:  # noqa: BLE001
        pass
    # ⚠️ **S8 批次 4**：记录**真实**的门禁放行与实际执行的检索词。
    #    ⚠️ `submit_crawl_run` 内部走 `prepare_gated_request` ⇒ 门禁**确实**跑过
    #    且**通过了**（否则会抛 `ClarificationRequired`，上面已 return）。
    if detail_out is not None:
        detail_out["gate"] = _gate_trace(
            stage="retrieval_allowed",
            passed=True,
            brief_status=brief_status_of(brief),
        )
        detail_out["keyword_source"] = keyword_source
        detail_out["keywords"] = list(keywords)
    return run_id, None


async def _sync_run_materials(session_id: str, run_id: str) -> List[Dict[str, Any]]:
    """把 run 结果并入 `session.material_refs`（**复用** `sync-run-materials` 的语义）。

    ⚠️ 复用 `handoff_store.build_refs_from_run_result` + `merge_material_refs`，
    **不重写**材料合并逻辑。
    ⚠️ 本函数**不删**用户已有材料（等价 `merge=True` 语义）。
    """
    from app.services.research import handoff_store, session_store

    refs, annotated, err = handoff_store.build_refs_from_run_result(run_id)
    if err:
        logger.warning("[research_topics] 材料同步失败: %s", err)
        return []

    sess = session_store.load_session(session_id) or {}
    merged = handoff_store.merge_material_refs(
        sess.get("material_refs"), refs, crawl_phase="exploratory"
    )
    # ⚠️ 模块 C · P4 · A2：阶段状态**按研究路径分流**。
    #    ⚠️ 洞察路径 ⇒ 写 `materials_ready`（**已有枚举值**，不新增状态）。
    #    ⚠️ 创作路径 ⇒ **不写 stage**（保持原行为；创作阶段由路由层
    #       `sync-run-materials` 写 `sample_ready` / `evidence_ready`，
    #       ⚠️ 路由层属创作流程 —— 本次不改动）。
    _path = str(sess.get("research_path") or "creation").strip().lower() or "creation"
    _patch: Dict[str, Any] = {
        "append_run_id": run_id,
        "material_refs": merged,
        "active_run_id": None,
    }
    if _path == "insight":
        _patch["stage"] = "materials_ready"
    try:
        session_store.patch_session(session_id, _patch)
    except Exception as exc:  # noqa: BLE001
        logger.warning("[research_topics] 材料写回失败: %s", exc)
    return list(annotated or [])


# ── run 复用判定（S8 批次 2）──────────────────────────────────────────────


def _find_reusable_run(
    session: Dict[str, Any],
    auth_mod: Any,
    *,
    task_id: str = "",
) -> str:
    """找「本次授权对应、已完成、且材料已同步」的 run。

    ⚠️ **不得**用「`material_refs` 非空」或「`run_ids` 含任意 run」判定 ——
    那是累积去重的历史列表，会把历史轮次的材料误当成本次授权的结果。

    判据见 `research_authorization.run_is_reusable()`：
    ① run 状态是终态且非失败 ② 属于本次授权 ③ note_ids 已并入 material_refs
    ④ **属于本次执行的任务**（S8 批次 2 修正：防跨任务继承）。

    ⚠️ **S8 批次 2 修正**：还必须确认这个 run **属于当前执行的任务** ——
    否则旧任务的 run 会被新任务继承（重新授权 ⇒ 本该新采却不采）。
    """
    auth_run = auth_mod.authorized_run_id(session)
    if not auth_run:
        return ""

    from app.services.research.run_store import load_run

    record = load_run(auth_run)
    if record is None:
        return ""
    status = str((record or {}).get("status") or "").strip().lower()
    if status not in ("done", "succeeded", "partial"):
        return ""

    if not auth_mod.run_is_reusable(
        session, run_id=auth_run, run_status=status, task_id=task_id
    ):
        return ""
    return auth_run


# ── 主流程 ────────────────────────────────────────────────────────────────


async def run_research(
    session_id: str,
    *,
    llm: Optional[Any] = None,
    crawl_fn: Optional[Any] = None,
    await_timeout_sec: float = AWAIT_RUN_TIMEOUT_SEC,
    now: Optional[str] = None,
    task_id: Optional[str] = None,
    supplement_confirmed: bool = False,
    supplement_result_version: str = "",
) -> Dict[str, Any]:
    """执行一次选题研究（后端统一调度入口）。

    ## 参数

    | 参数 | 含义 |
    |---|---|
    | `task_id` | **本次研究请求**的身份（幂等键）。**不是**输入指纹 |
    | `supplement_confirmed` | 用户**明确确认**了本次补采（`False` ⇒ 只产生待确认建议，**不采集**） |
    | `supplement_result_version` | 用户确认时对应的**研究结果版本**（P1 校验） |

    返回：

    ```json
    {
      "status": "done | running | needs_clarification | failed | empty
                | supplement_pending",
      "run_id": "...",
      "research_topics": {...} | null,
      "clarifying_question": "..." | null,
      "supplement": {...} | null,
      "agent_trace": {...},
      "error": "..." | null
    }
    ```
    """
    from app.services.research import session_store

    started = time.perf_counter()
    t0 = now or _utc_now()

    def _finish(status: str, **kwargs: Any) -> Dict[str, Any]:
        trace = dict(kwargs.pop("agent_trace", {}) or {})
        trace.setdefault("session_id", session_id)
        trace.setdefault("started_at", t0)
        trace.setdefault("finished_at", _utc_now())
        trace["duration_ms"] = int((time.perf_counter() - started) * 1000)
        trace.setdefault("path", status)
        # ⚠️ trace 是 best-effort 诊断产物 —— 写入失败**不得**影响研究结果
        try:
            _write_trace(session_id, trace)
        except Exception as exc:  # noqa: BLE001
            logger.warning("[research_topics] trace 写入异常（已忽略）: %s", exc)
        out = {
            "status": status,
            "run_id": kwargs.pop("run_id", None),
            "research_topics": kwargs.pop("research_topics", None),
            "clarifying_question": kwargs.pop("clarifying_question", None),
            "supplement": kwargs.pop("supplement", None),
            "agent_trace": trace,
            "error": kwargs.pop("error", None),
        }
        out.update(kwargs)
        return out

    # ── 0. 加载 session ────────────────────────────────────────────────
    try:
        session = session_store.load_session(session_id)
    except Exception as exc:  # noqa: BLE001
        return _finish("failed", error=f"session 读取失败: {exc}")
    if not session:
        return _finish("failed", error="research session not found")

    brief = _brief_of(session)
    brief_status = str(brief.get("status") or "").strip()

    # ── 1. needs_clarification 门禁（不采集、不分析、不综合、不虚构）──────
    if brief_status == "needs_clarification":
        question = str(
            brief.get("clarifying_question") or brief.get("assistant_reply") or ""
        ).strip()
        return _finish(
            "needs_clarification",
            clarifying_question=question,
            error=None,
            agent_trace=_trace_stub(
                "needs_clarification",
                material_mode=_material_mode(session),
                brief_status=brief_status,
                # ⚠️ **真实门禁记录**（S8 批次 4）：门禁拦下了这次研究
                #    ⇒ 没有采集、没有综合。
                gate=_gate_trace(
                    stage="needs_clarification",
                    passed=False,
                    brief_status=brief_status,
                    question=question,
                ),
            ),
        )

    mode = _material_mode(session)

    # ── 2.5 授权与任务身份（S8 批次 2）─────────────────────────────────
    #
    # ⚠️ **授权 ≠ brief ready**：`brief.status == "ready"` 产生于 preview 请求，
    #    **严格早于**用户点「开始找参考笔记」⇒ 不能作为授权依据。
    #
    # ⚠️ **任务身份 ≠ 输入指纹**：
    #    · 同一任务重试 ⇒ 同一 `task_id` ⇒ 幂等返回原结果
    #    · 用户重新授权相同主题 ⇒ **新** `task_id` ⇒ 正常执行新研究
    #
    # ⚠️ **幂等判定必须在副作用（采集）之前** —— 否则重试仍会重复采集。
    from app.services.research import research_authorization as auth_mod

    requested_task_id = str(task_id or "").strip()
    authorized = auth_mod.has_authorization(session)

    # 2.5a 请求幂等：同一任务重试 ⇒ 直接返回已有结果，**不采集、不综合**
    #
    # ⚠️ **S8 批次 2 修正（实测缺陷）**：
    #    幂等的判据是「**产出这份结果的任务**是不是当前任务」，
    #    **不是**「session 上当前授权的任务是不是当前任务」。
    #
    #    为什么：授权端点会**先**把新 task_id 写到 session 上，
    #    于是「重新授权 ⇒ 新 task_id」之后，session.research_task_id
    #    已经等于**新**任务 —— 若拿它去比，就会把**旧任务**的结果
    #    当成新任务的幂等返回 ⇒ 用户重新授权后看到的仍是旧 Findings。
    #
    #    ⇒ 幂等键 = `research_topics_task_id`（**产出该结果的任务**）。
    existing_result = session.get("research_topics")
    stored_result_task_id = str(session.get("research_topics_task_id") or "").strip()
    # ⚠️ 综合失败（如 LLM 连接错误）的结果**不是**一次成功产出：
    #    即使它记录了归属任务，也不能被「同任务幂等」复用，
    #    否则用户点「重试综合」永远拿回旧的空 Findings。
    result_synthesis_failed = any(
        str(x).startswith("synthesis_parse_error") or str(x) == "synthesis_no_llm"
        for x in (_as_dict(existing_result).get("degraded") or [])
    )
    # ⚠️ **S8 批次 3**：补采确认**不走**这条幂等短路 ——
    #    补采是**同一任务内的新动作**（用户确认后要真正补采 + 重新综合），
    #    若在这里返回旧结果，补采**永远不会发生**。
    if requested_task_id and existing_result and not supplement_confirmed and not result_synthesis_failed:
        if stored_result_task_id:
            # 已知产出任务 ⇒ 必须是**同一个**任务才复用
            is_same_task = stored_result_task_id == requested_task_id
        else:
            # 旧 session（无任务标识）⇒ 退回「session 当前任务」判据
            is_same_task = auth_mod.same_task(session, requested_task_id)
        if is_same_task:
            return _finish(
                "done",
                research_topics=existing_result,
                run_id=auth_mod.authorized_run_id(session) or None,
                error=None,
                agent_trace=_trace_stub(
                    "idempotent_same_task",
                    material_mode=mode,
                    brief_status=brief_status,
                    synthesis={"called": False, "success": True, "reused": True},
                    task_id=requested_task_id,
                    authorized_run_id=auth_mod.authorized_run_id(session),
                ),
            )

    # 2.5b 无授权 ⇒ 不采集、不综合
    # ⚠️ 只有 `reuse`（纯读已有材料）在**已获授权**的前提下才允许直接研究；
    #    未授权时任何模式都不得启动研究 —— 用户还没说「开始」。
    if not authorized:
        return _finish(
            "not_authorized",
            error="用户尚未授权本次研究",
            agent_trace=_trace_stub(
                "not_authorized",
                material_mode=mode,
                brief_status=brief_status,
                synthesis={"called": False, "success": False},
                authorized=False,
            ),
        )

    # ── 2.5d ⚠️ **S8 批次 4.5 · M2-g：第一轮不产生正式 Findings** ────────
    #
    # ## 新产品流程（批次 4.5）
    # | 轮次 | 做什么 | 有正式 Findings 吗？ |
    # |---|---|---|
    # | **第一轮（摸底与方向选择）** | 摸底采集 → 分析素材 → **Agent 给方向** → 用户选方向 | ❌ **不产生** |
    # | **第二轮（定向研究）** | Agent 派生方向性检索词 → 用户确认 → 定向采集 → 正式 Findings | ✅ 产生 |
    #
    # ⚠️ **第一轮的方向卡走独立端点**（`POST /discovery-brief`
    #    → `discovery_brief_service.run_discovery_brief`），
    #    它基于 **run 全量材料块**，**不读** `research_topics.findings`
    #    ⇒ 取消第一轮正式综合**不影响方向卡生成**。
    #
    # ⚠️ **为什么在这里守卫**（后端是权威）：
    #    前端取消调用只是「减少触发」，后端守卫才是「**保证不发生**」。
    #
    # ⚠️ **判据 = 有没有已确认方向**（`intent_pack.confirmed_title/angle`）：
    #    · 没有方向 ⇒ 这是**第一轮** ⇒ 不做正式综合
    #    · 有方向   ⇒ 这是**第二轮** ⇒ 正常综合
    #
    # ⚠️ **不阻断补采闭环**：用户已确认的补采（`supplement_confirmed`）
    #    仍需正常执行 ⇒ 见下方判断。
    #
    # ⚠️⚠️ **补采确认必须放行**（实测踩到的坑）：
    #    补采可能发生在**还没有方向**的时候 ——
    #    用户在第一轮看完样本，发现「证据不足」⇒ Agent 建议补采 ⇒ 用户确认
    #    ⇒ 此时 `intent_pack` **可能还没有 `confirmed_title`**。
    #
    #    ⚠️ 若守卫在这里拦下 ⇒ **补采永远不发生**（批次 3 的整个闭环报废）。
    #    ⇒ 判据必须是「**是第一轮 且 不是补采确认**」。
    #
    # ⚠️ **「仅用已选样本去写稿」的豁免**在 `is_first_round` 内部
    #    （与 `resolve_write_readiness` 同口径）⇒ 此处不再重复判断。
    if not supplement_confirmed and creation_commit.is_first_round(session):
        return _finish(
            "first_round_no_synthesis",
            error=None,
            agent_trace=_trace_stub(
                "first_round_no_synthesis",
                material_mode=mode,
                brief_status=brief_status,
                synthesis={"called": False, "success": False},
                # ⚠️ 如实记录「为什么没综合」—— 不伪造
                reason="first_round_no_direction_confirmed",
            ),
        )

    # 2.5c 任务身份：请求带了新 task_id ⇒ 视为**新任务**（重新授权）
    # ⚠️ 请求没带 task_id（后端自建）⇒ 用当前 session 上的任务身份，
    #    保持同一任务的连续性。
    # ⚠️ **S8 批次 2 修正**：回退时用 `current_task_id()` ——
    #    授权记录是任务身份的权威来源（它记着「本次授权属于哪个任务」）。
    effective_task_id = requested_task_id or auth_mod.current_task_id(session)
    if requested_task_id and not auth_mod.same_task(session, requested_task_id):
        effective_task_id = requested_task_id
    if not effective_task_id:
        effective_task_id = auth_mod.new_task_id()
    try:
        session_store.patch_session(session_id, {auth_mod.TASK_ID_FIELD: effective_task_id})
        session = session_store.load_session(session_id) or session
    except Exception:  # noqa: BLE001
        pass

    # ── 3. 按 material_mode 分流采集（**三种模式语义不同**）──────────────
    #
    # | 模式 | 本次授权要什么 | 本函数做什么 |
    # |---|---|---|
    # | `reuse` | 用已有材料研究 | **不采集** |
    # | `new_crawl` | 采集新材料 | 复用**本次授权已完成的 run**；没有才采一次 |
    # | `reuse_then_supplement` | 先用已有材料研究 | **初次执行不采集**（M9）；补采待批次 3 |
    #
    # ── 2.6 补充研究（补采）判定（S8 批次 3）──────────────────────────
    #
    # ⚠️ **补采必须由用户确认后才发生**（计划 §6.6 改动②）：
    #    · 初次研究只**产生待确认建议** ⇒ **不采集**
    #    · 用户确认后**再次调用** ⇒ 才真正补采
    #
    # ⚠️ 四个不变量（`research_supplement` 模块是唯一判定处）：
    #    P1 版本匹配 / P2 关键词同源 / P3 幂等 / P4 不静默换词
    from app.services.research import research_supplement as sup_mod

    supplement_requested = bool(supplement_confirmed)
    supplement_keywords: List[str] = []
    supplement_reject_reason = ""

    if supplement_requested:
        # ① 幂等（P3）：本次补采已经执行过 ⇒ **不得**重复采集
        #    ⚠️ **必须先于**版本校验 —— 已完成的补采，其建议状态是 `done`
        #    而非 `pending`，若先做版本校验会被误判成「没有待确认建议」。
        if sup_mod.supplement_already_done(session, task_id=effective_task_id):
            supplement_requested = False
            supplement_reject_reason = "supplement_already_done"
        else:
            # ② 用户**明确确认**了补采 ⇒ 校验这次确认是否仍然有效（P1）
            ok, reason = sup_mod.validate_supplement_confirmation(
                session,
                confirmed_result_version=str(supplement_result_version or ""),
                task_id=effective_task_id,
            )
            if not ok:
                supplement_requested = False
                supplement_reject_reason = reason

    if supplement_requested:
        # ③ 关键词来源（P2 / P4）
        #
        # ⚠️ **S8 批次 3 补充 · 阶段 B**：
        #    阶段 A（提议）**不**写 `intent_pack.targeted_keywords`（避免指纹变化
        #    ⇒ 结果提前 stale）。所以此刻 `intent_pack` 里**可能没有**这组词。
        #    ⇒ 权威来源改为**持久化的建议**（`research_supplement.keywords`）——
        #    那正是**用户已经看到的那一份**（展示与执行仍然同源 ⇒ P2）。
        #
        # ⚠️ **回落**：`intent_pack.targeted_keywords` 仍作为**兼容来源**
        #    （既有「无 Findings 时研究后产生建议」的路径，词本就在 `intent_pack` 里）。
        #    两者都取不到 ⇒ `supplement_no_keywords`（**不猜词** ⇒ P4）。
        sup_obj = sup_mod.read_supplement(session)
        proposal_kws = [
            str(k).strip() for k in (sup_obj.get("keywords") or []) if str(k).strip()
        ]
        if proposal_kws:
            supplement_keywords = proposal_kws
        else:
            supplement_keywords = sup_mod.resolve_supplement_keywords(session)
        if not supplement_keywords:
            supplement_requested = False
            supplement_reject_reason = "supplement_no_keywords"

    # ④ 用户**明确要求**了补采，但被拒绝 ⇒ 如实返回，**不静默降级**成普通研究。
    #
    # ⚠️ 计划 §七「不静默降级路径」：用户说「补采」而系统没补 ⇒ 必须说清楚为什么。
    if supplement_confirmed and supplement_reject_reason:
        existing = session.get("research_topics")
        if supplement_reject_reason == "supplement_already_done" and existing:
            # ⚠️ P3：重复提交 ⇒ **幂等返回既有结果**，不启动新补采
            return _finish(
                "done",
                run_id=auth_mod.authorized_run_id(session) or None,
                research_topics=existing,
                error=None,
                agent_trace=_trace_stub(
                    "supplement_idempotent",
                    material_mode=mode,
                    brief_status=brief_status,
                    synthesis={"called": False, "success": True, "reused": True},
                    supplement={"rejected_reason": supplement_reject_reason},
                ),
            )
        return _finish(
            "supplement_rejected",
            error=_SUPPLEMENT_REJECT_MESSAGES.get(
                supplement_reject_reason, "补采请求无法执行"
            ),
            agent_trace=_trace_stub(
                "supplement_rejected",
                material_mode=mode,
                brief_status=brief_status,
                synthesis={"called": False, "success": False},
                supplement={"rejected_reason": supplement_reject_reason},
            ),
        )
    #
    # ⚠️ **M9 修正**：`reuse_then_supplement` 初次执行**必须**先综合已有材料，
    #    **不得**进入采集分支。是否补采由用户决定（补采闭环属批次 3）。
    run_id: Optional[str] = None
    crawl_items: List[Dict[str, Any]] = []
    reusable_run = ""
    # ⚠️ **S8 批次 4**：本函数内**真实**发生的采集 / 门禁记录。
    #    ⚠️ **不伪造** —— 只有真的发生了才写；`reuse` 模式下两者都**不写**。
    crawl_detail: Dict[str, Any] = {}
    gate_detail: Dict[str, Any] = {}
    if supplement_requested:
        # ── S8 批次 3：用户**已确认**的补采 ⇒ 采集**恰好一次** ────────────
        #
        # ⚠️ **必须走独立分支**，不能落进 `new_crawl` 分支 ——
        #    那个分支会找到「本次授权的 run」（初次摸底采集）并复用它，
        #    ⇒ 补采**永远不会发生**。
        #
        # ⚠️ **P2 / P4**：关键词 = 用户看到的那一份
        #    （`supplement_keywords` 来自**持久化的建议**或 `intent_pack`，
        #      见上方 ③ —— 两者都是后端持久化值，**不接受**前端传词）。
        sup_detail: Dict[str, Any] = {}
        run_id, err = await _start_crawl(
            session,
            crawl_fn=crawl_fn,
            keywords_override=supplement_keywords,
            detail_out=sup_detail,
        )
        if err:
            # ⚠️ **采集没能启动 ⇒ 关键词**不写入** `intent_pack`**
            #    （尚未写入 ⇒ 指纹不变 ⇒ 旧结果不会被误判 stale）。
            return _finish(
                "failed",
                error=err,
                agent_trace=_trace_stub(
                    "supplement_crawl_failed",
                    material_mode=mode,
                    brief_status=brief_status,
                    supplement={"requested": True, "keywords": supplement_keywords},
                    # ⚠️ **真实**记录：门禁拦下 / 采集启动失败
                    **({"gate": sup_detail["gate"]} if "gate" in sup_detail else {}),
                    **(
                        {"crawl": _crawl_trace(status="failed", action="started")}
                        if "gate" not in sup_detail
                        else {}
                    ),
                ),
            )
        # ── 阶段 B：把**用户看到的那份词**写入 `intent_pack.targeted_keywords` ──
        #
        # ⚠️ **时机**：在**采集已真正发起之后**才写。
        #    ⇒ 若后续失败，可回滚到旧 `intent_pack`（见下方失败分支）。
        # ⚠️ **写入源**：建议里的词（= 用户所见）⇒ P2/P4 成立。
        # ⚠️ **目的**：让「研究输入」反映本次补采方向 ⇒
        #    重新综合时按新关键词计算指纹，避免旧结果被误复用。
        prev_pack = session.get("intent_pack")
        prev_pack = prev_pack if isinstance(prev_pack, dict) else {}
        new_pack, written_kws = sup_mod.commit_supplement_keywords(
            session, keywords=supplement_keywords
        )
        if written_kws:
            try:
                session_store.patch_session(session_id, {"intent_pack": new_pack})
                session = session_store.load_session(session_id) or session
            except Exception:  # noqa: BLE001
                logger.warning("[research_topics] 补采关键词写入失败（已忽略）")
        # ⚠️ 采集已真正发起 ⇒ 记录**实际**执行的关键词来源与门禁结果
        gate_detail = dict(sup_detail.get("gate") or {})
        crawl_detail = _crawl_trace(
            run_id=run_id or "",
            action="started",
            keyword_source=str(sup_detail.get("keyword_source") or ""),
            keywords=list(sup_detail.get("keywords") or []),
        )
        try:
            session_store.patch_session(
                session_id,
                {
                    "append_run_id": run_id,
                    # ⚠️ 补采 run 记到建议上 ⇒ 重复提交可幂等返回（P3）
                    sup_mod.SUPPLEMENT_FIELD: {
                        **sup_mod.read_supplement(session),
                        "status": "running",
                        "run_id": run_id,
                        "keywords": list(supplement_keywords),
                        "task_id": effective_task_id,
                    },
                },
            )
            session = session_store.load_session(session_id) or session
        except Exception:  # noqa: BLE001
            pass
    elif mode in ("new_crawl", "reuse_then_supplement"):
        # ③-a 先找「本次授权对应的、已完成且材料已同步的 run」
        reusable_run = _find_reusable_run(session, auth_mod, task_id=effective_task_id)
        if reusable_run:
            # ⚠️ 前端已完成的**本次授权**采集 ⇒ 复用，**不**再采集
            run_id = reusable_run
            # ⚠️ **S8 批次 4**：复用已有 run，本次**没有发起新采集**
            #    ⇒ `crawl.action="reused"`（**不伪造** started）。
            crawl_detail = _crawl_trace(
                run_id=reusable_run, action="reused", reused=True
            )
            try:
                session_store.patch_session(
                    session_id, {"active_run_id": reusable_run}
                )
            except Exception:  # noqa: BLE001
                pass
        elif mode == "reuse_then_supplement":
            # ⚠️ M9：`reuse_then_supplement` 初次执行 **不采集** ——
            #    直接落到材料解析与综合（用已有材料）。
            # ⚠️ **S8 批次 2 修正**：只取**属于本次任务**的 run ——
            #    否则旧任务的 run 会被新任务继承。
            run_id = (
                auth_mod.authorized_run_id(session)
                if auth_mod.run_belongs_to_task(session, effective_task_id)
                else None
            )
        else:
            # `new_crawl`：本次授权要求采集**恰好一次**。
            #
            # ⚠️ **M1 关键**：只要「本次授权已经关联了 run」，就**绝不**新开采集 ——
            #    哪怕它还没跑完、哪怕材料还没同步。
            #    否则会出现「前端已启动采集 → 后端又采一次」的重复采集。
            #    （`_find_reusable_run` 要求材料已同步，这里放宽到「已关联即可」）
            auth_run = auth_mod.authorized_run_id(session)
            active = str(session.get("active_run_id") or "").strip()
            # ⚠️ **S8 批次 2 修正**：只有**属于本次授权任务**的 run 才可直接接上。
            #    否则旧任务的 run 会被新任务继承 ⇒ 本次要求的新采集从未发生。
            #    ⚠️ 校验用**授权记录的 task_id**（权威锚点），
            #    而不是请求的 task_id —— 授权记录才是「run 属于谁」的依据。
            if auth_run and not auth_mod.run_belongs_to_task(
                session, effective_task_id
            ):
                auth_run = ""
            if auth_run:
                # ⚠️ 本次授权的采集已在进行或已完成 ⇒ 接上它
                run_id = auth_run
                # ⚠️ **S8 批次 4**：前端已发起本次采集 ⇒ 后端只是**接上**
                #    ⇒ `crawl.action="reused"`（如实反映「未新发起」）。
                crawl_detail = _crawl_trace(
                    run_id=auth_run, action="reused", reused=True
                )
                try:
                    session_store.patch_session(session_id, {"active_run_id": auth_run})
                except Exception:  # noqa: BLE001
                    pass
            elif active:
                # ⚠️ 幂等：**接上已有 run**，不重新采集
                run_id = active
                crawl_detail = _crawl_trace(
                    run_id=active, action="reused", reused=True
                )
            else:
                # ⚠️ 本次授权**确实**还没有采集 ⇒ 采集**恰好一次**
                nc_detail: Dict[str, Any] = {}
                run_id, err = await _start_crawl(
                    session, crawl_fn=crawl_fn, detail_out=nc_detail
                )
                if err:
                    return _finish(
                        "failed",
                        error=err,
                        agent_trace=_trace_stub(
                            mode,
                            material_mode=mode,
                            brief_status=brief_status,
                            # ⚠️ **真实**记录：门禁拦下 / 采集启动失败
                            **(
                                {"gate": nc_detail["gate"]}
                                if "gate" in nc_detail
                                else {
                                    "crawl": _crawl_trace(
                                        status="failed", action="started"
                                    )
                                }
                            ),
                        ),
                    )
                # ⚠️ 采集已真正发起 ⇒ 记录**实际**执行的关键词来源与门禁结果
                gate_detail = dict(nc_detail.get("gate") or {})
                crawl_detail = _crawl_trace(
                    run_id=run_id or "",
                    action="started",
                    keyword_source=str(nc_detail.get("keyword_source") or ""),
                    keywords=list(nc_detail.get("keywords") or []),
                )
                try:
                    session_store.patch_session(session_id, {"append_run_id": run_id})
                except Exception:  # noqa: BLE001
                    pass
                # ⚠️ 本次授权现在关联到这个 run ⇒ 后续重试**不会**再采集
                # ⚠️ 同时记录 run 的**归属任务**（复用时据此校验）
                try:
                    auth_rec = auth_mod.read_authorization(session)
                    auth_rec[auth_mod.AUTH_RUN_FIELD] = run_id
                    auth_rec[auth_mod.AUTH_RUN_OWNER_FIELD] = effective_task_id
                    session_store.patch_session(
                        session_id, {auth_mod.AUTH_FIELD: auth_rec}
                    )
                except Exception:  # noqa: BLE001
                    pass

    # 等待采集完成（异步、有上限）
    # ⚠️ `reuse_then_supplement` 初次执行**没有**待等待的 run ⇒ 跳过等待
    # ⚠️ **S8 批次 3**：补采的 run **必须**等待 ——
    #    它不属于「初次执行没有 run」那个例外。
    should_await = bool(run_id) and not (
        mode == "reuse_then_supplement"
        and not reusable_run
        and not supplement_requested
    )
    if should_await:
        run_status, run_rec = await _await_run(run_id, timeout_sec=await_timeout_sec)

        # ⚠️ **S8 批次 4**：把 run 的**真实**终态写回 `crawl` 段。
        #    ⚠️ **不伪造** —— 只改 `status`，`action` 保持真实来源
        #    （started = 本次发起 / reused = 复用已有）。
        if crawl_detail:
            crawl_detail["status"] = str(run_status or "")

        if run_status == "running":
            # ⚠️ 超时但仍在跑 → 返回 running + run_id（**不误报失败**）
            try:
                session_store.patch_session(session_id, {"active_run_id": run_id})
            except Exception:  # noqa: BLE001
                pass
            return _finish(
                "running",
                run_id=run_id,
                error=None,
                agent_trace=_trace_stub(
                    mode,
                    material_mode=mode,
                    brief_status=brief_status,
                    run_status=run_status,
                    supplement=(
                        {"requested": True, "keywords": supplement_keywords}
                        if supplement_requested
                        else None
                    ),
                    **({"crawl": crawl_detail} if crawl_detail else {}),
                    **({"gate": gate_detail} if gate_detail else {}),
                ),
            )

        if run_status in ("failed", "interrupted"):
            # ⚠️ 补采失败 ⇒ 建议**退回 pending**（用户可重试）
            if supplement_requested:
                # ⚠️ **S8 批次 3 补充 · 安全回滚**：
                #    采集失败 ⇒ **新结果不会产生** ⇒ 旧结果**必须仍然可用**。
                #    但阶段 B 已经把新关键词写进了 `intent_pack` ⇒
                #    输入指纹已变 ⇒ 旧结果会被误判为 `stale` ⇒
                #    **用户会失去对原有 Findings 的正常查看与使用能力**。
                #    ⇒ 这里把 `intent_pack` 回滚到**补采前**的那一份，
                #      恢复指纹 ⇒ 旧结果重新可用。
                #    ⚠️ 仅在**尚未产生新结果**时回滚（本分支即如此）。
                if written_kws:
                    try:
                        session_store.patch_session(
                            session_id, {"intent_pack": prev_pack}
                        )
                        session = session_store.load_session(session_id) or session
                    except Exception:  # noqa: BLE001
                        logger.warning(
                            "[research_topics] 补采失败后回滚 intent_pack 失败（已忽略）"
                        )
                try:
                    session_store.patch_session(
                        session_id,
                        {
                            sup_mod.SUPPLEMENT_FIELD: {
                                **sup_mod.read_supplement(session),
                                "status": "pending",
                                "run_id": "",
                                "last_error": f"采集未完成（status={run_status}）",
                            }
                        },
                    )
                except Exception:  # noqa: BLE001
                    pass
            return _finish(
                "failed",
                run_id=run_id,
                error=f"采集未完成（status={run_status}）",
                agent_trace=_trace_stub(
                    mode,
                    material_mode=mode,
                    brief_status=brief_status,
                    run_status=run_status,
                    **({"crawl": crawl_detail} if crawl_detail else {}),
                    **({"gate": gate_detail} if gate_detail else {}),
                ),
            )

        # 采集完成（或 partial）→ 同步材料
        crawl_items = await _sync_run_materials(session_id, run_id)
        try:
            session = session_store.load_session(session_id) or session
        except Exception:  # noqa: BLE001
            pass

        # ⚠️ 补采完成 ⇒ 建议标记为 done + 轮数 +1（P3 / 单轮上限）
        if supplement_requested:
            try:
                session_store.patch_session(
                    session_id,
                    {
                        sup_mod.SUPPLEMENT_FIELD: {
                            **sup_mod.read_supplement(session),
                            "status": "done",
                            "run_id": run_id,
                            "keywords": list(supplement_keywords),
                            "task_id": effective_task_id,
                        },
                        sup_mod.SUPPLEMENT_ROUNDS_FIELD: sup_mod.supplement_rounds(
                            session
                        )
                        + 1,
                    },
                )
                session = session_store.load_session(session_id) or session
            except Exception:  # noqa: BLE001
                pass

    # ── 4. 解析材料集合 ────────────────────────────────────────────────
    note_ids = resolve_material_note_ids(session)
    if not note_ids:
        return _finish(
            "empty",
            run_id=run_id,
            error="本次研究没有可用材料",
            agent_trace=_trace_stub(
                mode, material_mode=mode, brief_status=brief_status
            ),
        )

    # ── 4.1 幂等：按**输入指纹**判定旧结果是否仍有效 ──────────────────
    #
    # ⚠️ **不能**只看「有没有 research_topics」——
    #    用户补充材料 / 改了研究需求后，旧结果已不对应当前输入，
    #    直接返回会让用户永远看到旧结论。
    #
    #    指纹相同 → 复用（不重复消耗 LLM）
    #    指纹不同 → **重新综合**（旧结果被覆盖）
    #
    # ⚠️ **S8 批次 2：指纹相同 ≠ 可以复用** ——
    #    用户**重新授权**相同主题时，指纹也相同，但那是**新任务**，
    #    必须真正执行新研究（不得把旧 Findings 的复用误报为新研究已完成）。
    #    ⇒ 复用还要求「产出该结果的任务」就是当前任务。
    current_fp = _input_fingerprint(session, note_ids)
    stored_fp = str(session.get("research_topics_input_fingerprint") or "").strip()
    stored_task_id = str(session.get("research_topics_task_id") or "").strip()
    existing = session.get("research_topics")
    reuse_allowed = False
    if existing and stored_fp and stored_fp == current_fp:
        if stored_task_id:
            # 已知产出任务 ⇒ 必须是**同一个**任务才复用
            reuse_allowed = stored_task_id == effective_task_id
        else:
            # 旧 session（无任务标识）：仅当请求**未**显式指定新任务时才复用
            # ⚠️ 显式指定 task_id ⇒ 用户发起了新任务 ⇒ 必须真正执行
            reuse_allowed = not requested_task_id
    if reuse_allowed:
        return _finish(
            "done",
            research_topics=existing,
            error=None,
            agent_trace=_trace_stub(
                "reused_existing_result",
                material_mode=mode,
                brief_status=brief_status,
                synthesis={"called": False, "success": True, "reused": True},
                input_fingerprint=current_fp,
                task_id=effective_task_id,
            ),
        )
    # ⚠️ 旧 session 无指纹（历史数据）或指纹已变 → 走重新综合路径。
    #    重新综合后会写回新指纹，下次同样输入即可复用。

    # ── 5. 评论分析：已有快照复用，缺的补跑（复用现有服务）─────────────
    comment_stats = _ensure_comment_snapshots(note_ids, items=crawl_items or None)

    # ── 6. 加载材料（works / singles 同一批）──────────────────────────
    works, singles, failed_ids = _load_materials(note_ids)
    if not works:
        return _finish(
            "empty",
            run_id=run_id,
            error="材料加载后为空",
            agent_trace=_trace_stub(
                mode,
                material_mode=mode,
                brief_status=brief_status,
                materials={
                    "requested_note_ids": len(note_ids),
                    "loaded_ok": 0,
                    "load_failed": len(failed_ids),
                    "failed_note_ids": failed_ids[:20],
                    "source": "session_material_refs",
                },
                comment_analysis={
                    "mode": "supplemented" if comment_stats.get("analyzed") else "reused",
                    "reused": 0,
                    "supplemented": int(comment_stats.get("analyzed", 0) or 0),
                },
                input_fingerprint=current_fp,
            ),
        )

    # ── 7. 统计（与综合器共用同一份 works / singles）─────────────────
    from app.services.research.research_synthesis import (
        build_research_topics_result,
        compute_scope_comment_stats,
        synthesize_findings,
    )

    scope_stats = compute_scope_comment_stats(works, singles)

    # ── 8. 综合器：先验证非空 → 再创建并注入 LLM → 整批 1 次 ──────────
    allowed: Set[str] = {w.note_id for w in works}
    created_at = _utc_now()
    synthesis_llm = llm if llm is not None else _build_llm()

    # ⚠️ **S8 批次 4.5 · P1「方向进综合」**（2026-12-01）：
    #    把**用户已确认的方向**传给综合器 ⇒ 第二轮 Findings 遵守该方向。
    #
    # ⚠️ **方向来源**：`creation_commit.direction_of(session)` ——
    #    `intent_pack.confirmed_title`（优先）/ `confirmed_angle`，
    #    与「写稿已就绪」判据**同源**（口径一致，不引第二套）。
    #
    # ⚠️ **无方向 ⇒ 空串 ⇒ 综合行为完全不变**（第一轮 / 老会话）。
    # ⚠️ 守卫在**上方**已拦掉「第一轮无方向」的正式综合 ⇒
    #    走到这里时通常已有方向；但仍以实际取值为准，**不假设**。
    _direction = creation_commit.direction_of(session)

    findings, obs, summary = synthesize_findings(
        works=works,
        singles=singles,
        allowed_note_ids=allowed,
        created_at=created_at,
        llm=synthesis_llm,
        direction=_direction,
    )

    degraded: List[str] = []
    # ⚠️ 只有「综合调用/解析失败」才算 synthesis_failed（可重试）。
    #    普通降级（如 summary_missing）不算失败，仍走正常完成写回。
    synthesis_failed = False
    if not obs.get("llm_called"):
        degraded.append("synthesis_no_llm")
        synthesis_failed = True
    if obs.get("parse_error"):
        degraded.append("synthesis_parse_error:" + str(obs.get("parse_error")))
        synthesis_failed = True

    # ⚠️ **2026-12-02（E3 修复）**：`summary` 不再硬编码空串。
    # ⚠️ 此前 LLM 明明产出了总体概括（`ResearchSynthesisOut.summary`），
    #    但综合器只返回 `(findings, obs)` ⇒ 概括被丢弃；此处又写死 `""`
    #    ⇒ 结果里永远显示「本次研究未生成总体概括」+ `summary_missing`。
    # ⚠️ 现在**原样透出**；空串时下游自会写提示 + `degraded: summary_missing`。
    result = build_research_topics_result(
        findings=findings,
        summary=summary,
        keywords=[str(k).strip() for k in (brief.get("search_keywords") or [])],
        total_candidates=len(note_ids),
        notes_used=len(works),
        comments_analyzed=int(scope_stats.get("comments_shown") or 0),
        comments_reused=len(singles),
        degraded=degraded,
        note_ids_used=sorted(allowed),
        claims_coverage_state=str(obs.get("claims_coverage_state") or "not_applicable"),
        claims_coverage_summary=obs.get("claims_coverage_summary"),
        comments_analyzed_lower_bound=scope_stats.get("comments_analyzed_lower_bound"),
        comments_shown=scope_stats.get("comments_shown"),
        created_at=created_at,
    )

    # ── 9. 写 session ─────────────────────────────────────────────────
    # ⚠️ 统一用 **JSON 可序列化的 dict**：
    #   - session_store 走 json.loads / json.dumps
    #   - API 响应模型 `research_topics` 是 Optional[Dict]
    #   - trace 也只记录元数据
    #
    # ⚠️ **同时写入输入指纹** —— 下次同输入才能复用本结果；
    #    输入变了（补材料 / 改需求）→ 指纹不同 → 重新综合。
    result_dict = result.model_dump(mode="json")
    # ⚠️ **S8 批次 3（M6）**：本次结果的版本标识**先算出来** ——
    #    补采建议要**关联**这个版本（P1：用户确认的是「当时那份结果」）。
    new_result_version = secrets.token_urlsafe(12)
    if synthesis_failed:
        # ⚠️ 综合调用 / 解析失败（如 LLM 连接错误）⇒ **不写**产出任务与指纹，
        #    也不标 deep_dive_done：这次只是「没综合出来」，不是「已完成这轮研究」。
        #    ⇒ 用户点「重试综合」时同一任务能真正重跑，而不是被幂等短路。
        patch = {
            "research_topics": result_dict,
            "research_topics_result_version": new_result_version,
        }
        # ⚠️ 旧会话若存有上一次成功的 deep_dive 标记，综合失败时**不**保留
        #    （否则会拿旧的成功标记允许写稿，掩盖这次失败）。
        if creation_commit.direction_of(session):
            patch[creation_commit.DEEP_DIVE_FIELD] = {}
    else:
        patch = {
            "research_topics": result_dict,
            "research_topics_input_fingerprint": current_fp,
            # S8 批次 2：记录**产出该结果的任务身份**。
            # ⚠️ 用途：区分「同一任务的重复提交」（可复用）
            #         与「用户重新授权相同主题」（必须真正重新研究）。
            # ⚠️ 与结果、指纹在**同一次** Session 更新中写入（原子）。
            "research_topics_task_id": effective_task_id,
            # S6：本次研究结果的**版本标识**（随机、不透明）。
            # ⚠️ 与结果、指纹在**同一次** Session 更新中写入（原子）。
            #    每次真正产生新结果都换新版本 —— 即使输入指纹完全相同，
            #    因为它标识的是「这一份研究结果」而非「这组输入」。
            #    复用旧结果的路径在更早处 return，不会走到这里 → 版本不变。
            "research_topics_result_version": new_result_version,
            # ── S8 批次 4.5 · M2-a：写稿就绪标记 ──────────────────────
            # ⚠️ **只在本轮真的产生了新结果时写**（本分支 = 刚综合完）。
            # ⚠️ **绑定当前任务 + 当前方向** ⇒ 换方向 / 换任务 ⇒ 标记失效。
            # ⚠️ **无方向时不写** —— 第一轮不该有写稿资格。
            **(
                {
                    creation_commit.DEEP_DIVE_FIELD: creation_commit.mark_deep_dive_done(
                        task_id=effective_task_id,
                        direction=creation_commit.direction_of(session),
                        result_version=new_result_version,
                        completed_at=created_at,
                    )
                }
                if creation_commit.direction_of(session)
                else {}
            ),
        }
    try:
        session_store.patch_session(session_id, patch)
        session = session_store.load_session(session_id) or session
    except Exception as exc:  # noqa: BLE001
        logger.warning("[research_topics] 研究结果写回失败: %s", exc)

    # ── 10. 证据不足 → **产生待确认的补采建议**（**不自动补采**）───────
    #
    # ⚠️ **S8 批次 3（计划 §6.6 改动② 后半段）**：
    #    这里**只**记录「建议补什么」，**绝不**启动采集。
    #    用户确认后**再次调用** `run_research(supplement_confirmed=True)` 才补采。
    #
    # ⚠️ **关键词来源唯一**：`intent_pack.targeted_keywords`（P2 / P4）。
    #    没有这组词 ⇒ **不产生建议**（不猜、不用 LLM 的单串建议顶替）。
    supplement_suggested = False
    supplement_payload: Optional[Dict[str, Any]] = None
    propose_keywords = sup_mod.resolve_supplement_keywords(session)
    if not synthesis_failed and not findings:
        supplement_suggested = mode in ("new_crawl", "reuse_then_supplement")
    if supplement_suggested and propose_keywords:
        if not sup_mod.supplement_round_limit_reached(session):
            proposal = sup_mod.build_supplement_proposal(
                keywords=propose_keywords,
                result_version=new_result_version,
                task_id=effective_task_id,
                gap_note="本轮证据不足，可按建议方向补采。",
            )
            try:
                session_store.patch_session(
                    session_id, {sup_mod.SUPPLEMENT_FIELD: proposal}
                )
                session = session_store.load_session(session_id) or session
            except Exception:  # noqa: BLE001
                pass
            supplement_payload = proposal

    return _finish(
        "done",
        run_id=run_id,
        research_topics=result_dict,
        supplement=supplement_payload,
        error=None,
        agent_trace=_trace_stub(
            mode,
            material_mode=mode,
            brief_status=brief_status,
            materials={
                "requested_note_ids": len(note_ids),
                "loaded_ok": len(works),
                "load_failed": len(failed_ids),
                "failed_note_ids": failed_ids[:20],
                "source": "session_material_refs",
                "role_markers": _role_markers(session),
            },
            comment_analysis={
                "mode": "supplemented" if comment_stats.get("analyzed") else "reused",
                "reused": len(singles) - int(comment_stats.get("analyzed", 0) or 0),
                "supplemented": int(comment_stats.get("analyzed", 0) or 0),
                "failed": int(comment_stats.get("failed", 0) or 0),
            },
            synthesis={
                "called": bool(obs.get("llm_called")),
                "success": bool(obs.get("llm_called")) and not obs.get("parse_error"),
                "finding_count": len(findings),
                "error": obs.get("parse_error"),
                "duration_ms": obs.get("duration_ms"),
            },
            scope_stats={
                "comments_analyzed_lower_bound": scope_stats.get(
                    "comments_analyzed_lower_bound"
                ),
                "comments_shown": scope_stats.get("comments_shown"),
            },
            supplement_suggested=supplement_suggested,
            supplement={
                "proposed": bool(supplement_payload),
                "keywords": list(propose_keywords) if supplement_payload else [],
                "result_version": new_result_version,
                "rejected_reason": supplement_reject_reason,
            },
            input_fingerprint=current_fp,
            # ⚠️ **S8 批次 4**：把**真实**的采集 / 门禁执行记录写进 trace。
            #    ⚠️ `reuse` 模式下两者**都不写**（本次确实没采集、没过门禁）。
            **({"crawl": crawl_detail} if crawl_detail else {}),
            **({"gate": gate_detail} if gate_detail else {}),
        ),
    )


def _build_llm():
    """创建综合器用的 LLM（注入式；**不在**本模块内做隐式调用时机决策）。

    ⚠️ 与 `discovery_brief_service._build_llm` 同一模式：
    `ChatOpenAI` + `settings`，`base_url` 可选。
    """
    from langchain_openai import ChatOpenAI

    from app.core.config import settings

    kwargs: Dict[str, Any] = {
        "model": settings.openai_model,
        "temperature": 0.3,
        "api_key": settings.openai_api_key or "empty",
    }
    if settings.openai_base_url:
        kwargs["base_url"] = settings.openai_base_url
    return ChatOpenAI(**kwargs)
