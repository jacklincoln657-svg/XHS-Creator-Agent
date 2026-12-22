"""S8 批次 4 · 出口③：创作承诺的**当前任务**校验 + 方向承诺 / 写稿就绪。

## 为什么需要这个模块

计划 §7.4 要求：

> **当前任务校验** —— 需检查 `hasCreationCommitForWrite` 确认的是
> **当前任务有效的用户创作承诺**，而非 session 中**残留的旧**
> `confirmed_title` / `confirmed_angle` / `selected_opportunity`。

计划 §7.4 同时标注了核对要点：

> ⚠️ 其中 `sel`（`selected_opportunity`）是 session 级持久字段，
> **存在旧状态残留风险**。
> ⚠️ 若现有逻辑已正确满足「当前任务」语义 ⇒ **不改代码**；
> 若存在误触发风险 ⇒ **最小修复**。

### 核对结论（批次 4 实施时确认）

前端 `hasCreationCommitForWrite()`（`static/js/topic_research_core.js`）
与后端 `handoff_store.create_handoff_from_session()` 都**只读 session 级持久字段**，
**没有任何「当前任务」维度** ⇒ 计划标注的风险**确实存在**：

| 来源 | 字段 | 残留风险 |
|---|---|---|
| Brief | `research_brief.creation_goal` | 🔴 高 —— brief 会随新研究请求被**整体替换** |
| IntentPack | `intent_pack.confirmed_title` / `confirmed_angle` | 🔴 高 —— 跨任务累积合并，**永不清空** |
| 机会快照 | `selected_opportunity.title` / `.snapshot.title` | 🔴 高 —— session 级持久字段 |

## 解决方案（最小化，不新增状态体系）

**复用已有的、可靠的任务标识**：`research_task_id`（S8 批次 2 已落地）。

### 绑定方式

用户**确认创作方向**的那一刻，把「当时的当前任务身份」记到 `intent_pack` 上：

```
intent_pack.creation_commit_task_id = <确认当时的 research_task_id>
```

⇒ 之后判定「当前任务有效的创作承诺」时，比对
`intent_pack.creation_commit_task_id == 当前 research_task_id`。

### 边界（⚠️ 必须遵守）

1. **不新增 `ResearchSessionStage`**（计划 §7.1）。
2. **不新增平行状态体系** —— 只在 `IntentPack` 上加**一个**可选字段。
3. **向后兼容**：旧 session 没有该字段 ⇒
   **保守处理**（见 `resolve_creation_commit`）——
   既有行为（`hasCreationCommitForWrite`）**不被破坏**，
   但**新增**的 handoff 校验会**拒绝**「无法证明是当前任务」的旧承诺。
4. **不合并**研究发现选择与创作承诺（计划 §7.4）——
   `research_findings_selection` **不参与**本判定。

## 权威性

⚠️ **后端是权威** —— 前端提示可以被绕过，
因此 `create_handoff_from_session()` 必须调用本模块做校验。

---

## ⚠️ S8 批次 4.5 · M2-a 合并说明（2026-12-01）

本模块原先与 `direction_commit.py` **职责重叠**（两处都在回答
「方向是否已确认」/「能不能写稿」），且 `current_task_id()` 写了三份。

⇒ **2026-12-01 合并**：`direction_commit.py` 的独有函数并入本模块，
`direction_commit.py` **删除**。

⚠️ **合并时的取舍**：
- `has_direction_commit()` / `invalidate_deep_dive_on_direction_change()`
  **生产代码调用数为 0** ⇒ **删除，不迁移**（避免「删了文件却留下死代码」）。
- `current_task_id()` 的两份纯转发实现 ⇒ **删除**，直接用
  `research_authorization.current_task_id()`（权威来源）。

⚠️ **2026-12-06 补充**：本模块残留的那份转发壳也已删除 ——
`resolve_creation_commit()` 现在**直接调用** `auth_mod.current_task_id(sess)`。
"""

from __future__ import annotations

from typing import Any, Dict, Optional, Tuple

from app.services.research import research_authorization as auth_mod

#: `IntentPack` 上承载「创作承诺属于哪个任务」的字段名
COMMIT_TASK_FIELD = "creation_commit_task_id"

#: `research_task_id` 字段名（与 `research_authorization.TASK_ID_FIELD` 同源）
TASK_ID_FIELD = "research_task_id"

