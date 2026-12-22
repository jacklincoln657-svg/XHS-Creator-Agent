"""
将已确认的研究/创作意图压成写稿可用的短上下文。
不调用 LLM；无字段时返回空串（安全降级）。
subject（研究主题）与 task_goal（创作目标）分开展示，不混为一谈。
"""

from __future__ import annotations

from typing import Any, Dict, Optional, Tuple

# 前端 research「最终创作要求」并入 task_goal 时使用的标记；非新 API 字段。
WRITING_CONSTRAINTS_HEADER = "【最终创作要求】"


def strip_writing_constraints_block(task_goal: str) -> str:
    """去掉已附加的最终创作要求块，避免重复拼接。"""
    raw = (task_goal or "").strip()
    if not raw:
        return ""
    header = WRITING_CONSTRAINTS_HEADER
    if raw.startswith(header):
        return ""
    sep = "\n\n" + header
    idx = raw.find(sep)
    if idx >= 0:
        return raw[:idx].strip()
    # 兼容单换行
    sep2 = "\n" + header
    idx2 = raw.find(sep2)
    if idx2 >= 0:
        return raw[:idx2].strip()
    return raw


def split_writing_constraints(task_goal: str) -> Tuple[str, str]:
    """拆成 (目标正文, 最终创作要求)。无标记则要求为空串。"""
    raw = (task_goal or "").strip()
    if not raw:
        return "", ""
    header = WRITING_CONSTRAINTS_HEADER
    if raw.startswith(header):
        rest = raw[len(header) :].lstrip("\n").strip()
        return "", rest
    for sep in ("\n\n" + header + "\n", "\n\n" + header, "\n" + header + "\n", "\n" + header):
        idx = raw.find(sep)
        if idx >= 0:
            body = raw[:idx].strip()
            constraints = raw[idx + len(sep) :].strip()
            return body, constraints
    return raw, ""


def merge_writing_constraints_into_task_goal(
    task_goal: str, writing_constraints: str
) -> str:
    """
    将用户确认的最终创作要求并入 task_goal（供 /agent/run 既有字段传递）。
    空约束 → 只保留目标正文；不把研究反馈自动写入。
    """
    base = strip_writing_constraints_block(task_goal)
    constraints = (writing_constraints or "").strip()
    if not constraints:
        return base
    if not base:
        return f"{WRITING_CONSTRAINTS_HEADER}\n{constraints}"
    return f"{base}\n\n{WRITING_CONSTRAINTS_HEADER}\n{constraints}"


def extract_intent_fields(
    *,
    research_subject: str = "",
    task_goal: str = "",
    content_angle: str = "",
    brief: Optional[Dict[str, Any]] = None,
    creation_goal: str = "",
    research_request: str = "",
) -> Dict[str, str]:
    """优先用显式参数；否则从 brief dict 读取（不编造）。"""
    subject = (research_subject or "").strip()
    goal = (task_goal or "").strip()
    angle = (content_angle or "").strip()
    c_goal = (creation_goal or "").strip()
    r_req = (research_request or "").strip()
    if brief and isinstance(brief, dict):
        if not subject:
            subject = str(brief.get("subject") or "").strip()
        if not goal:
            goal = str(brief.get("task_goal") or "").strip()
        if not angle:
            angle = str(brief.get("content_angle") or "").strip()
        if not c_goal:
            c_goal = str(brief.get("creation_goal") or "").strip()
        if not r_req:
            r_req = str(brief.get("research_request") or "").strip()
    return {
        "research_subject": subject,
        "task_goal": goal,
        "content_angle": angle,
        "creation_goal": c_goal,
        "research_request": r_req,
    }


def extract_goal_fields_from_brief(brief: Optional[Dict[str, Any]]) -> Dict[str, str]:
    """从 ResearchBrief dict 抽出 B1/B2 目标字段（缺省为空串）。"""
    return extract_intent_fields(brief=brief if isinstance(brief, dict) else None)


