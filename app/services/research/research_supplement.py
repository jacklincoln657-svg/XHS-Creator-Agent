# -*- coding: utf-8 -*-
"""S8 批次 3：补充研究闭环（补采）的**唯一权威判定处**。

## 为什么单独成模块

补采闭环要同时满足四个产品不变量（计划 §6.2）：

| # | 不变量 | 落地位置 |
|---|---|---|
| **P1** | 用户确认的是**当前版本**的补采建议；后端必须**验证确认有效**（版本匹配） | `validate_supplement_confirmation()` |
| **P2** | **实际执行的关键词必须与用户看到的完全相同** | `resolve_supplement_keywords()`（唯一权威来源 = `intent_pack.targeted_keywords`） |
| **P3** | 重复请求**不得**重复采集 | `supplement_already_done()` + `research_supplement_rounds` |
| **P4** | 后端**不得**静默使用与用户所见不同的关键词 | `resolve_supplement_keywords()` 只读持久化值，**不**接受调用方传入的关键词 |

⚠️ **单一权威来源**：`intent_pack.targeted_keywords`。
`MaterialChatLLMResult.suggested_supplement_query`（单串）**只是展示文案**，
**不得**作为执行依据（见 `research_topics_service`）。

⚠️ **本模块不做任何 I/O** —— 纯判定，便于单测。
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

# ── session 字段名 ─────────────────────────────────────────────────────────

#: 待确认的补采建议（持久化在 session 上，**不**在 `intent_pack` 里）。
#:
#: ⚠️ **为什么单独存**：`intent_pack.targeted_keywords` 是「当前建议的关键词」，
#:    而待确认态还需要「这组关键词对应哪一版研究结果」——
#:    后者会随研究结果更新而变化，**不能**混在 `intent_pack` 里。
SUPPLEMENT_FIELD = "research_supplement"
#: 本次研究任务已完成了几轮用户确认的补采（**单轮上限**的判定依据）。
SUPPLEMENT_ROUNDS_FIELD = "research_supplement_rounds"

#: 单次研究任务**最多**允许几轮用户确认的补采（计划 §6.4）。
#:
#: ⚠️ 「单次研究任务」= 同一个 `research_task_id`。
#:    补采后若还需新的研究方向 ⇒ 用户**明确开启新任务或重新授权**。
MAX_SUPPLEMENT_ROUNDS = 1

# ── 关键词来源 ────────────────────────────────────────────────────────────


def _as_dict(value: Any) -> Dict[str, Any]:
    return value if isinstance(value, dict) else {}


def targeted_keywords(session: Optional[Dict[str, Any]]) -> List[str]:
    """读 `intent_pack.targeted_keywords`（**唯一权威来源**）。

    ⚠️ **不**从别处取词（不读输入框、不读 LLM 的 `suggested_supplement_query`）。
    """
    pack = _as_dict((session or {}).get("intent_pack"))
    out: List[str] = []
    seen = set()
    for kw in pack.get("targeted_keywords") or []:
        s = str(kw or "").strip()
        if not s or s in seen:
            continue
        seen.add(s)
        out.append(s)
    return out


def resolve_supplement_keywords(session: Optional[Dict[str, Any]]) -> List[str]:
    """本轮补采**实际要执行**的关键词（P2 / P4）。

    ⚠️ 返回的是**持久化在 session 上的那一份** ——
    后端执行的就是用户看到的，不存在「执行了别的词」的可能（P4）。
    """
    return targeted_keywords(session)


# ── 待确认态 ──────────────────────────────────────────────────────────────


def build_supplement_proposal(
    *,
    keywords: List[str],
    result_version: str,
    task_id: str = "",
    gap_note: str = "",
) -> Dict[str, Any]:
    """构造「待用户确认」的补采建议。

    ⚠️ **这里只构造建议，不启动采集** ——
    补采**必须**由用户确认后才发生（计划 §6.6 改动②）。
    """
    kws = [str(k).strip() for k in keywords if str(k).strip()]
    return {
        "keywords": kws,
        # ⚠️ **版本关联**（M6 / P1）：这组关键词对应哪一版研究结果。
        #    研究结果更新后 ⇒ 旧建议**不得**继续展示或执行。
        "result_version": str(result_version or "").strip(),
        "task_id": str(task_id or "").strip(),
        "gap_note": str(gap_note or "").strip(),
        "status": "pending",
    }


def read_supplement(session: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """读当前待确认的补采建议（**没有**则返回空 dict）。"""
    return _as_dict((session or {}).get(SUPPLEMENT_FIELD))


# ── 局部证据缺口（S8 批次 3 补充）─────────────────────────────────────────
#
# ⚠️ **为什么没有「自动缺口检测」**：
#    只读评估（`S8_BATCH3_LOCAL_GAP_SUPPLEMENT_DESIGN_VERIFICATION_20261128.md`
#    §三）对 V1 真实 6 条发现做过离线计算 —— `note_count<=1` /
#    `supporting_note_count<=1` / `counter>0 and note_count<=2` /
#    `evidence_tier==weak` / `evidence_strength==weak`
#    **全部命中 0/6**；而「`limitations` 非空」**命中 6/6**（零区分度）。
#    ⇒ 结构化指标**无法**识别局部缺口 ⇒ **不引入**启发式阈值。
#
# ⚠️ **本次的判定方式**：
#    「缺口」本质是**语义判断**（缺哪一类证据、缺哪条结论的哪一面），
#    而 Agent **已经能判断**（V6b 实测）。
#    ⇒ **由 Agent 明确声明**，后端**只做结构与执行条件校验**。
#
# ⚠️ **不新增字段、不新增状态、不新增 stage** ——
#    复用既有 `research_supplement`（`Dict[str, Any]`）的既有键。


def build_local_gap_proposal(
    *,
    keywords: List[str],
    result_version: str,
    task_id: str = "",
    gap_note: str = "",
    finding_ids: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """构造「局部证据缺口」的待确认补采建议。

    ## 与 `build_supplement_proposal()` 的关系

    本函数是**薄封装** —— 复用同一份建议结构与同一套不变量绑定
    （P1 版本/任务绑定、P2/P4 关键词同源、P3 幂等 + 单轮上限）。
    **不引入**任何新的状态或字段语义。

    ## ⚠️ 关键词**不在**这里进入 `intent_pack`

    阶段 A（提议）只把词放进**建议自身** ⇒
    `intent_pack.targeted_keywords` **不动** ⇒ 输入指纹**不变** ⇒
    当前研究结果**保持 fresh**、已确认的 Findings 选择**不被清空**。

    阶段 B（确认后）由后端把**这份建议里的同一组词**写入
    `intent_pack.targeted_keywords`，执行时仍只读持久化值（P2/P4）。

    ## `finding_ids`

    ⚠️ **仅在能取得真实、稳定的发现标识时填写** —— 不得自行制造 ID。
    取不到就留空（不影响功能）。
    """
    proposal = build_supplement_proposal(
        keywords=keywords,
        result_version=result_version,
        task_id=task_id,
        gap_note=gap_note,
    )
    fids = [str(x).strip() for x in (finding_ids or []) if str(x).strip()]
    if fids:
        # ⚠️ 只保留**去重后**的稳定标识；不制造、不推断。
        seen = set()
        clean = []
        for fid in fids:
            if fid in seen:
                continue
            seen.add(fid)
            clean.append(fid)
        proposal["finding_ids"] = clean
    return proposal


def local_gap_proposal_allowed(
    session: Optional[Dict[str, Any]],
    *,
    result_version: str = "",
    task_id: str = "",
    keywords: Optional[List[str]] = None,
) -> Tuple[bool, str]:
    """校验「是否可以建立一个局部缺口的待确认补采建议」。

    返回 `(ok, reason)`。`reason` 为空串表示通过。

    ## 六项校验（任一不过 ⇒ **不产生建议**）

    | # | 校验 | 不通过时的 reason |
    |---|---|---|
    | 1 | 当前**存在有效研究结果** | `no_research_result` |
    | 2 | 建议关键词**非空** | `supplement_no_keywords` |
    | 3 | 当前**结果版本**可识别 | `no_result_version` |
    | 4 | 当前**任务身份**可识别 | `no_task_id` |
    | 5 | 本轮**未**超过单轮上限 | `supplement_round_limit` |
    | 6 | **不存在**需要保留的其它有效 pending 建议 | `pending_supplement_exists` |

    ⚠️ **第 6 条是防重复的核心** —— 已有 pending 建议时**不覆盖**
    （用户已经看到过那份建议，覆盖会让「看到的」与「将执行的」不一致）。
    """
    sess = session or {}

    # ① 当前存在有效研究结果（没有结果 ⇒ 没有「局部缺口」可言）
    if not _as_dict(sess.get("research_topics")):
        return False, "no_research_result"

    # ② 关键词非空（**不猜词** —— P2/P4）
    kws = [str(k).strip() for k in (keywords or []) if str(k).strip()]
    if not kws:
        return False, "supplement_no_keywords"

    # ③ 结果版本可识别（P1 绑定的前提）
    cur_version = str(sess.get("research_topics_result_version") or "").strip()
    if not cur_version:
        return False, "no_result_version"
    if result_version and str(result_version).strip() != cur_version:
        return False, "supplement_version_mismatch"

    # ④ 任务身份可识别（P1 绑定的前提）
    if not str(task_id or "").strip():
        return False, "no_task_id"

    # ⑤ 单轮上限（§6.4 / P3）
    if supplement_round_limit_reached(sess):
        return False, "supplement_round_limit"

    # ⑥ 不覆盖已有的有效 pending 建议（防重复）
    sup = read_supplement(sess)
    if str(sup.get("status") or "") == "pending":
        return False, "pending_supplement_exists"

    return True, ""


def commit_supplement_keywords(
    session: Optional[Dict[str, Any]],
    *,
    keywords: Optional[List[str]] = None,
) -> Tuple[Dict[str, Any], List[str]]:
    """把**建议里的**关键词写入 `intent_pack.targeted_keywords`（阶段 B）。

    ## ⚠️ 这是**唯一**允许写 `intent_pack.targeted_keywords` 的补采时机

    - 写入源是**后端持久化的建议**（= 用户已经看到的那一份）⇒ **不引入**
      新的取词来源 ⇒ **不违反 P4**。
    - 写入后 `resolve_supplement_keywords()` 读到的仍是**同一份** ⇒ P2 成立。

    ## 返回 `(new_pack, written_keywords)`

    ⚠️ **本函数不做 I/O** —— 只算新的 `intent_pack`，
    由调用方决定何时 `patch_session`（便于在失败时**回滚**）。
    `written_keywords` 为空 ⇒ 没有可写的词 ⇒ 调用方**不得**写盘。
    """
    kws = [str(k).strip() for k in (keywords or []) if str(k).strip()]
    pack = dict(_as_dict((session or {}).get("intent_pack")))
    if not kws:
        return pack, []
    pack["targeted_keywords"] = list(kws)
    return pack, kws


def supplement_rounds(session: Optional[Dict[str, Any]]) -> int:
    """本任务已完成的补采轮数。"""
    try:
        return int((session or {}).get(SUPPLEMENT_ROUNDS_FIELD) or 0)
    except (TypeError, ValueError):
        return 0


def supplement_round_limit_reached(session: Optional[Dict[str, Any]]) -> bool:
    """⚠️ **单轮补采上限**（计划 §6.4 / P3）—— 由**后端**执行。

    ⚠️ 前端的限制**不能**代替这里的限制。
    """
    return supplement_rounds(session) >= MAX_SUPPLEMENT_ROUNDS


# ── 确认校验（P1）─────────────────────────────────────────────────────────


def validate_supplement_confirmation(
    session: Optional[Dict[str, Any]],
    *,
    confirmed_result_version: str = "",
    task_id: str = "",
) -> Tuple[bool, str]:
    """校验「用户确认的这次补采」是否仍然有效。

    返回 `(ok, reason)`。`reason` 为空串表示通过。

    ## 五项校验（任一不过 ⇒ 拒绝补采）

    | # | 校验 | 不通过时的 reason |
    |---|---|---|
    | 1 | 存在待确认的建议 | `no_pending_supplement` |
    | 2 | 本轮**未**超过单轮上限 | `supplement_round_limit` |
    | 3 | 建议里有关键词 | `supplement_no_keywords` |
    | 4 | 建议的**结果版本** == 当前结果版本 | `supplement_version_mismatch` |
    | 5 | 建议的**任务** == 当前任务（重新授权后旧建议失效） | `supplement_task_mismatch` |

    ⚠️ **第 4 条是 P1 的核心**：用户确认的是「当时那份研究结果」——
    研究结果更新后，旧补采建议**不得**继续作为当前建议执行。
    """
    sup = read_supplement(session)
    if not sup or sup.get("status") != "pending":
        return False, "no_pending_supplement"

    if supplement_round_limit_reached(session):
        return False, "supplement_round_limit"

    kws = [str(k).strip() for k in (sup.get("keywords") or []) if str(k).strip()]
    if not kws:
        return False, "supplement_no_keywords"

    # ④ 版本匹配：用户确认的版本必须等于**当前**研究结果版本。
    current_version = str(
        (session or {}).get("research_topics_result_version") or ""
    ).strip()
    proposal_version = str(sup.get("result_version") or "").strip()
    confirmed_version = str(confirmed_result_version or "").strip()
    if confirmed_version and confirmed_version != current_version:
        return False, "supplement_version_mismatch"
    if proposal_version and current_version and proposal_version != current_version:
        return False, "supplement_version_mismatch"

    # ⑤ 任务匹配：重新授权（换 task_id）⇒ 旧建议不再适用。
    proposal_task = str(sup.get("task_id") or "").strip()
    incoming_task = str(task_id or "").strip()
    if proposal_task and incoming_task and proposal_task != incoming_task:
        return False, "supplement_task_mismatch"

    return True, ""


# ── 幂等（P3）─────────────────────────────────────────────────────────────


def supplement_already_done(
    session: Optional[Dict[str, Any]],
    *,
    task_id: str = "",
) -> bool:
    """本次补采是否**已经执行过**（P3：重复请求不得重复采集）。

    ⚠️ 判据是「**补采 run** 已记录」——不是「`material_refs` 非空」。
    `material_refs` 里混着摸底阶段的材料，用它判定会误判。
    """
    sup = read_supplement(session)
    if str(sup.get("status") or "") != "done":
        return False
    done_task = str(sup.get("task_id") or "").strip()
    incoming = str(task_id or "").strip()
    if done_task and incoming and done_task != incoming:
        # 不同任务 ⇒ 不是重复请求
        return False
    return bool(sup.get("run_id"))
