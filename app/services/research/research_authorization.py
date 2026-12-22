"""
研究授权与任务身份（S8 批次 2）。

## 为什么需要这个模块

批次 0 审计确认了三件**互相独立**的事，此前被混为一谈：

| 概念 | 语义 | 本模块对应物 |
|---|---|---|
| **用户授权** | 「用户此刻授权我为**这个研究任务**采集/研究」 | `research_authorization` |
| **任务身份** | 「这是同一次研究请求」（重试 ⇒ 同一任务） | `research_task_id` |
| **输入指纹** | 「这批输入对应的结果还对不对得上」 | `research_topics_input_fingerprint`（**已存在**） |
| **run 标识** | 「某一次具体采集」 | `run_id`（**已存在**，每次采集新生成） |

⚠️ **三者不得互相替代**：
- 不得用 `input_fingerprint` 当任务身份 —— 用户**重新授权**相同主题时指纹相同，
  但那是**新任务**，必须正常执行（不得返回旧结果）。
- 不得用 `run_id` 当任务身份 —— 每次采集新生成，重试时可能尚未生成。

## 三条不变量

1. **授权 ≠ brief ready** —— `research_brief.status == "ready"` 产生于 preview 请求，
   **严格早于**用户点「开始找参考笔记」。授权必须由用户动作产生。
2. **授权必须绑定 run** —— 授权要能回答「这次授权对应哪个 run」，
   否则无法判断「本次授权的采集是否已经完成、能否复用」。
3. **幂等判定必须在副作用之前** —— 必须在**采集之前**判定任务身份，
   否则重试仍会重复采集。
"""

from __future__ import annotations

import secrets
from typing import Any, Dict, List, Optional

#: session 上承载授权与任务身份的字段名（**不新增 ResearchSessionStage**）
AUTH_FIELD = "research_authorization"
TASK_ID_FIELD = "research_task_id"
#: 授权记录里「本次授权对应的 run」
AUTH_RUN_FIELD = "authorized_run_id"
#: 授权记录里「这个 run 属于哪个任务」—— run 归属校验（防跨任务继承）
AUTH_RUN_OWNER_FIELD = "authorized_run_task_id"


def _as_dict(value: Any) -> Dict[str, Any]:
    return value if isinstance(value, dict) else {}


def new_task_id() -> str:
    """生成一次研究任务的标识（随机、不透明）。

    ⚠️ **不是**输入指纹 —— 同一输入的两次**不同授权**会得到不同 task_id。
    """
    return secrets.token_urlsafe(12)