def has_assisted_creation_commitment(
    *,
    creation_goal: str = "",
    selected_opportunity_snapshot: Any = None,
    aligned_intent_context: str = "",
    confirmed_title: str = "",
    confirmed_angle: str = "",
) -> bool:
    """Assisted 写稿是否已具备创作承诺（非研究任务背景）。

    满足任一即可：非空 creation_goal / 确认快照 title / IntentPack 确认 /
    aligned 块含敲定方向。task_goal 不算。
    """
    if (creation_goal or "").strip():
        return True
    if (confirmed_title or "").strip() or (confirmed_angle or "").strip():
        return True
    snap = selected_opportunity_snapshot
    if snap is not None:
        data = snap.model_dump(mode="json") if hasattr(snap, "model_dump") else dict(snap or {})
        if str(data.get("title") or "").strip():
            return True
    aligned = (aligned_intent_context or "").strip()
    if aligned and (
        "敲定方向：" in aligned
        or "用户已确认的创作方向" in aligned
        or "最终确认的创作承诺" in aligned  # 旧 handoff 兼容
        or "用户已对齐创作意向" in aligned
    ):
        return True
    return False


def resolve_final_creation_goal(
    *,
    creation_goal: str = "",
    intent_pack: Optional[Dict[str, Any]] = None,
    confirmed_title: str = "",
    confirmed_angle: str = "",
) -> str:
    """返回用户**明确**的交付承诺字段值（P2-A）。

    - 只回传 `creation_goal`（及兼容形参位上的同名字段）。
    - **不再**用确认标题 / angle 填充或覆盖该字段。
    - 空串 = 用户未提出明确交付承诺；**不得**用 task_goal 冒充。
    - 标题/角度组织写稿请用 `infer_execution_goal`。

    `intent_pack` / `confirmed_*` 形参保留以免旧调用方报错，**本函数忽略其内容**。
    """
    _ = intent_pack, confirmed_title, confirmed_angle  # 兼容旧签名；不参与承诺解析
    return (creation_goal or "").strip()


def infer_execution_goal(
    *,
    confirmed_title: str = "",
    confirmed_angle: str = "",
    content_angle: str = "",
    subject: str = "",
) -> str:
    """Agent **推断执行目标**（非用户承诺；P2-A）。

    在 creation_goal 为空、但主题/确认标题/角度足以组织一般写作时使用。
    不得回写 ResearchBrief.creation_goal；不充分时返回空，不强制编造。
    """
    title = (confirmed_title or "").strip()
    angle = (confirmed_angle or content_angle or "").strip()
    if title and angle and angle not in title:
        return f"{title}｜{angle}"
    if title:
        return title
    if angle:
        return angle
    # 仅有 subject 过弱，不单独冒充「可执行写作目标」
    _ = subject
    return ""


def has_writing_intent(subject: str = "", task_goal: str = "") -> bool:
    return bool((subject or "").strip() or (task_goal or "").strip())


def confirmed_direction_text(confirmed_title: str, confirmed_angle: str) -> str:
    """把用户已确认的方向拼成一段可读文本。

    ⚠️ **2026-12-02**：判定外部源需求时必须知道用户真正要写哪个方向。
       ⚠️ 与 `compose_ammo_goal` 同源 ⇒ **不另立一套判定**。

    ⚠️ 语义边界：返回值只是**检索/判定信号**，**不是**「创作承诺」。
    """
    parts = [
        x
        for x in (
            str(confirmed_title or "").strip(),
            str(confirmed_angle or "").strip(),
        )
        if x
    ]
    return "；".join(parts)