#: `session` 上承载「第二轮定向研究已完成」标记的字段名
DEEP_DIVE_FIELD = "deep_dive"

#: `session` 上承载「本会话处在第一轮」的标记字段名（S8 批次 4.5 · M2-g）
#:
#: ## ⚠️ 为什么用**标记**而不是推导判据
#:
#: 「第一轮」是一个**流程状态**，不是一个可以从别的字段**推导**出来的东西。
#: 早前的实现试图从 `stage` / `material_refs` / `intent_pack` 推导
#: ⇒ 需要五六个条件、每个条件都有例外 ⇒ 复杂度高且必然有漏洞。
#:
#: ⇒ 改为**在第一轮摸底采集完成时直接打标记**（后端权威点：
#:    `routes_research_session.sync_run_materials`，`phase == "exploratory"`）
#: ⇒ 守卫只需读**一个字段**。
#:
#: ⚠️ 标记**不含**轮次之外的信息（不新增 stage、不新增平行状态体系）。
FIRST_ROUND_FIELD = "first_round"

#: `session` 上承载「授权记录」的字段名（S8 批次 2）
#: ⚠️ **键是否存在** = 判断「老会话 vs 新会话」的可靠判据。
AUTH_FIELD = "research_authorization"


def _as_dict(value: Any) -> Dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _strip(value: Any) -> str:
    return str(value or "").strip()


# ══ ① 任务身份 / 老会话判据 ══════════════════════════════════════════


def is_legacy_session(session: Optional[Dict[str, Any]]) -> bool:
    """本 session 是否是「**S8 批次 2 之前创建的老会话**」。

    ## ⚠️ 为什么不能用「没有任务身份」判老会话

    | 会话 | `research_task_id` | 是不是老会话？ |
    |---|---|---|
    | 批次 2 之前创建的老会话 | `None`（字段根本不存在） | ✅ **是** |
    | **批次 2 之后创建的新会话**（**尚未授权**） | `None`（字段存在但为空） | ❌ **不是** |

    ⇒ **「没有任务身份」不足以区分两者** ——
    新会话在**授权之前**也没有任务身份 ⇒ 若按它豁免，
    新会话会**绕过全部写稿门禁**（实测确认）。

    ## ✅ 可靠判据：**`research_authorization` 这个键是否存在**

    | 会话类型 | 该键 | 依据 |
    |---|---|---|
    | **老会话**（批次 2 之前） | **键不存在** | 当时还没有这个字段 |
    | **新会话**（批次 2 之后） | **键存在**（值可能是 `None`） | `create_session` **总是**写 `"research_authorization": None` |

    **实测验证**（78 个真实 session，按 `created_at` 排序）：
    - `2026-11-27T13:27` 之前创建 ⇒ 全部**无该键**（45 个）
    - 之后创建 ⇒ 全部**有该键**（33 个，含值为 `None` 的）

    ⇒ 判据边界清晰、可靠。
    """
    sess = session if isinstance(session, dict) else {}
    return AUTH_FIELD not in sess


# ══ ② 方向已承诺 ═════════════════════════════════════════════════════


def direction_of(session: Optional[Dict[str, Any]]) -> str:
    """当前 session 的**已确认方向**（空串 = 未选方向）。

    ⚠️ 取值口径与 `hasCreationCommitForWrite()` 的 IntentPack 分支**一致** ——
    `confirmed_title` 优先，其次 `confirmed_angle`。
    """
    sess = session if isinstance(session, dict) else {}
    pack = _as_dict(sess.get("intent_pack"))
    return _strip(pack.get("confirmed_title")) or _strip(pack.get("confirmed_angle"))


# ══ ③ 写稿已就绪 ═════════════════════════════════════════════════════