def read_authorization(session: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """读当前授权记录（**没有**则返回空 dict）。"""
    return _as_dict((session or {}).get(AUTH_FIELD))


def has_authorization(session: Optional[Dict[str, Any]]) -> bool:
    """本轮研究是否已获用户授权。

    ⚠️ **不看** `research_brief.status == "ready"` —— 那不是授权。
    """
    auth = read_authorization(session)
    return bool(str(auth.get("granted") or "").strip())


def authorized_run_id(session: Optional[Dict[str, Any]]) -> str:
    """本次授权对应的 run（**没有**则空串）。

    ⚠️ 这是「本次授权的采集已完成吗」的唯一可靠判据来源之一 ——
    不得用 `material_refs.run_ids` 里的**任意** run 代替
    （那是累积去重的历史列表）。
    """
    return str(read_authorization(session).get(AUTH_RUN_FIELD) or "").strip()


def build_authorization(
    *,
    granted: bool,
    task_id: str = "",
    run_id: str = "",
    material_mode: str = "",
    source: str = "",
) -> Dict[str, Any]:
    """构造授权记录（供 `session_store.patch_session` 写入）。

    ⚠️ **run 与任务绑定**：只要带了 `run_id`，就同时记录
    「这个 run 属于哪个任务」（`authorized_run_task_id`）。
    后续复用时据此校验归属，防止旧任务的 run 被新任务继承。
    """
    tid = str(task_id or "").strip()
    rid = str(run_id or "").strip()
    return {
        "granted": bool(granted),
        "task_id": tid,
        AUTH_RUN_FIELD: rid,
        # ⚠️ 没有 run 时归属也留空 —— 空归属 ⇒ 一律不放行复用（保守）
        AUTH_RUN_OWNER_FIELD: tid if rid else "",
        "material_mode": str(material_mode or "").strip(),
        "source": str(source or "").strip(),
    }


def run_belongs_to_task(session: Optional[Dict[str, Any]], task_id: str) -> bool:
    """本次授权关联的 run 是否**属于传入的任务**。

    ⚠️ **S8 批次 2 修正（重新授权语义遗漏）**：
    重新授权会生成**新的** `task_id`。若新任务沿用旧 `authorized_run_id`，
    后端会判定「本次授权的采集已完成」⇒ 复用旧 run ⇒
    **`new_crawl` 要求的新采集从未发生**。

    ⇒ 授权记录里必须记住「这个 run 是**哪个任务**的」
    （`authorized_run_task_id`），复用时校验归属一致。

    ## 两条同时成立才算归属一致

    | # | 判据 | 作用 |
    |---|---|---|
    | ① | `authorized_run_task_id == 授权记录的 task_id` | run 属于**这个授权**的任务 |
    | ② | `授权记录的 task_id == 本次执行的任务` | 这个授权**就是**本次执行的任务 |

    ⚠️ ① 防止「授权记录里 run 与 task 不匹配」（跨任务继承的痕迹）。
    ⚠️ ② 防止「拿别的任务的授权来执行本次任务」。

    ⚠️ **向后兼容**：旧 session 的授权记录没有归属字段 ⇒
    无法证明归属 ⇒ **不放行复用**（保守：宁可多采一次，
    也不要把旧任务的采集冒充成本次授权的结果）。
    """
    sess = session or {}
    auth = read_authorization(sess)
    owner = str(auth.get(AUTH_RUN_OWNER_FIELD) or "").strip()
    auth_task = str(auth.get("task_id") or "").strip()
    incoming = str(task_id or "").strip()
    if not owner or not auth_task or not incoming:
        return False
    # ① run 的归属 == 本授权的任务
    if owner != auth_task:
        return False
    # ② 本授权的任务 == 本次执行的任务
    return auth_task == incoming


def same_task(session: Optional[Dict[str, Any]], task_id: str) -> bool:
    """传入的 `task_id` 是否就是当前 session 上**正在进行**的任务。

    ⚠️ 用于**请求幂等**：同一任务重试 ⇒ 同一 `task_id` ⇒ 复用原执行结果。

    ⚠️ **S8 批次 2 修正**：以**授权记录的 `task_id`** 为准
    （授权记录是「本次授权属于哪个任务」的权威来源），
    退回 session 上的 `research_task_id`。
    """
    current = current_task_id(session)
    incoming = str(task_id or "").strip()
    return bool(current) and bool(incoming) and current == incoming


def current_task_id(session: Optional[Dict[str, Any]]) -> str:
    """当前 session 的**任务身份**（权威来源：授权记录）。

    ⚠️ 授权记录与 `session.research_task_id` 可能短暂不一致
    （例如旧 session 没有该字段，或授权写回后 session 字段未刷新）。
    ⇒ **授权记录优先** —— 它才是 run 归属校验的锚点。
    """
    sess = session or {}
    auth_task = str(read_authorization(sess).get("task_id") or "").strip()
    if auth_task:
        return auth_task
    return str(sess.get(TASK_ID_FIELD) or "").strip()


def run_is_reusable(
    session: Optional[Dict[str, Any]],
    *,
    run_id: str,
    run_status: str = "",
    task_id: str = "",
) -> bool:
    """该 run 是否**可被本次研究复用**。

    ## 判据（四条全满足才复用）

    | # | 判据 | 理由 |
    |---|---|---|
    | 1 | run 状态是终态且**非失败** | 失败/中断的 run 没有可用结果 |
    | 2 | run 属于**本次授权**（`authorized_run_id`） | 历史 run 与本次授权无关 |
    | 3 | 该 run 的 note_ids **已并入** `material_refs.note_ids` | 证明材料**已同步** |
    | 4 | 该 run 属于**本次执行的任务** | 防**跨任务继承**（重新授权场景） |

    ⚠️ **不**以「`material_refs` 非空」或「`run_ids` 含任意 run」作为判据 ——
    那会把历史轮次的材料误当成本次授权的结果。

    ⚠️ **S8 批次 2 修正**：判据 ④ 是新增的 ——
    重新授权（换新 `task_id`）时若沿用旧 `authorized_run_id`，
    判据 ①②③ 仍会全部通过 ⇒ 旧 run 被新任务复用 ⇒
    `new_crawl` 要求的新采集**从未发生**。

    ⚠️ `task_id` = **本次执行的任务身份**（请求里的 task_id）。
    授权记录的 task_id 必须与它一致 —— 不一致 ⇒ 授权属于**别的**任务 ⇒ 不复用。
    """
    sess = session or {}
    rid = str(run_id or "").strip()
    if not rid:
        return False

    status = str(run_status or "").strip().lower()
    if status in ("failed", "interrupted"):
        return False

    # ② 必须属于本次授权
    if authorized_run_id(sess) != rid:
        return False

    # ④ 必须属于**本次执行的任务**（防跨任务继承）
    #    授权记录的 task_id 必须 == 本次执行的任务；
    #    且 run 的归属 == 授权记录的 task_id。
    auth_task = str(read_authorization(sess).get("task_id") or "").strip()
    target_task = str(task_id or "").strip()
    if not auth_task or not target_task or auth_task != target_task:
        return False
    if not run_belongs_to_task(sess, target_task):
        return False

    # ③ 材料必须已同步：run 的笔记已在 material_refs.note_ids 里
    refs = _as_dict(sess.get("material_refs"))
    materialized = {str(x).strip() for x in (refs.get("note_ids") or []) if str(x).strip()}
    run_notes = set(_run_note_ids(rid))
    if not run_notes:
        return False
    if not run_notes.issubset(materialized):
        return False
    return True


def _run_note_ids(run_id: str) -> List[str]:
    """该 run 产出的 note_ids（从 run 的 result 读；读不到返回空）。"""
    try:
        from app.services.research import handoff_store

        refs, _annotated, err = handoff_store.build_refs_from_run_result(run_id)
        if err:
            return []
        return [str(x).strip() for x in (refs.get("note_ids") or []) if str(x).strip()]
    except Exception:  # noqa: BLE001
        return []