def compose_ammo_goal(
    *,
    research_subject: str = "",
    task_goal: str = "",
    content_angle: str = "",
    creation_goal: str = "",
    confirmed_title: str = "",
    confirmed_angle: str = "",
) -> str:
    """供 build_writing_ammo(goal=...) 使用的短查询串；主题与目标拼接，便于相关排序。

    B2.1：有 creation_goal（最终创作承诺）时优先用它。
    无创作承诺时仍可用 task_goal 文本做材料相关排序（检索信号），
    **不**表示已确认创作交付——调用方不得据此标注「创作目标」。

    ⚠️ **2026-12-02（B2 / C4 修复）**：补上 `confirmed_title` / `confirmed_angle`。

    ## 为什么（实测证据）

    2026-12-01 真实走查的 `00_input_notes.json` 实测：

    ```
    "ammo_goal": "《红楼梦》林黛玉人物分析 面向小红书读者做一篇林黛玉的人物分析笔记"
    ```

    ⚠️ **缺了 `confirmed_title`**（"为黛玉正名：敏感是清醒不是作"）
    ⇒ 素材相关排序的**主题分里没有用户真正敲定的方向**
    ⇒ 用户勾的笔记按「泛主题」排，而不是按「他要写的那个方向」排。

    ## 口径（⚠️ 不得越界）

    | 字段 | 语义 | 用途 |
    |---|---|---|
    | `confirmed_title` | 用户**已确认的创作方向**（标题） | ✅ **纳入排序信号** |
    | `confirmed_angle` | 用户**已确认的切入角度** | ✅ 纳入排序信号 |
    | `creation_goal` | 用户**明确交付承诺** | ✅ 原本就优先 |

    ⚠️ 这些都只是**检索/排序信号**，**不是**「创作承诺」——
       调用方不得据此标注「创作目标」（那是 `creation_goal` 的语义）。

    ⚠️ `confirmed_title` 已在 `intent_pack` / `aligned_intent_context` 里，
       **不是新增字段**，只是把既有信息接进排序。
    """
    c_goal = (creation_goal or "").strip()
    goal_body = strip_writing_constraints_block(task_goal) if (task_goal or "").strip() else ""
    # 排序信号：创作承诺优先；否则用任务背景帮助找相关材料（非创作承诺语义）
    primary = c_goal or goal_body
    # ⚠️ **B2**：用户已确认的方向也参与排序（此前完全缺失 ⇒ 排序退化）
    c_title = (confirmed_title or "").strip()
    c_angle = (confirmed_angle or "").strip()
    parts = [
        (research_subject or "").strip(),
        primary,
        # ⚠️ 确认方向**优先于** content_angle（它更贴近用户真正要写的东西）
        c_title or ((content_angle or "").strip() if not c_goal else ""),
        c_angle,
    ]
    return " ".join(p for p in parts if p)


def merge_writing_context_blocks(*blocks: str) -> str:
    """拼接非空上下文块；不改 Prompt 模板，仅扩充 task_context 文本。"""
    parts = [b.strip() for b in blocks if (b or "").strip()]
    return "\n\n".join(parts)


def format_intent_pack_block(pack: Optional[Dict[str, Any]]) -> str:
    """将 Intent Pack 压成 Writer 上下文块；空包返回空串。

    P2-A2：块内标题/角度 = 用户**已确认的创作方向**（切入与组织写稿），
    **不是**新的用户交付承诺，也**不得**覆盖 Brief.creation_goal。
    用户明确交付承诺仍只由 creation_goal 表达（可空）。
    """
    if not pack or not isinstance(pack, dict):
        return ""
    title = str(pack.get("confirmed_title") or "").strip()
    angle = str(pack.get("confirmed_angle") or "").strip()
    constraints = str(pack.get("writing_constraints") or "").strip()
    kept = [str(x).strip() for x in (pack.get("kept_sample_note_ids") or []) if str(x).strip()]
    kws = [str(x).strip() for x in (pack.get("targeted_keywords") or []) if str(x).strip()]
    if not (title or angle or constraints or kept or kws):
        return ""
    lines = ["【用户已确认的创作方向】"]
    if title:
        lines.append(f"敲定方向：{title}")
    if angle:
        lines.append(f"切入角度：{angle}")
    if constraints:
        lines.append(f"写稿约束/点名/避坑：{constraints}")
    if kept:
        lines.append("点名保留的样本笔记 id：" + "、".join(kept[:12]))
    if kws:
        lines.append("定向检索意向词：" + "、".join(kws[:8]))
    lines.append(
        "约束：正文应落实上述已确认的创作方向（标题/角度为切入与组织依据）；"
        "本块不是用户明确提出的交付承诺，不得冒充或覆盖 Brief.creation_goal；"
        "若上方另有「创作目标」字段，以该字段表达用户交付承诺；"
        "创作目标为空时，不得把本块标题/角度升格为用户明确承诺；"
        "研究发现的核验切口不得静默替换已确认方向；"
        "下方材料仅为证据，不得把未选中的摸底噪声主题带偏全文。"
    )
    return "\n".join(lines)