def deep_dive_state(session: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """读 `session.deep_dive` 标记（缺省 = 空 dict）。"""
    sess = session if isinstance(session, dict) else {}
    return _as_dict(sess.get(DEEP_DIVE_FIELD))


def is_write_ready(
    session: Optional[Dict[str, Any]],
    *,
    current_task_id: str = "",
) -> Tuple[bool, str]:
    """判定「**写稿已就绪**」—— 能否进入 Writer（出口③）。

    ## 返回
    `(是否就绪, 原因码)`

    ## 原因码
    | 码 | 含义 |
    |---|---|
    | `ok` | 就绪 |
    | `no_direction` | **还没选方向**（方向这一环缺失） |
    | `no_deep_dive` | 选了方向，但**针对该方向的第二轮研究未完成** |
    | `stale_direction` | 第二轮完成过，但**方向已变**（标记失效） |
    | `stale_task` | 第二轮完成过，但**属于上一轮任务**（标记失效） |

    ## ⚠️ 判定顺序（不可调换）
    1. **先**判方向 —— 没方向 ⇒ 连「第二轮」都谈不上 ⇒ `no_direction`；
    2. **再**判标记存在 —— 没标记 ⇒ `no_deep_dive`；
    3. **后**判绑定 —— 方向变了 / 任务变了 ⇒ 标记失效。
    """
    sess = session if isinstance(session, dict) else {}
    direction = direction_of(sess)
    if not direction:
        return False, "no_direction"

    mark = deep_dive_state(sess)
    if not mark:
        return False, "no_deep_dive"

    mark_direction = _strip(mark.get("direction"))
    if not mark_direction or mark_direction != direction:
        # ⚠️ 用户换了方向 ⇒ 旧标记不再授权写稿
        return False, "stale_direction"

    mark_task = _strip(mark.get("task_id"))
    now_task = _strip(current_task_id) or _strip(sess.get(TASK_ID_FIELD))
    if mark_task and now_task and mark_task != now_task:
        # ⚠️ 标记属于上一轮任务 ⇒ 不授权写稿
        return False, "stale_task"

    return True, "ok"


def bind_creation_commit_task(
    pack: Optional[Dict[str, Any]],
    *,
    task_id: str = "",
    fresh: bool = False,
) -> Dict[str, Any]:
    """把「创作承诺属于哪个任务」绑定到 `intent_pack` 上。

    ## ⚠️ 规则（三条）

    | 情况 | 结果 |
    |---|---|
    | **取不到任务身份**（`task_id` 为空） | **不写**绑定（无法证明归属） |
    | 已有绑定 且 **不是** `fresh` | **不覆盖**（旧承诺不被新任务「洗白」） |
    | `fresh=True`（用户本轮**重新确认**了方向） | **覆盖**为当前任务 |

    ## ⚠️ 为什么「不覆盖」是默认值

    `intent_pack` 跨任务**累积合并、永不清空** ⇒ 若每次都覆盖，
    上一轮任务的旧承诺会被新任务「洗白」⇒ 归属校验形同虚设。

    ⇒ 只有**用户本轮确实重新确认了方向**（`fresh=True`）才允许覆盖 ——
    这是用户主动的重新承诺，不是继承。

    ## 返回
    新 `pack`（**不修改**入参）。
    """
    out = dict(pack or {})
    tid = _strip(task_id)
    if not tid:
        # ⚠️ 取不到任务身份 ⇒ 无法证明归属 ⇒ 不写。
        return out
    if fresh:
        out[COMMIT_TASK_FIELD] = tid
        return out
    if _strip(out.get(COMMIT_TASK_FIELD)):
        # ⚠️ 已有绑定 ⇒ 保持（不覆盖）
        return out
    out[COMMIT_TASK_FIELD] = tid
    return out


def mark_deep_dive_done(
    *,
    task_id: str = "",
    direction: str = "",
    result_version: str = "",
    completed_at: str = "",
) -> Dict[str, Any]:
    """构造「第二轮定向研究已完成」标记（写回 session 用）。

    ⚠️ **只在真正完成第二轮研究后调用** —— 不得在「用户刚点选方向」时调用。
    """
    return {
        "task_id": _strip(task_id),
        "direction": _strip(direction),
        "result_version": _strip(result_version),
        "completed_at": _strip(completed_at),
    }


# ══ ④ 创作承诺的当前任务归属 ════════════════════════════════════════


def resolve_creation_commit(
    session: Optional[Dict[str, Any]],
) -> Tuple[bool, str]:
    """判定「本 session 是否有**当前任务有效**的创作承诺」。

    ## 返回
    `(是否有效, 原因码)`

    ## 原因码
    | 码 | 含义 |
    |---|---|
    | `ok` | 有效 |
    | `no_commitment` | 完全没有创作承诺 |
    | `stale_commitment` | 有承诺，但**不属于当前任务**（旧承诺残留） |
    | `unknown_task` | 有承诺，但**无法判定**归属（历史会话 / 无任务身份） |

    ## ⚠️ 与 `hasCreationCommitForWrite()` 的关系

    本函数**只**回答「这个承诺是不是**当前任务**的」——
    「有没有承诺」由 `hasCreationCommitForWrite()` 回答。
    两者**不合并**（避免把「有承诺」和「承诺有效」混为一谈）。

    ## ⚠️ **S8 批次 4.5 · M2-a：本函数**不**判「方向这一环」**

    「方向已承诺 / 写稿已就绪」是**另外两个独立状态** ——
    见本模块的 `direction_of()` 与 `resolve_write_readiness()`。

    ⚠️ **不要**在这里加「方向未选」的拒绝 ——
    本函数回答的是「**承诺归属**」，而「方向」是**另一个维度**。
    混在一起会破坏既有语义：
    `brief.creation_goal`（用户一开始就说明了创作意图）
    是一个**有效承诺来源**，但它**不等于**「用户点选了某个方向」。
    """
    sess = session or {}
    pack = _as_dict(sess.get("intent_pack"))
    brief = _as_dict(sess.get("research_brief"))
    sel = _as_dict(sess.get("selected_opportunity"))

    # ── ① 有没有承诺（与前端 `hasCreationCommitForWrite` 同口径）─────────
    has_any = False
    if str(brief.get("creation_goal") or "").strip():
        has_any = True
    if str(pack.get("confirmed_title") or "").strip():
        has_any = True
    if str(pack.get("confirmed_angle") or "").strip():
        has_any = True
    if str(sel.get("title") or "").strip():
        has_any = True
    snap = _as_dict(sel.get("snapshot"))
    if str(snap.get("title") or "").strip():
        has_any = True
    if not has_any:
        return False, "no_commitment"

    # ── ② 归属校验 ────────────────────────────────────────────────────
    #
    # ⚠️ **两类承诺的归属语义不同** —— 必须分开处理：
    #
    # | 来源 | 归属锚点 | 为什么 |
    # |---|---|---|
    # | `brief.creation_goal` | **Brief 本身** | Brief 随每次研究请求**整体替换** ⇒ 它**天然**是当前任务的 |
    # | `pack.confirmed_title/angle` | `intent_pack.creation_commit_task_id` | IntentPack 跨任务**累积合并、永不清空** ⇒ 需显式绑定 |
    #
    # ⚠️ 若把 Brief 也套上「必须显式绑定」的规则，
    #    则「用户在一开始就说明创作意图」的正常路径会被误拒
    #    （Brief 里有 creation_goal，但 `intent_pack` 还没有绑定）⇒ **误伤**。
    brief_goal = str(brief.get("creation_goal") or "").strip()
    pack_title = str(pack.get("confirmed_title") or "").strip()
    pack_angle = str(pack.get("confirmed_angle") or "").strip()

    # ⚠️ **直接调用权威实现**，不在本模块保留转发壳（2026-12-06 清理）。
    #    权威来源 = `research_authorization.current_task_id()`（授权记录优先）。
    now_task = auth_mod.current_task_id(sess)

    # ── ②-0 会话是**S8 批次 2 之前创建的老会话**──────────────────────
    #
    # ⚠️ 老会话**不存在**「跨任务残留」这回事 ——
    #    它压根没有「任务」这个维度，也就谈不上「承诺属于上一轮任务」。
    #    ⇒ 保守地拒绝它，等于把**所有老会话**的写稿路径都堵死 ⇒ **误伤**。
    #    ⇒ 判为有效（等价于旧行为）。
    #
    # ⚠️⚠️ **判据不是「没有任务身份」** —— 那是**错的**：
    #    **批次 2 之后创建的新会话在授权之前也没有任务身份**
    #    ⇒ 按「没有任务身份」豁免会让**新会话绕过承诺归属校验**（实测确认）。
    # ⇒ 必须用 `is_legacy_session()`（按 `research_authorization` 键是否存在判定）。
    #
    # ⚠️ 一旦这个会话**有了**任务身份（用户又发起了新研究），
    #    就走下面的分支 ⇒ 旧承诺会被正确判为 `stale_commitment`。
    if is_legacy_session(sess):
        return True, "ok"

    # ── ②-a 只有 Brief 的创作目标（用户一开始就说明了创作意图）────────────
    #
    # ⚠️ Brief 的 `creation_goal` 是**用户本轮明确表达的创作交付目标**，
    #    且 Brief 随本次研究请求**整体替换** ⇒ 不存在跨任务残留问题。
    if brief_goal and not pack_title and not pack_angle:
        return True, "ok"

    # ── ②-b IntentPack 的确认方向 ⇒ 必须绑定到**当前任务** ─────────────
    commit_task = str(pack.get(COMMIT_TASK_FIELD) or "").strip()
    if not commit_task:
        # ⚠️ 有任务身份但承诺**未绑定** ⇒ 无法证明是当前任务的承诺。
        #    ⇒ 保守：判为无效（不误触发 Writer）。
        return False, "unknown_task"

    if commit_task != now_task:
        # ⚠️ 旧承诺残留 —— 当前任务尚未确认创作方向。
        return False, "stale_commitment"
    return True, "ok"


def resolve_write_readiness(
    session: Optional[Dict[str, Any]],
) -> Tuple[bool, str]:
    """判定「**写稿已就绪**」—— 能否进入 Writer（出口③）。

    ## ⚠️ 与 `resolve_creation_commit()` 的分工

    | 函数 | 回答的问题 |
    |---|---|
    | `resolve_creation_commit()` | 「这个创作承诺是不是**当前任务**的」 |
    | **`resolve_write_readiness()`** | 「现在**能不能**进 Writer」 |

    ⇒ **写稿就绪 = 承诺有效 + 第二轮研究已完成**。

    ## 返回
    `(是否就绪, 原因码)`

    ## 原因码
    | 码 | 含义 |
    |---|---|
    | `ok` | 就绪 |
    | `no_commitment` | 完全没有创作承诺 |
    | `no_direction` | **方向未选** |
    | `deep_dive_pending` | **有方向，但第二轮研究未完成** |
    | `stale_direction` | 第二轮完成过，但方向已变 |
    | `stale_task` | 第二轮完成过，但属于上一轮任务 |

    ## ⚠️ **不要求用户勾选 Findings**
    总计划不变量：「**「确认发现」≠「决定以它为题写稿」**」⇒
    本函数**不**检查 `research_findings_selection`。

    ## ⚠️ **判定顺序（不可调换）**

    1. **先**判「承诺归属」—— `resolve_creation_commit` 负责；
       ⚠️ **老会话豁免必须在这里生效**（见下）；
    2. **再**判「方向这一环」—— 没有方向 ⇒ `no_direction`；
    3. **后**判「第二轮已完成」—— `session.deep_dive` 标记。

    ## ⚠️ **老会话豁免（S8 批次 4 既定原则，不得破坏）**

    **S8 批次 4 已确立**：老会话（批次 2 之前、没有任务身份）
    ⇒ 写稿路径**不得被堵死** —— 它压根没有「任务」这个维度。

    ⇒ 老会话**豁免本门禁** ⇒ 判为就绪。
    ⇒ 一旦该会话**有了**任务身份（用户又发起了新研究），
    就走正常分支 ⇒ 旧承诺会被正确判为 `stale_commitment`。
    """
    sess = session or {}

    # ── ① 承诺归属（当前任务？）────────────────────────────────────────
    commit_ok, commit_reason = resolve_creation_commit(sess)
    if not commit_ok:
        return False, commit_reason

    # ── ①-b ⚠️ **老会话豁免**（S8 批次 4 既定原则）─────────────────────
    #
    # ⚠️ 没有任务身份 ⇒ 不存在「跨任务残留」⇒ 不该被新门禁拦下。
    # ⚠️ **必须在方向判定之前** —— 否则老会话会因「没有方向」被误杀。
    #
    # ⚠️⚠️ **但判据不是「没有任务身份」** —— 那是**错的**：
    #    **批次 2 之后创建的新会话在授权之前也没有任务身份**
    #    ⇒ 按「没有任务身份」豁免会让**新会话绕过全部写稿门禁**（实测确认）。
    # ⇒ 必须用 `is_legacy_session()`（按 `research_authorization` 键是否存在判定）。
    if is_legacy_session(sess):
        return True, "ok"

    # ── ② 方向这一环（独立维度）────────────────────────────────────────
    # ⚠️ `brief.creation_goal` **不算**「方向已承诺」——
    #    那是「用户一开始就说明了创作意图」（任务起点），
    #    不是「用户在方向卡上点选了某个方向」。
    if not direction_of(sess):
        return False, "no_direction"

    # ── ②-b ⚠️ **用户显式选择「仅用已选样本去写稿」** ────────────────────
    #
    # ⚠️ 这是**用户主动跳过第二轮**的合法路径（`skipToWriteWithSamples`）。
    #    用户已经明确说了「不用再采了，就用这些」⇒
    #    **不得**要求他先跑第二轮（那是在强迫用户做他已经拒绝的事）。
    #
    # ⚠️ 这是**独立于第二轮**的第三条路：
    #    | 路径 | 含义 |
    #    |---|---|
    #    | 第二轮完成 | 正常路径 |
    #    | **显式跳过** | 用户主动放弃第二轮 |
    pack = _as_dict(sess.get("intent_pack"))
    if pack.get("allow_write_with_samples"):
        return True, "ok"

    # ── ③ 第二轮定向研究是否已完成 ─────────────────────────────────────
    ready, reason = is_write_ready(sess)
    if ready:
        return True, "ok"
    # ⚠️ `direction_of` 已保证方向存在 ⇒ 此处只可能是「第二轮未完成 / 标记失效」
    return False, reason


# ══ ⑤ M2-g 守卫：第一轮不产生正式 Findings ═══════════════════════════


def is_first_round(session: Optional[Dict[str, Any]]) -> bool:
    """本 session 处于**第一轮**（摸底与方向选择）吗？

    ## ⚠️ 判据 = **一个标记**

    `session.first_round` —— 在**第一轮摸底采集完成**时由后端写入
    （`routes_research_session.sync_run_materials`，`phase == "exploratory"`）。

    ⇒ 守卫只读**一个字段**，不做任何推导。

    ## ⚠️ 为什么用标记而不是推导

    早前实现试图从 `stage` / `material_refs` / `intent_pack` **推导**轮次
    ⇒ 需要五六个条件，每个都有例外（`evidence_ready` 可能来自三条不同路径、
    targeted 材料可能是历史遗留、方向可能是残留……）
    ⇒ 复杂度高，且**必然有漏判**（实测已漏判多个真实会话）。

    ⇒ 「第一轮」本质是**流程状态**，直接打标记最简单也最可靠。

    ## ⚠️ 三条例外（放行）

    | 情况 | 为什么放行 |
    |---|---|
    | 老会话（批次 2 之前创建） | 它压根没有轮次概念（批次 4 既定原则） |
    | 用户显式「仅用已选样本去写稿」 | 该路径**主动放弃**第二轮，不需要研究 |
    | 补采确认（`supplement_confirmed`） | 批次 3 闭环必须能跑（调用方判断） |

    ## ⚠️ 标记缺失时怎么办

    **老会话**没有该字段 ⇒ 放行（见上表）。
    **新会话**若在第一轮摸底完成前就调 `run_research` ⇒ 标记也没有
    ⇒ 此时也放行 ⇒ **可能白花一次 LLM 成本**
    ⇒ 保守选择：**误放行**优于**误拦截**（后者会让用户无法完成研究）。
    """
    sess = session if isinstance(session, dict) else {}

    # ① 老会话豁免（批次 2 之前创建的会话没有轮次概念）
    if is_legacy_session(sess):
        return False

    # ② 用户显式放弃第二轮（skipToWriteWithSamples）⇒ 该路径本就不需要第二轮
    # ⚠️ 与 resolve_write_readiness 的 ②-b 分支**同口径**。
    pack = _as_dict(sess.get("intent_pack"))
    if pack.get("allow_write_with_samples"):
        return False

    # ③ ✅ 唯一判据：读标记
    # ⚠️ 标记**只在第一轮摸底采集完成时写**，第二轮不会清它
    #    （第二轮之后标记仍为 True ⇒ 靠 `clear_first_round` 清）。
    return bool(sess.get(FIRST_ROUND_FIELD))


def clear_first_round(session_id: str) -> None:
    """清除「第一轮」标记（进入第二轮时调用）。

    ⚠️ 由**第二轮定向采集完成**的路径调用（`sync_run_materials`，
    `phase == "targeted"`）⇒ 此后不再是第一轮。
    """
    from app.services.research import session_store as _store

    try:
        _store.patch_session(session_id, {FIRST_ROUND_FIELD: False})
    except Exception:  # noqa: BLE001
        pass
