"""S5：研究结果读取服务（面向用户的语义层）。

## 本模块负责

1. **读研究结果** —— 把 `session.research_topics`（后端内部契约）翻译成
   **面向用户**的结构（发现 / 依据 / 反例 / 局限）。
2. **判研究状态** —— 只依赖 **Session + Run 的可靠持久化数据**，
   **不**依赖 `agent_trace`（best-effort 诊断产物，写入失败不影响研究）。
3. **证据下钻** —— 用户点击某条证据 → 回到原始材料核实。
4. **用户选择的读写** —— 与 `research_topics` **物理分离**。

## 明确不做

- ❌ 不修改 S3 综合器 / Prompt / Module B
- ❌ 不修改 S4 编排服务
- ❌ 不重写 Bundle 加载、文本匹配（复用既有函数）
- ❌ 不引入通用缓存 / 版本管理框架
- ❌ 不暴露 `agent_trace`、输入指纹（仅内部校验用）、`claims_coverage_*`

## 关键边界（不可放松）

### 1. 证据定位按 `kind` 限定来源（**不跨类型 fallback**）

| `kind` | 只搜 | 不允许 |
|---|---|---|
| `body` | `NoteBundle.raw_content` | 命中评论 |
| `comment` | `NoteBundle.comments_raw` | 命中正文 |

⚠️ **不跨类型补救**：正文找不到就返回 `unmatched`，**不去评论里猜**。

⚠️ `kind` 的可信度：`ResearchEvidenceRef.kind` 是
**S3 证据校验链路（`module_b_evidence.verify_raw_evidence`）的实际来源**——
该链路按 kind 优先匹配、失败时改写为另一类型并标注，
因此 `kind` 记录的是**实际来源**，不是模型声称的类型。

### 2. 归属边界（如实告知，不得省略）

- `comment_id_available = false` —— 采集层未保留真实评论 ID
- `attribution_verified = false` —— 选题研究**不能**验证采集期评论归属
- `source_index` 是 `comments_raw` 的**顺序位置**，**不是**平台评论 ID
- 「摘录唯一命中」**不等于**「定位到了某条具体评论」

### 3. 状态判定的能力边界

S4 **未持久化** `needs_clarification` / `empty` / `failed`（只在 POST 响应里）。
本模块据此**如实披露**，不假装知道：

| 状态 | 判定依据 | 置信度 |
|---|---|---|
| `done` / `degraded` | `session.research_topics` 存在 | certain |
| `needs_clarification` | `research_brief.status` | certain |
| `running` | `active_run_id` → run 状态 ∈ {queued, running} | certain |
| `failed` | 关联 run 状态 ∈ {failed, interrupted} | certain |
| `not_started` | **有明确证据**证明从未发起 | certain |
| `unknown` | 无结果 + 无活动 run + brief ready → **无法区分** | unknown |

⚠️ **绝不**把「无结果 + 无活动 Run」自动判成 `not_started` ——
它可能是「发起了但没结果」。

### 4. 用户选择绑定研究结果版本（S6）

**版本优先，指纹兜底**：

| 当前结果版本 | 选择记录版本 | 判定 |
|---|---|---|
| V2 | V2 | 有效 |
| V2 | V1 | 无效（过期） |
| V2 | **缺失** | **无效**（不得靠指纹蒙混） |
| 缺失 | 缺失 | 唯一允许回退指纹判断的情形 |

- 读：绑定不匹配 → **返回空选择**
- 写：五项校验任一不过 → **409**，不保存任何内容
- 版本或指纹变化 → `session_store.update_session_if` 在**同一把锁内**物理清空旧选择

⚠️ 校验与写入在**同一把锁**内执行（`update_session_if`）→ 无 TOCTOU 窗口。
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from app.models.schemas import (
    EvidenceDrilldownResponse,
    ResearchFindingSelection,
    ResearchFindingsSelectionRequest,
    ResearchNoteDetail,
    ResearchNoteIndexItem,
    ResearchNoteIndexResponse,
    ResearchStatusResponse,
    ResearchTopicsReadResponse,
    UserEvidence,
    UserFinding,
    UserScope,
    UserSelection,
)
from app.services.evidence_text import (
    excerpt_in_text as _excerpt_in_text,
    normalize_text,
)
from app.services.note_bundle_store import load_bundle
from app.services.research import session_store
from app.services.research.run_store import (
    ACTIVE_STATUSES,
    TERMINAL_STATUSES,
    load_result,
    load_run,
)

#: 上下文返回条数（前后各 N 条）—— 不返回完整评论列表
_CONTEXT_LIMIT = 2

#: `evidence_strength` → 用户可读标签
_EVIDENCE_LABELS = {
    "strong": "证据充分",
    "medium": "证据一般",
    "weak": "证据较弱",
}

#: `kind` → 用户可读标签
_KIND_LABELS = {
    "fact": "事实",
    "observation": "观察",
    "hypothesis": "推测",
}


# ── 内部工具 ────────────────────────────────────────────────────────────


def _as_dict(value: Any) -> Dict[str, Any]:
    """dict / Pydantic 对象 → dict。"""
    if isinstance(value, dict):
        return dict(value)
    dump = getattr(value, "model_dump", None)
    if callable(dump):
        return dict(dump(mode="json"))
    return {}


def _note_meta(note_id: str) -> Dict[str, Any]:
    """笔记元信息（**不含正文与评论**）。"""
    bundle = load_bundle(note_id)
    if bundle is None:
        return {}
    meta = getattr(bundle, "meta_metrics", None)
    return {
        "title": bundle.title or "",
        "author": bundle.author or "",
        "url": bundle.url,
        "metrics": {
            "likes": int(getattr(meta, "likes", 0) or 0),
            "collects": int(getattr(meta, "collects", 0) or 0),
            "comments": int(getattr(meta, "comments", 0) or 0),
        },
    }


def _evidence_locator(
    finding_id: str,
    evidence: Dict[str, Any],
) -> str:
    """生成服务端定位标识。

    - `evidence_id` 存在 → 直接沿用（**优先**）
    - 缺失 → 由 `(finding_id, note_id, kind, excerpt)` 生成

    ⚠️ 不修改 S3 证据 Schema —— locator 只存在于 S5 的读取 DTO。
    """
    eid = str(evidence.get("evidence_id") or "").strip()
    if eid:
        return eid
    payload = "|".join(
        [
            str(finding_id or ""),
            str(evidence.get("note_id") or ""),
            str(evidence.get("kind") or ""),
            normalize_text(str(evidence.get("excerpt") or "")),
        ]
    )
    return "loc_" + hashlib.sha1(payload.encode("utf-8")).hexdigest()[:16]


def _scope_summary(scope: Dict[str, Any]) -> str:
    """研究范围的用户可读摘要。"""
    notes = int(scope.get("notes_used") or 0)
    comments = scope.get("comments_shown")
    parts = [f"{notes} 篇笔记"]
    if comments is not None:
        parts.append(f"{int(comments)} 条评论")
    return "基于 " + "、".join(parts)


def _read_finding_evidence(
    finding: Dict[str, Any],
    finding_id: str,
    key: str,
    *,
    allowed_note_ids: Optional[Set[str]] = None,
) -> List[UserEvidence]:
    """把一侧证据列翻译为 `UserEvidence`。

    S6：`allowed_note_ids` 非空时，标记每条证据**现在还能不能下钻** ——
    来源笔记已不在当前材料集合中的证据，页面应**禁用**打开动作，
    而不是让用户点下去才失败。
    """
    out: List[UserEvidence] = []
    for raw in finding.get(key) or []:
        ev = _as_dict(raw)
        note_id = str(ev.get("note_id") or "")
        meta = _note_meta(note_id)
        # S6：下钻可用性（服务端仍会独立做成员校验，这里只是**提前告知**）
        drilldown_available = True
        drilldown_note = ""
        if allowed_note_ids is not None and note_id not in allowed_note_ids:
            drilldown_available = False
            drilldown_note = "该材料已不在当前研究范围"
        out.append(
            UserEvidence(
                locator=_evidence_locator(finding_id, ev),
                evidence_id=(str(ev.get("evidence_id")).strip() or None)
                if ev.get("evidence_id")
                else None,
                kind=str(ev.get("kind") or "comment"),
                excerpt=str(ev.get("excerpt") or ""),
                note_id=note_id,
                note_title=str(meta.get("title") or ""),
                note_author=str(meta.get("author") or ""),
                # ⚠️ 只表示「摘录在材料中唯一命中」，**不表示**归属已验证
                matched_in_source=bool(ev.get("verified")),
                drilldown_available=drilldown_available,
                drilldown_note=drilldown_note,
            )
        )
    return out


# ── S6：结果新鲜度 ──────────────────────────────────────────────────────


def _compute_freshness(
    session: Dict[str, Any],
    stored_fingerprint: str,
) -> str:
    """判定研究结果的**新鲜度**（三态）。

    | 状态 | 条件 | 含义 |
    |---|---|---|
    | `fresh` | 有指纹且与当前输入一致 | 结果仍对应当前输入 |
    | `stale` | 有指纹但与当前输入不一致 | 结果对应的是**过去**的那份输入 |
    | `unknown` | **没有**指纹（历史 Session） | **无法判定** |

    ⚠️ **`unknown` 不等于 `fresh`** —— 「无法判断」不能当成「没有过期」。
    这是 S6 明确修正的行为：历史 Session 的结果只能作只读历史参考展示，
    且**不允许**被确认或排除。

    ⚠️ 指纹由 **S4 的公开封装**计算（`compute_current_input_fingerprint`），
    本模块**不复制**指纹算法 —— 保证与 `run_research` 的判定永不漂移。
    """
    stored = str(stored_fingerprint or "").strip()
    if not stored:
        # 没有指纹 → 无法判定（不是 fresh！）
        return "unknown"
    try:
        from app.services.research.research_topics_service import (
            compute_current_input_fingerprint,
        )

        current = str(compute_current_input_fingerprint(session) or "").strip()
    except Exception:  # noqa: BLE001
        # 指纹算不出来 → 无法判定（如实降级，不假装 fresh）
        return "unknown"
    if not current:
        return "unknown"
    return "fresh" if current == stored else "stale"


# ── S7：共享选择解析（读取侧）────────────────────────────────────────────
#
# ⚠️ 提取自 `read_research_topics()` 的内联判定，**语义一字未改**。
#    目的是让「读取研究结果」与「构建 Handoff」共用同一套有效性规则，
#    避免两处各写一套、日后漂移。


def _selection_version_valid(
    selection: Dict[str, Any],
    result_version: str,
    fingerprint: str,
) -> bool:
    """选择记录与当前研究结果的**版本 / 指纹**是否一致（**不含** freshness）。

    ## 判定矩阵（与 `read_research_topics` 原有判定完全一致）
    | 当前结果版本 | 选择记录版本 | 处理 |
    |---|---|---|
    | V2 | V2 | 有效 |
    | V2 | V1 | 无效 |
    | V2 | 缺失 | **无效**（不得仅凭指纹相同继续生效）|
    | 缺失 | 缺失 | 旧数据兼容：回退指纹判断 |

    ⚠️ 指纹回退**仅**在当前 Session 根本没有版本机制时允许。
    """
    sel_version = str(selection.get("result_version") or "").strip()
    if result_version:
        # 有版本机制 → 只有版本完全一致才算有效
        return bool(sel_version) and sel_version == result_version
    # 历史 Session（无版本机制）→ 允许指纹兼容判断
    return bool(fingerprint) and str(
        selection.get("input_fingerprint") or ""
    ) == fingerprint


def resolve_valid_selection(
    session: Dict[str, Any],
) -> Tuple[List[str], str, Optional[str]]:
    """解析**已保存**的用户研究选择（只读）。

    ## 返回
    - `accepted_ids` —— `status == "accepted"` 的 finding_id 列表（保持原始顺序）
    - `selection_status` —— `no_selection` | `no_accepted` | `valid` | `stale`
      | `version_mismatch` | `unknown_result`
    - `error` —— 仅在拒绝时给出错误码
      （`result_version_conflict` / `unknown_finding_id` / `no_research_result`）

    ## ⚠️ 职责边界
    本函数只做**读取侧**有效性判定，**不**做提交校验。
    提交校验（`save_selection()`）保持原样，不为复用而重构。

    ## ⚠️ 执行顺序（**先过滤状态，再校验新鲜度**）
    1. 无 selection 记录 → `no_selection`
    2. 无 `accepted` 项 → `no_accepted`   ← ★过滤在前，**不查新鲜度**
    3. 无 `research_topics` → `unknown_result`
       ⚠️ **此时 `accepted_ids` 仍被保留**（非空）——
       用户已明确接受的发现**不得**因为研究结果缺失而被静默丢弃。
    4. 版本/指纹/freshness 校验 → 不通过则 `stale` / `version_mismatch`
    5. 通过 → `valid`

    ### 为什么过滤必须在前
    若先校验新鲜度，则「只剩 `excluded` 的旧选择」会因研究结果已更新而触发过期拒绝 ——
    但用户**根本没接受任何东西**，不该被拒，也不该让 Handoff 创建失败。

    ### 为什么 accepted 过滤必须**先于** `research_topics` 检查
    `session_store.patch_session()` 契约允许 `research_topics: None`
    （显式清空研究结果），而用户选择与之**物理分离**、**不会**随之清空。
    若先检查 `research_topics` 就返回，`accepted_ids` 恒为空 ——
    调用方无法区分「用户没接受任何东西」与「用户接受了但结果没了」，
    后者会被**静默降级**成「无研究快照的正常 Handoff」。

    ## 复用现有语义
    - 版本 / 指纹：`_selection_version_valid()`（**与 `read_research_topics` 同一份实现**）
    - freshness：`_compute_freshness()`（S6 三态，`unknown` ≠ `fresh`）
    - 指纹算法：S4 的 `compute_current_input_fingerprint()`（**不复制实现**）
    """
    selection = _as_dict(session.get("research_findings_selection"))
    if not selection:
        return [], "no_selection", None

    # ① 先按状态过滤 —— 只有明确 accepted 才算「用户选中」
    accepted_ids: List[str] = []
    for s in (selection.get("selections") or []):
        if not isinstance(s, dict):
            continue
        if str(s.get("status") or "") != "accepted":
            continue
        fid = str(s.get("finding_id") or "").strip()
        if fid and fid not in accepted_ids:
            accepted_ids.append(fid)

    if not accepted_ids:
        # ⚠️ 无 accepted ⇒ **不查新鲜度**（见 docstring「为什么过滤必须在前」）
        return [], "no_accepted", None

    # ② 研究结果是否存在
    # ⚠️ 必须在 accepted 过滤**之后**检查 ——
    #    `session_store` 契约允许 `research_topics: None`，且用户选择与之物理分离。
    #    有 accepted 但无研究结果 ⇒ **保留 accepted_ids**，
    #    交由调用方拒绝（不得静默丢弃用户已明确接受的发现）。
    if not _as_dict(session.get("research_topics")):
        return accepted_ids, "unknown_result", "no_research_result"

    # ③ 版本 / 指纹判定（与 read_research_topics 共用同一份实现）
    fingerprint = str(session.get("research_topics_input_fingerprint") or "").strip()
    result_version = str(session.get("research_topics_result_version") or "").strip()
    if not _selection_version_valid(selection, result_version, fingerprint):
        return (
            accepted_ids,
            "version_mismatch" if result_version else "stale",
            "result_version_conflict",
        )

    # ④ freshness 必须是 fresh（unknown ≠ fresh）
    freshness = _compute_freshness(session, fingerprint)
    if freshness != "fresh":
        return accepted_ids, "stale", "result_version_conflict"

    return accepted_ids, "valid", None


def selection_notes_for(
    session: Dict[str, Any],
    accepted_ids: Sequence[str],
) -> Dict[str, str]:
    """取用户对各条 accepted 发现留下的**非空备注**。

    ⚠️ 键为 `finding_id`，值只保留**非空**备注。
    ⚠️ 只处理 `accepted_ids` 内的发现。
    """
    selection = _as_dict(session.get("research_findings_selection"))
    accepted = set(accepted_ids or [])
    out: Dict[str, str] = {}
    for s in (selection.get("selections") or []):
        if not isinstance(s, dict):
            continue
        fid = str(s.get("finding_id") or "").strip()
        if not fid or fid not in accepted:
            continue
        if str(s.get("status") or "") != "accepted":
            continue
        note = str(s.get("note") or "").strip()
        if note:
            out[fid] = note
    return out


# ── 状态判定 ────────────────────────────────────────────────────────────


def _resolve_status(session: Dict[str, Any]) -> Dict[str, str]:
    """判定研究状态（**只依赖 Session + Run 的可靠持久化数据**）。

    ⚠️ **不读** `agent_trace` —— 它是 best-effort 诊断产物。
    """
    topics = session.get("research_topics")
    brief = _as_dict(session.get("research_brief"))
    brief_status = str(brief.get("status") or "").strip()

    # ① 有结果 → synthesis_failed / degraded / done
    if topics:
        degraded = _as_dict(topics).get("degraded") or []
        # 综合调用/解析失败：可重试；与「结果不完整但仍有发现」的 degraded 区分开。
        if any(
            str(x).startswith("synthesis_parse_error") or str(x) == "synthesis_no_llm"
            for x in degraded
        ):
            return {
                "status": "synthesis_failed",
                "status_source": "session.research_topics.degraded",
                "status_confidence": "certain",
                "capability_note": "",
            }
        if degraded:
            return {
                "status": "degraded",
                "status_source": "session.research_topics.degraded",
                "status_confidence": "certain",
                "capability_note": "",
            }
        return {
            "status": "done",
            "status_source": "session.research_topics",
            "status_confidence": "certain",
            "capability_note": "",
        }

    # ② brief 需澄清（**已持久化**）
    if brief_status == "needs_clarification":
        return {
            "status": "needs_clarification",
            "status_source": "session.research_brief.status",
            "status_confidence": "certain",
            "capability_note": "",
        }

    # ③ 活动 run → running
    active = str(session.get("active_run_id") or "").strip()
    if active:
        run = load_run(active) or {}
        run_status = str(run.get("status") or "").strip()
        if run_status in ACTIVE_STATUSES:
            return {
                "status": "running",
                "status_source": f"run:{active}.status",
                "status_confidence": "certain",
                "capability_note": "",
            }
        if run_status in TERMINAL_STATUSES:
            if run_status in ("failed", "interrupted"):
                return {
                    "status": "failed",
                    "status_source": f"run:{active}.status",
                    "status_confidence": "certain",
                    "capability_note": "",
                }
            # 终态但无结果 → 无法区分（见下 unknown 分支）
        # run 记录不存在 → 继续往下判定

    # ④ 关联 run 里最近一个失败 → failed（**有持久化证据**才算）
    for rid in reversed(list(session.get("run_ids") or [])):
        run = load_run(str(rid or "").strip()) or {}
        run_status = str(run.get("status") or "").strip()
        if run_status in ("failed", "interrupted"):
            return {
                "status": "failed",
                "status_source": f"run:{rid}.status",
                "status_confidence": "certain",
                "capability_note": "",
            }
        if run_status in ACTIVE_STATUSES:
            return {
                "status": "running",
                "status_source": f"run:{rid}.status",
                "status_confidence": "certain",
                "capability_note": "",
            }

    # ⑤ 无结果 + 无活动 run + brief 未澄清
    #    ⚠️ **不能**判成 not_started —— 可能是「发起了但没结果」。
    #    只有在**有明确证据**证明从未发起时才是 not_started。
    if not session.get("run_ids"):
        # 确实没有任何 run 记录 → 从未发起过采集
        # ⚠️ 但仍可能是「研究跑了但没产生 run」（如 brief 已 ready 的纯 reuse 路径）
        #    → 仍属 unknown，见下方说明
        return {
            "status": "unknown",
            "status_source": "session.run_ids(empty)",
            "status_confidence": "unknown",
            "capability_note": (
                "无法区分「尚未发起研究」与「已发起但未产生结果」："
                "S4 未持久化 empty/failed 状态。"
            ),
        }

    return {
        "status": "unknown",
        "status_source": "session.run_ids",
        "status_confidence": "unknown",
        "capability_note": (
            "存在采集记录但无研究结果，无法区分「材料为空」与「研究失败」："
            "S4 未持久化 empty/failed 状态。"
        ),
    }


# ── 读研究结果 ──────────────────────────────────────────────────────────


def read_research_topics(session_id: str) -> ResearchTopicsReadResponse:
    """读取研究结果（面向用户）。"""
    session = session_store.load_session(session_id) or {}
    status_info = _resolve_status(session)

    topics_raw = session.get("research_topics")
    topics = _as_dict(topics_raw)
    fingerprint = str(session.get("research_topics_input_fingerprint") or "").strip()
    result_version = str(session.get("research_topics_result_version") or "").strip()
    # S6：新鲜度三态（fresh / stale / unknown）
    freshness = _compute_freshness(session, fingerprint)

    response = ResearchTopicsReadResponse(
        status=status_info["status"],
        status_source=status_info["status_source"],
        status_confidence=status_info["status_confidence"],
        capability_note=status_info["capability_note"],
        has_result=bool(topics),
        summary=str(topics.get("summary") or ""),
        scope=UserScope(),
        limits=[str(x) for x in (topics.get("limitations") or [])],
        degraded=[str(x) for x in (topics.get("degraded") or [])],
        created_at=str(topics.get("created_at") or ""),
        freshness=freshness,
        result_version=result_version,
    )

    if not topics:
        return response

    scope = _as_dict(topics.get("scope"))
    response.scope = UserScope(
        notes_used=int(scope.get("notes_used") or 0),
        comments_shown=scope.get("comments_shown"),
        summary=_scope_summary(scope),
        sampling=str(scope.get("sampling") or "engagement_order"),
    )

    findings: List[UserFinding] = []
    # S6：证据下钻可用性 —— 来源笔记不在当前材料集合中的证据要提前标记
    allowed_note_ids = _allowed_note_ids(session, topics)
    for raw in topics.get("findings") or []:
        f = _as_dict(raw)
        finding_id = str(f.get("finding_id") or "")
        findings.append(
            UserFinding(
                finding_id=finding_id,
                title=str(f.get("title") or ""),
                finding=str(f.get("finding") or ""),
                why=str(f.get("why") or ""),
                supporting=_read_finding_evidence(
                    f, finding_id, "supporting_evidence", allowed_note_ids=allowed_note_ids
                ),
                counter=_read_finding_evidence(
                    f, finding_id, "counter_evidence", allowed_note_ids=allowed_note_ids
                ),
                limits=str(f.get("limitations") or ""),
                evidence_label=_EVIDENCE_LABELS.get(
                    str(f.get("evidence_strength") or ""), ""
                ),
                type_label=_KIND_LABELS.get(str(f.get("kind") or ""), ""),
                confidence_text=str(f.get("confidence_phrase") or ""),
                next_actions=[str(x) for x in (f.get("next_actions") or [])],
            )
        )
    response.findings = findings

    # ── 用户选择：绑定**研究结果版本**（版本优先，指纹为辅）────────────
    #
    # | 当前结果版本 | 选择记录版本 | 处理 |
    # |---|---|---|
    # | V2 | V2 | 有效 |
    # | V2 | V1 | 无效 |
    # | V2 | 缺失 | **无效**（不得仅凭指纹相同继续生效）|
    # | 缺失 | 缺失 | 旧数据兼容：回退指纹判断 |
    #
    # ⚠️ 指纹回退**仅**在当前 Session 根本没有版本机制时允许。
    selection_raw = session.get("research_findings_selection")
    selection = _as_dict(selection_raw)
    selection_valid = False
    if selection:
        # S7：版本/指纹判定已提取为共享函数（与 Handoff 构建路径同一份实现）。
        # ⚠️ 此处**不**叠加 freshness 检查 —— 与改动前行为完全一致。
        selection_valid = _selection_version_valid(
            selection, result_version, fingerprint
        )
    if selection and selection_valid:
        response.selection = UserSelection(
            selections=[
                ResearchFindingSelection(
                    finding_id=str(s.get("finding_id") or ""),
                    status=str(s.get("status") or "undecided"),
                    note=str(s.get("note") or ""),
                )
                for s in (selection.get("selections") or [])
                if isinstance(s, dict)
            ],
            updated_at=str(selection.get("updated_at") or ""),
        )

    return response


def read_research_status(session_id: str) -> ResearchStatusResponse:
    """读取研究状态（不依赖 trace）。"""
    session = session_store.load_session(session_id) or {}
    info = _resolve_status(session)

    run_id = str(session.get("active_run_id") or "").strip() or None
    run_status = None
    error = None
    if run_id:
        run = load_run(run_id) or {}
        run_status = str(run.get("status") or "") or None
        error = run.get("error")

    return ResearchStatusResponse(
        status=info["status"],
        status_source=info["status_source"],
        status_confidence=info["status_confidence"],
        capability_note=info["capability_note"],
        has_result=bool(session.get("research_topics")),
        run_id=run_id,
        run_status=run_status,
        error=error,
    )


# ── 证据下钻 ────────────────────────────────────────────────────────────


def _match_in_comments(bundle, excerpt: str) -> Optional[Tuple[int, str]]:
    """在 `comments_raw` 中定位摘录（**唯一命中才返回**）。"""
    hits: List[Tuple[int, str]] = []
    for idx, text in enumerate(bundle.comments_raw or []):
        cleaned = (text or "").strip()
        if not cleaned:
            continue
        if _excerpt_in_text(excerpt, cleaned):
            hits.append((idx, cleaned))
    if len(hits) == 1:
        return hits[0]
    if len(hits) > 1:
        return (-1, "")  # 多义标记
    return None


def _match_in_body(bundle, excerpt: str) -> Optional[Tuple[int, str]]:
    """在 `raw_content` 中定位摘录（**唯一命中才返回**）。

    ⚠️ 正文是**单段**文本 → 命中即唯一（不存在「多条正文」）。
    """
    body = (bundle.raw_content or "").strip()
    if not body:
        return None
    if not _excerpt_in_text(excerpt, body):
        return None
    return (0, body)


def _allowed_note_ids(session: Dict[str, Any], topics: Dict[str, Any]) -> set:
    """证据访问范围（归属校验用）—— **宽松口径**。

    = `research_topics.note_ids_used` ∪ `session.material_refs.note_ids`

    ⚠️ **证据权限**用本口径：
    历史研究结果的证据可能引用「当时入选、现已不在当前材料集」的材料，
    用户点旧证据时仍应能读到原文 —— 否则旧结果一刷新就变成死链。

    ⚠️ **材料索引**（当前材料列表）**不**用本口径，
    见 `_current_material_note_ids`。
    """
    allowed = set()
    for nid in topics.get("note_ids_used") or []:
        s = str(nid or "").strip()
        if s:
            allowed.add(s)
    refs = _as_dict(session.get("material_refs"))
    for nid in refs.get("note_ids") or []:
        s = str(nid or "").strip()
        if s:
            allowed.add(s)
    return allowed


def _current_material_note_ids(session: Dict[str, Any], topics: Dict[str, Any]) -> set:
    """**当前**材料集合（材料索引用）—— **严格口径**。

    ## 为什么要与 `_allowed_note_ids` 分开（C 阶段裁定 · Q2）

    | 口径 | 用途 | 语义 |
    |---|---|---|
    | `_allowed_note_ids` | 证据下钻 / 证据可用性标记 | **宽松** —— 允许读到历史结果的证据来源 |
    | `_current_material_note_ids` | **材料索引**（材料抽屉） | **严格** —— 只列当前这一轮的材料 |

    ## 权威来源

    **当前材料 = `session.material_refs.note_ids`**（最终入选材料）。

    这与研究综合器的输入**完全同源** ——
    `research_topics_service.resolve_material_note_ids` 读的也是它 ⇒ 天然一致。

    ⚠️ `research_topics.note_ids_used` 是**某一次研究运行**的记录（历史产物）。
    直接把它并进索引，会让**旧结果的材料重新出现在当前材料列表**里
    —— 用户看到的 ≠ 本轮研究的材料（违反 Q2）。

    ## 「字段缺失」≠「字段明确为空」（C 阶段最终验收）

    历史兼容回退**只在 `material_refs` 完全没有 `note_ids` 字段时**才启用：

    | 持久化形态 | 判定 | 行为 |
    |---|---|---|
    | `material_refs` 缺失 / 非 dict | **字段缺失** | 回退 `topics.note_ids_used`（极老 Session） |
    | `material_refs` 在，但**无** `note_ids` 键 | **字段缺失** | 回退 `topics.note_ids_used`（极老 Session） |
    | `material_refs.note_ids == []` | **明确为空** | **不回退** —— 当前材料集合就是空的 |
    | `material_refs.note_ids` 非空 | — | 用它 |

    ⚠️ **为什么必须区分**：
    `create_session` **总是显式写** `material_refs = {..., "note_ids": [], ...}`，
    且 `sync-run-materials` **不清除** `research_topics`。
    ⇒ 一轮采集若**没有任何入选材料**（`result.items = []`），
    就会出现「`note_ids == []` + 旧 `research_topics.note_ids_used` 非空」的组合。
    若此时回退，**旧研究材料就会重新出现在当前材料索引** ——
    正是 C 阶段要消除的那个问题（输入 ≠ 展示）。

    ⇒ **明确为空 ⇒ 索引为空**（如实反映当前没有材料）；
    **字段缺失 ⇒ 兼容回退**（保护极老 Session 不至于索引全空）。
    """
    refs = _as_dict(session.get("material_refs"))

    # ⚠️ 用「键是否存在」判定，**不是**「值是否为空」——
    #    `note_ids: []` 是「当前明确没有材料」，与「老 Session 没这个字段」语义不同。
    has_note_ids_key = isinstance(refs, dict) and "note_ids" in refs
    current = {
        s
        for s in (str(nid or "").strip() for nid in (refs.get("note_ids") or []))
        if s
    }
    if current:
        return current
    if has_note_ids_key:
        # **明确为空** —— 当前材料集合确实为空，不做历史回退。
        return set()
    # **字段缺失** —— 极老 Session，兼容回退到历史研究记录。
    return {
        s
        for s in (str(nid or "").strip() for nid in (topics.get("note_ids_used") or []))
        if s
    }


def _result_container(session: Dict[str, Any]) -> Tuple[Dict[str, Any], str]:
    """本次会话的**研究结果容器**（按研究路径选择）。

    ## ⚠️ 为什么按路径选，而不是「两份都找」

    | 路径 | 容器 |
    |---|---|
    | `creation` | `session.research_topics` |
    | `insight` | ⛔ **不支持**（洞察证据下钻暂不可用） |

    ⚠️ **按路径选** ⇒ 创作会话的下钻**永远不会**读到洞察报告，
    反之亦然 ⇒ 两条链**物理隔离**。

    ⚠️ **不复制一份下钻实现** —— 定位、唯一匹配、归属校验、
    上下文提取全部**复用**下面的同一段代码。

    ## 返回

    `(容器 dict, 容器名)`；容器不存在时抛 `KeyError`。
    洞察路径抛 `KeyError("insight_evidence_drilldown_unsupported")`：
    旧报告已退出，新报告的下钻尚未开发 ⇒ **明确不支持**，
    既不返回空结果，也**不**回退旧 `exploration_report`。
    """
    path = str(session.get("research_path") or "creation").strip().lower()
    if path == "insight":
        raise KeyError("insight_evidence_drilldown_unsupported")
    topics = _as_dict(session.get("research_topics"))
    if not topics:
        raise KeyError("research_result_not_found")
    return topics, "research_topics"


def drilldown_evidence(
    session_id: str,
    finding_id: str,
    locator: str,
) -> EvidenceDrilldownResponse:
    """证据下钻：回到原始材料核实。

    ## 闸门（全部通过才返回数据）

    ① finding_id ∈ 本次会话研究结果的 findings → 否则 404
       ⚠️ **容器按研究路径选择**（创作 `research_topics`；
         洞察路径**暂不支持**下钻 ⇒ 明确报错，不回退旧报告）。
    ② 在该 finding 的两侧证据中按 locator 定位（**不跨 finding**）→ 否则 404
       ⚠️ **重新计算** locator 并比对 —— 不信任前端传值
    ③ evidence.note_id ∈ 本次研究材料集合 → 否则 403
    ④ Bundle 存在 → 否则 matched=false
    ⑤ 按 kind 限定来源定位（**不跨类型 fallback**）→ 否则 matched=false
    """
    session = session_store.load_session(session_id) or {}
    topics, _container = _result_container(session)

    # ① finding
    target_finding = None
    for raw in topics.get("findings") or []:
        f = _as_dict(raw)
        if str(f.get("finding_id") or "") == str(finding_id or ""):
            target_finding = f
            break
    if target_finding is None:
        raise KeyError("finding_not_found")

    # ② 证据（**只在本 finding 内**）
    target_ev: Optional[Dict[str, Any]] = None
    side = ""
    ambiguous = False
    seen_locators: Dict[str, int] = {}
    for key, side_name in (("supporting_evidence", "supporting"), ("counter_evidence", "counter")):
        for raw in target_finding.get(key) or []:
            ev = _as_dict(raw)
            loc = _evidence_locator(finding_id, ev)
            seen_locators[loc] = seen_locators.get(loc, 0) + 1
            if loc == str(locator or ""):
                if target_ev is None:
                    target_ev = ev
                    side = side_name
                else:
                    ambiguous = True
    if target_ev is None:
        raise KeyError("evidence_not_found")
    if ambiguous or seen_locators.get(str(locator or ""), 0) > 1:
        # ⚠️ 同一 locator 命中多条 → **不猜**
        raise KeyError("evidence_locator_ambiguous")

    note_id = str(target_ev.get("note_id") or "")
    kind = str(target_ev.get("kind") or "comment")
    excerpt = str(target_ev.get("excerpt") or "")

    response = EvidenceDrilldownResponse(
        matched=False,
        finding_id=str(finding_id or ""),
        locator=str(locator or ""),
        side=side,
        kind=kind,
        excerpt=excerpt,
        note_id=note_id,
        capabilities={
            # ⚠️ 采集层未保留真实评论 ID
            "comment_id_available": False,
            # ⚠️ 选题研究**不能**验证采集期评论归属
            "attribution_verified": False,
            "comment_id_note": (
                "采集层未保留真实评论 ID；source_index 是评论在采集结果中的"
                "顺序位置，**不是**平台评论 ID。"
            ),
            "attribution_note": (
                "comment_id 为空时，仅能说明摘录在该笔记的评论集合中唯一命中，"
                "**不能**声称已定位到某条具体评论或归属已验证。"
            ),
        },
    )

    # ③ 归属校验
    if note_id not in _allowed_note_ids(session, topics):
        raise PermissionError("evidence_not_in_research")

    # ④ Bundle
    bundle = load_bundle(note_id)
    if bundle is None:
        response.reason = "bundle_missing"
        return response
    meta = _note_meta(note_id)
    response.note_title = str(meta.get("title") or "")
    response.note_author = str(meta.get("author") or "")
    response.note_url = meta.get("url")
    response.note_metrics = meta.get("metrics") or {}

    # ⑤ 按 kind 限定来源定位（**不跨类型 fallback**）
    if kind == "body":
        hit = _match_in_body(bundle, excerpt)
        if hit is None:
            response.reason = "excerpt_not_located"
            return response
        _idx, matched_text = hit
        response.source_text = matched_text
        response.source_index = 0
    else:
        hit = _match_in_comments(bundle, excerpt)
        if hit is None:
            response.reason = "excerpt_not_located"
            return response
        idx, matched_text = hit
        if idx < 0:
            response.reason = "ambiguous_match"
            return response
        response.source_text = matched_text
        response.source_index = idx
        comments = [
            (t or "").strip()
            for t in (bundle.comments_raw or [])
            if (t or "").strip()
        ]
        response.before = comments[max(0, idx - _CONTEXT_LIMIT):idx]
        response.after = comments[idx + 1: idx + 1 + _CONTEXT_LIMIT]

    response.matched = True
    return response


# ── 用户选择的写入 ──────────────────────────────────────────────────────


def save_selection(
    session_id: str,
    selection: ResearchFindingsSelectionRequest,
) -> Dict[str, Any]:
    """保存用户选择。

    ## 五项校验（**全部**通过才写，任一不过 → 拒写，不保存任何内容）

    | # | 校验 | 不过时的错误码 → HTTP |
    |---|---|---|
    | 1 | 提交的 `result_version` == 当前研究结果版本 | `result_version_conflict` → **409** |
    | 2 | 当前输入指纹**算得出**（S4 公开封装） | `result_version_conflict` → **409** |
    | 3 | 结果生成时**存过**指纹 | `result_version_conflict` → **409** |
    | 4 | `freshness == fresh`（**stale 与 unknown 都不过**） | `result_version_conflict` → **409** |
    | 5 | 所有 `finding_id` 属于当前研究结果 | `unknown_finding_id` → **422** |

    ### 为什么不能只校验版本

    材料从 A 变成 B 后，**存储的 `result_version` 可能还没变**
    （版本只在产生**新结果**时才更新）。旧页面拿着 V1 仍可能通过版本校验。
    ⇒ 必须**同时**重算指纹并要求 `freshness == fresh`。

    ### 指纹只算一次

    ②③④ 三项都依赖「当前输入指纹」，但**只计算一次**：
    `current_fp = compute_current_input_fingerprint(record)`。
    `freshness` 由这次结果直接推出（相等 → `fresh`，不等 → `stale`，
    任一为空 → `unknown`），**不重复调用** `_compute_freshness`——
    避免同一条计算链跑两遍、两套判断逻辑日后漂移。
    ⚠️ 校验**语义**与之前完全一致（stale 与 unknown 均拒写）。

    ### 为什么不能只校验版本

    材料从 A 变成 B 后，**存储的 `result_version` 可能还没变**
    （版本只在产生**新结果**时才更新）。旧页面拿着 V1 仍可能通过版本校验。
    ⇒ 必须**同时**重算指纹并要求 `freshness == fresh`。

    ## 原子性

    校验与写入在**同一把 Session 锁**内完成（`session_store.update_session_if`），
    不存在「先读校验、再 unprotected 写入」的竞态窗口。

    ## 版本绑定（**后端自动**，前端不传指纹）

    - 写入时后端自动绑定当前研究结果的 `input_fingerprint` **和** `result_version`
    - 前端**不接触**指纹 → 既保证「用户确认的是哪一版结果」，
      又不把内部状态暴露给前端
    - 前端**只回传** `result_version`（原样带回），不展示

    ## 物理隔离

    - 选择载荷**只含** finding_id / status / note（结构上无法携带证据或结论）
    - **不修改** `research_topics`
    """
    submitted_version = str(selection.result_version or "").strip()

    def _validator(record: Dict[str, Any]) -> Dict[str, Any]:
        """**在锁内**对刚加载的 record 做五项校验，并构造要写入的载荷。

        返回值会**覆盖** patch（`update_session_if` 语义）——
        这样 payload 里的指纹与版本一定来自**锁内的最新状态**，
        而不是构造 payload 时读到的旧快照。
        """
        topics = _as_dict(record.get("research_topics"))
        if not topics:
            raise ValueError("no_research_result")

        stored_fp = str(record.get("research_topics_input_fingerprint") or "").strip()
        stored_ver = str(record.get("research_topics_result_version") or "").strip()

        # ① 版本一致
        if not stored_ver or submitted_version != stored_ver:
            raise ValueError("result_version_conflict")

        # ② 重算当前输入指纹（S4 公开封装，不复制实现）
        # ⚠️ **只算一次**：freshness 由这次计算结果直接推出，
        #    不再重复调用 `_compute_freshness`（那会把同一条计算链跑两遍，
        #    两套判断逻辑日后可能漂移）。
        from app.services.research.research_topics_service import (
            compute_current_input_fingerprint,
        )

        current_fp = str(compute_current_input_fingerprint(record) or "").strip()

        # ③ 指纹**齐备**：结果生成时存过指纹，且当前指纹算得出
        #    （缺任一方 → 无法判定新鲜度 → 视为 unknown，拒写）
        if not stored_fp or not current_fp:
            raise ValueError("result_version_conflict")

        # ④ freshness 由本次计算直接推出（不重复计算）
        #    · current_fp == stored_fp → "fresh"
        #    · 不一致                 → "stale"
        #    · ③ 已保证两者非空，故不会是 "unknown"
        #    ⚠️ stale / unknown 均不允许写入 —— 校验语义不变。
        freshness = "fresh" if current_fp == stored_fp else "stale"
        if freshness != "fresh":
            raise ValueError("result_version_conflict")

        # ⑤ 所有 finding_id 必须属于当前结果（整单校验，不允许部分保存）
        valid_ids = {
            str(_as_dict(f).get("finding_id") or "")
            for f in (topics.get("findings") or [])
        }
        submitted_ids = [
            str(s.finding_id or "").strip() for s in (selection.selections or [])
        ]
        if any(fid not in valid_ids for fid in submitted_ids):
            raise ValueError("unknown_finding_id")

        return {
            "research_findings_selection": {
                "input_fingerprint": stored_fp,
                "result_version": stored_ver,
                "selections": [
                    {
                        "finding_id": s.finding_id,
                        "status": s.status,
                        "note": s.note or "",
                    }
                    for s in (selection.selections or [])
                ],
                "updated_at": _utc_now(),
            }
        }

    # ⚠️ 校验 + 写入在**同一把锁**内（无 TOCTOU 窗口）
    holder: Dict[str, Any] = {}

    def _wrapper(record: Dict[str, Any]) -> Dict[str, Any]:
        result = _validator(record)
        holder["patch"] = result
        return result

    session_store.update_session_if(session_id, {}, _wrapper)
    patch = holder.get("patch") or {}
    return dict(patch.get("research_findings_selection") or {})


# ── S6：材料全文阅读（只读）───────────────────────────────────────────


def _session_run_ids(session: Dict[str, Any]) -> List[str]:
    """本 Session 的 run id 列表（去重、保序）。

    ⚠️ 口径与 `routes_research_session._session_run_ids` 一致：
    `material_refs.run_ids` ∪ `material_refs.run_id` ∪ `session.run_ids`。
    """
    refs = _as_dict(session.get("material_refs"))
    out: List[str] = []
    seen = set()

    def _push(v: Any) -> None:
        s = str(v or "").strip()
        if s and s not in seen:
            seen.add(s)
            out.append(s)

    for x in refs.get("run_ids") or []:
        _push(x)
    _push(refs.get("run_id"))
    for x in session.get("run_ids") or []:
        _push(x)
    return out


def _run_result_items_by_note_id(
    session: Dict[str, Any],
) -> Dict[str, Dict[str, Any]]:
    """从本 Session 的 run result 建立 `note_id -> item` 映射（**只读**）。

    ## 为什么需要（S8 走查发现）

    `NoteBundle` 是**采集层的原件存档**，而 `run.result.items` 是**研究层的入选快照**。
    两者都可能缺失：

    | 情形 | 后果 |
    |---|---|
    | Bundle 缺失（原件被清理 / 从未落盘） | 材料点开 → 404「读不到正文」 |
    | Bundle 缺失 **且** run result 也没有 | 真的读不到 → 如实报错 |

    ⚠️ **只回退到本 Session 自己的 run**，绝不借用别的任务/run 的材料
    （与 `handoff_store.resolve_evidence_items` 的「禁止静默借用其他 run」一致）。

    ⚠️ **口径**：run result 的 `content` 就是采集时的**完整正文**
    （`local_site_crawler_service` 写入 `NoteItem(content=res.raw_content)`，
    未做截断），因此回退内容是**真实正文**，不是摘要。
    """
    from app.services.research.handoff_store import stable_item_id

    out: Dict[str, Dict[str, Any]] = {}
    for rid in _session_run_ids(session):
        try:
            result = load_result(rid)
        except Exception:
            result = None
        if not result:
            continue
        items = result.get("items") or []
        for i, raw in enumerate(items):
            row = dict(raw) if isinstance(raw, dict) else {}
            nid = stable_item_id(row, run_id=rid, index=i)
            if not nid:
                nid = f"{rid}#{i}"
            if nid not in out:
                out[nid] = row
    return out


def list_note_index(session_id: str) -> List[ResearchNoteIndexItem]:
    """材料索引（**只读**，不含正文）。

    ## 用途

    抽屉里的「材料（N）」是**索引**：让用户知道有哪些材料、能点开看。
    本函数只返回**元信息**（标题 / 作者 / 互动数 / 是否有正文与评论），
    **不返回正文** —— 正文由 `read_note_detail` 按需加载。

    ## 归属（C 阶段裁定 · Q2）

    只列出**当前这一轮的材料**（**严格口径**）：
    `session.material_refs.note_ids`（最终入选）∪ `research_topics.note_ids_used`（本轮研究实际用过）。

    ⚠️ **不**使用证据访问范围（宽松口径）—— 否则历史研究结果的材料
    会重新出现在当前材料列表里，用户看到的 ≠ 本轮研究的材料。
    """
    session = session_store.load_session(session_id) or {}
    topics = _as_dict(session.get("research_topics"))
    allowed = _current_material_note_ids(session, topics)
    run_items = _run_result_items_by_note_id(session)

    out: List[ResearchNoteIndexItem] = []
    for nid in sorted(allowed):
        bundle = load_bundle(nid)
        if bundle is None:
            # Bundle 缺失 → 回退到本 Session 的 run result（**只读**，不落盘）
            item = run_items.get(nid)
            if item is None:
                # 两边都没有 → 仍列出占位（用户知道有这么一篇，只是读不到）
                out.append(ResearchNoteIndexItem(note_id=nid, available=False))
                continue
            body = str(item.get("content") or "").strip()
            out.append(
                ResearchNoteIndexItem(
                    note_id=nid,
                    title=str(item.get("title") or ""),
                    author=str(item.get("author") or ""),
                    url=item.get("url"),
                    metrics={
                        "likes": int(item.get("likes") or 0),
                        "collects": int(item.get("favorites") or 0),
                        "comments": int(item.get("comments") or 0),
                    },
                    has_body=bool(body),
                    body_length=len(body),
                    comments_collected=0,
                    available=True,
                )
            )
            continue
        meta = getattr(bundle, "meta_metrics", None)
        comments = [
            (t or "").strip()
            for t in (getattr(bundle, "comments_raw", None) or [])
            if (t or "").strip()
        ]
        body = str(getattr(bundle, "raw_content", "") or "").strip()
        out.append(
            ResearchNoteIndexItem(
                note_id=nid,
                title=str(getattr(bundle, "title", "") or ""),
                author=str(getattr(bundle, "author", "") or ""),
                url=getattr(bundle, "url", None),
                metrics={
                    "likes": int(getattr(meta, "likes", 0) or 0),
                    "collects": int(getattr(meta, "collects", 0) or 0),
                    "comments": int(getattr(meta, "comments", 0) or 0),
                }
                if meta is not None
                else {},
                has_body=bool(body),
                body_length=len(body),
                comments_collected=len(comments),
                available=True,
            )
        )
    return out


def read_note_detail(session_id: str, note_id: str) -> ResearchNoteDetail:
    """读取一篇研究材料的**完整内容**（正文 + 已采集评论）。

    ## 归属校验（**必须**）

    `note_id` 必须属于**当前 Session 的有效研究材料集合**。
    不属于 → 抛 `KeyError("note_not_found")`（**不泄露该 Bundle 是否存在**）。

    允许的集合 = `research_topics.note_ids_used` ∪ `session.material_refs.note_ids`
    （复用 `_allowed_note_ids`）。

    ## 内容边界

    只返回**阅读材料所需**：完整正文 + 已采集评论 + 来源元信息。

    ⚠️ **不返回** `comment_snapshot` / `body_analysis` ——
    那是模型的中间产物，不是原文，也不该出现在用户阅读界面里。

    ⚠️ `comments` 是**本次采集实际保存的评论子集**，
    **不是**平台上的全部评论 —— `comments_note` 如实说明这一点。

    ## 数据来源回退（S8 走查修正）

    | 来源 | 何时用 | 说明 |
    |---|---|---|
    | `NoteBundle` | **优先** | 采集层原件存档，含正文 **+ 评论** |
    | 本 Session 的 `run.result.items` | Bundle 缺失时 | 入选快照，**只有正文**（无评论） |

    ⚠️ 只回退到**本 Session 自己的 run**（绝不借用别的任务/run 的材料）。
    ⚠️ 两边都没有 ⇒ 如实 404（不伪造、不拿别的材料顶替）。
    """
    session = session_store.load_session(session_id) or {}
    topics = _as_dict(session.get("research_topics"))

    nid = str(note_id or "").strip()
    allowed = _allowed_note_ids(session, topics)
    # ⚠️ 非本 Session 材料 → 一律 404（不区分「不存在」与「不属于」）
    if not nid or nid not in allowed:
        raise KeyError("note_not_found")

    bundle = load_bundle(nid)
    if bundle is None:
        # ⚠️ Bundle 缺失 → 回退到本 Session 的 run result（**只读**，不落盘）。
        #    run result 的 `content` 就是采集时的完整正文（未截断），
        #    所以回退读到的仍是**真实原文**，不是摘要。
        #
        #    ⚠️ 只回退到本 Session 自己的 run —— 绝不借用别的任务/run 的材料。
        #    两边都没有 ⇒ 真的读不到 ⇒ 如实 404（不伪造）。
        item = _run_result_items_by_note_id(session).get(nid)
        if item is None:
            raise KeyError("note_not_found")
        body = str(item.get("content") or "").strip()
        return ResearchNoteDetail(
            note_id=nid,
            title=str(item.get("title") or ""),
            author=str(item.get("author") or ""),
            url=item.get("url"),
            metrics={
                "likes": int(item.get("likes") or 0),
                "collects": int(item.get("favorites") or 0),
                "comments": int(item.get("comments") or 0),
            },
            body=body,
            has_body=bool(body),
            comments=[],
            comments_collected=0,
            comments_state="none",
            comments_note=(
                "本篇材料的原始采集存档已不可用；"
                "当前展示的是本轮采集结果中保存的正文，"
                "没有获取到评论原文（不代表该笔记没有评论）。"
            ),
            capabilities={
                "comment_ids_preserved": False,
                "attribution_verified": False,
                "scope": "collected_only",
                "source": "run_result",
            },
        )

    body = str(getattr(bundle, "raw_content", "") or "").strip()
    comments = [
        (t or "").strip()
        for t in (getattr(bundle, "comments_raw", None) or [])
        if (t or "").strip()
    ]
    meta = getattr(bundle, "meta_metrics", None)
    metrics: Dict[str, Any] = {}
    if meta is not None:
        metrics = {
            "likes": int(getattr(meta, "likes", 0) or 0),
            "collects": int(getattr(meta, "collects", 0) or 0),
            "comments": int(getattr(meta, "comments", 0) or 0),
        }

    if comments:
        comments_note = (
            f"以下是本次采集保存的 {len(comments)} 条评论原文，"
            "不代表平台上的全部评论。"
        )
        comments_state = "collected"
    else:
        comments_note = "本次采集没有获取到评论原文（不代表该笔记没有评论）。"
        comments_state = "none"

    return ResearchNoteDetail(
        note_id=nid,
        title=str(getattr(bundle, "title", "") or ""),
        author=str(getattr(bundle, "author", "") or ""),
        url=getattr(bundle, "url", None),
        metrics=metrics,
        body=body,
        has_body=bool(body),
        comments=comments,
        comments_collected=len(comments),
        comments_state=comments_state,
        comments_note=comments_note,
        capabilities={
            "comment_ids_preserved": False,
            "attribution_verified": False,
            "scope": "collected_only",
        },
    )


def _utc_now() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat(timespec="seconds")


__all__ = [
    "drilldown_evidence",
    "list_note_index",
    "read_note_detail",
    "read_research_status",
    "read_research_topics",
    "save_selection",
]