def format_task_context(
    *,
    research_subject: str = "",
    task_goal: str = "",
    content_angle: str = "",
    creation_goal: str = "",
    research_request: str = "",
    writing_constraints: str = "",
    inferred_execution_goal: str = "",
) -> str:
    """
    注入选题/正文 Prompt 的短块。无意图时返回空串。
    明确：词频/洞察仅为辅助，不得凌驾于确认主题与目标。
    task_goal 可含【最终创作要求】块（由 research UI 合并），会拆成独立行展示。

    P2-A / B2.1：
    - 仅当 creation_goal 非空时输出「创作目标：」行（用户明确交付承诺）。
    - creation_goal 为空时，task_goal 只作为「任务背景」，**禁止**标成创作目标。
    - inferred_execution_goal 单独标注为「推断执行目标」，不得冒充创作目标。
    - research_request / writing_constraints 分列；content_angle 是确认切入方向。
    """
    subject = (research_subject or "").strip()
    goal_raw = (task_goal or "").strip()
    angle = (content_angle or "").strip()
    c_goal = (creation_goal or "").strip()
    inferred = (inferred_execution_goal or "").strip()
    r_req = (research_request or "").strip()
    wc_explicit = (writing_constraints or "").strip()
    goal_body, wc_from_goal = split_writing_constraints(goal_raw)
    wc = wc_explicit or wc_from_goal
    if not subject and not goal_body and not wc and not c_goal and not r_req and not inferred:
        return ""

    if c_goal:
        lines = ["【本次确认的创作任务】"]
    else:
        lines = ["【本次任务上下文】"]
    if subject:
        lines.append(f"研究主题：{subject}")
    if c_goal:
        lines.append(f"创作目标：{c_goal}")
        # 旧总线保留可见，避免丢失研究/纪律原文，但不标成创作目标
        if goal_body and goal_body != c_goal:
            lines.append(f"任务背景（旧 task_goal，非创作承诺）：{goal_body}")
    elif goal_body:
        # B2.1：空 creation_goal 不得把 task_goal 升级为创作承诺
        lines.append(f"任务背景（非自动创作承诺）：{goal_body}")
    if inferred and inferred != c_goal:
        lines.append(
            f"推断执行目标：{inferred}"
            "（Agent 工作假设，仅供组织写稿；不得冒充用户明确交付承诺）"
        )
    if r_req:
        lines.append(f"研究请求：{r_req}")
    if angle:
        if c_goal:
            lines.append(
                f"内容角度：{angle}"
                "（已确认切入方向；服务于上方创作目标；"
                "不得单独将研究方法/核验过程升级为文章主题）"
            )
        else:
            lines.append(
                f"内容角度：{angle}"
                "（已确认切入方向；当前无用户明确交付承诺时，"
                "可与推断执行目标一并组织写稿，但不得升格为用户承诺）"
            )
    if wc:
        lines.append(f"最终创作要求：{wc}")
    if c_goal:
        lines.append(
            "约束：选题与正文必须围绕上述研究主题与创作目标；"
            "研究请求只指导查证与补事实，不自动成为文章卖点；"
            "若有「最终创作要求」须遵守；"
            "下方关键词、标签、洞察与互动量仅作辅助证据，"
            "不得因某词统计频次高就把内容带向无关主题。"
        )
    else:
        lines.append(
            "约束：当前无用户明确提出的交付承诺；"
            "推断执行目标（若有）仅供组织当前写稿，不得冒充用户承诺，"
            "也不得因未完全满足推断目标而判定用户交付失败；"
            "任务背景与研究请求仅供理解与查证，不得自动升级为已确认写稿主轴；"
            "下方关键词、标签、洞察与互动量仅作辅助证据。"
        )
    return "\n".join(lines)
