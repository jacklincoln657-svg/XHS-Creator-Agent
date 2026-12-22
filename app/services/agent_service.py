import json
from pathlib import Path
from typing import Any, Dict, List, Optional

from app.models.schemas import (
    NoteItem,
    AgentRunRequest,
    AgentRunResponse,
    AgentGeneratedTopicWithContents,
    TopicGenerateRequest,
    ContentGenerateRequest,
)
from app.services.analysis_service import analyze_notes
from app.services.topic_service import generate_topics
from app.services.content_service import generate_contents
from app.services.writing_ammo import build_writing_ammo
from app.services.material_blocks import (
    _as_block_text,
    merge_material_blocks,
    merge_strategy_insight_blocks,
)
from app.services.writing_intent import (
    compose_ammo_goal,
    confirmed_direction_text,
    format_task_context,
    merge_writing_context_blocks,
)
from app.services.shared_creation_core import STRATEGY_SKIPPED


def _resolve_confirmed_direction(request: AgentRunRequest) -> tuple[str, str]:
    """取出用户**已确认的创作方向**（标题 / 切入角度），供素材排序用。

    ⚠️ **2026-12-02（B2 / C4 修复）**。

    ## 为什么

    `compose_ammo_goal()` 此前只拼 subject + creation_goal/task_goal
    ⇒ 用户真正敲定的标题**完全不参与素材相关排序**
    （实测 2026-12-01 走查的 `00_input_notes.json`：
    `ammo_goal` = "《红楼梦》林黛玉人物分析 面向小红书读者做一篇林黛玉的人物分析笔记"
    —— 缺了 `confirmed_title`「为黛玉正名：敏感是清醒不是作」）。

    ## 数据来源（⚠️ 只用既有快照，**不新增字段**）

    | 优先级 | 来源 | 字段 |
    |---|---|---|
    | 1 | `selected_opportunity_snapshot`（handoff 确认快照） | `title` / `audience_need` |
    | 2 | `selected_opportunity_snapshot`（preview 选择） | 同上 |

    ⚠️ **只从 `selected_opportunity_snapshot` 取** ——
    它是**用户确认过的那一条**（含 handoff 快照与 preview 选择）。
    ⚠️ **不解析 `aligned_intent_context` 文本** —— 那是从 IntentPack 渲染的**块文本**，
    解析它等于「对展示文本做二次解析」（脆 + 违反规则 §2.1 的单一判定）。

    ## 语义边界

    ⚠️ 返回值只是**检索/排序信号**，**不是**「创作承诺」
    ⇒ 调用方不得据此标注「创作目标」（那是 `creation_goal` 的语义）。

    ## 返回

    `(confirmed_title, confirmed_angle)`；没有确认方向时都是空串。
    """
    snap = getattr(request, "selected_opportunity_snapshot", None)
    if snap is None:
        return "", ""
    data = (
        snap.model_dump(mode="json")
        if hasattr(snap, "model_dump")
        else dict(snap or {})
    )
    title = str(data.get("title") or "").strip()
    angle = str(data.get("audience_need") or data.get("angle") or "").strip()
    return title, angle


def resolve_enable_creation_core(request: AgentRunRequest) -> bool:
    """正式创作路径强制开启 Strategy+Critic；纯脚本/旧 API 无标记时仍尊重缺省 False。

    正式标记（任一即可）：
      · 调用方显式 enable_creation_core=True
      · selected_opportunity_snapshot 带有效 title（handoff 快照）
      · opportunity_preview_id + selected_opportunity_index（已选机会）
      · aligned_intent_context 非空（选题研讨 Intent Pack）
    """
    if bool(getattr(request, "enable_creation_core", False)):
        return True
    snap = getattr(request, "selected_opportunity_snapshot", None)
    if snap is not None:
        data = (
            snap.model_dump(mode="json")
            if hasattr(snap, "model_dump")
            else dict(snap or {})
        )
        if str(data.get("title") or "").strip():
            return True
    preview_id = getattr(request, "opportunity_preview_id", None)
    selected_idx = getattr(request, "selected_opportunity_index", None)
    if preview_id is not None and selected_idx is not None:
        return True
    if str(getattr(request, "aligned_intent_context", "") or "").strip():
        return True
    return False


def load_sample_notes() -> List[NoteItem]:
    file_path = Path("data/raw/sample_notes.json")
    if not file_path.exists():
        return []
    with open(file_path, "r", encoding="utf-8") as f:
        data = json.load(f)
    return [NoteItem(**item) for item in data]


def opportunity_summary_text(request: AgentRunRequest) -> str:
    """已确认选题摘要（title | audience_need | novelty | limitations）。

    与 writing_constraints（用户确认的硬约束）语义分离，不合并成一个模糊文本字段。
    """
    snap = getattr(request, "selected_opportunity_snapshot", None)
    if snap is None:
        return ""
    if hasattr(snap, "model_dump"):
        data = snap.model_dump(mode="json")
    else:
        data = dict(snap or {})
    parts = [
        str(data.get("title") or "").strip(),
        str(data.get("audience_need") or "").strip(),
        str(data.get("novelty") or "").strip(),
        str(data.get("limitations") or "").strip(),
    ]
    return " | ".join(p for p in parts if p)


def resolve_pipeline_notes(request: AgentRunRequest) -> List[NoteItem]:
    """
    解析 Writer 笔记来源（不调用 LLM）。

    material_source 显式时：
    - items：必须非空 list(request.items)
    - demo_sample：仅 load_sample_notes()；文件缺失或空 → ValueError
    - theme_only：返回 []，不加载 sample；调用方须已校验主题/目标

    material_source 缺省（旧客户端）：
    - items is not None（含 []）：只用 items；空则硬失败
    - items is None：回退 sample_notes.json
    """
    source = getattr(request, "material_source", None)
    if source == "items":
        notes = list(request.items or [])
        if not notes:
            raise ValueError(
                "material_source=items 需要非空 items；"
                "无材料请改用 theme_only，演示请用 demo_sample。"
            )
        return notes
    if source == "demo_sample":
        notes = load_sample_notes()
        if not notes:
            raise ValueError(
                "material_source=demo_sample 但 data/raw/sample_notes.json "
                "不存在或为空；请准备演示样本或改用 items / theme_only。"
            )
        return notes
    if source == "theme_only":
        return []
    # 旧兼容
    if request.items is not None:
        notes = list(request.items)
        if not notes:
            raise ValueError(
                "没有可用笔记：无法在无有效样本时继续生成研究/文案。"
                "请先完成检索并确保 deep_accepted>0，或准备 data/raw/sample_notes.json 供离线演示。"
            )
        return notes
    notes = load_sample_notes()
    if not notes:
        raise ValueError(
            "没有可用笔记：无法在无有效样本时继续生成研究/文案。"
            "请先完成检索并确保 deep_accepted>0，或准备 data/raw/sample_notes.json 供离线演示。"
        )
    return notes


async def run_agent_pipeline(request: AgentRunRequest) -> AgentRunResponse:
    """Agent 编排入口（async 包装层）。

    实际编排在 `run_agent_pipeline_sync`（同步）中执行，通过
    `asyncio.to_thread` 放到工作线程，**不阻塞 FastAPI 事件循环**。

    为什么需要这一层：外部事实研究是同步阻塞调用（Tavily + HTML 抓取 +
    LLM 判定，实测 20–40 秒）。若直接在事件循环里同步执行，会卡住
    整个服务的其他请求。本函数体内原本没有任何 await，因此包到线程里
    不改变任何并发语义。
    """
    import asyncio

    return await asyncio.to_thread(run_agent_pipeline_sync, request)


def run_agent_pipeline_sync(request: AgentRunRequest) -> AgentRunResponse:
    """
    Note source（见 resolve_pipeline_notes）：
    - 显式 material_source：items / demo_sample / theme_only
    - 缺省：items 非 None 用 items；None 回退 sample（旧客户端）

    theme_only：notes=[]，不加载 sample；须有 research_subject 或 task_goal。
    可选 research_subject / task_goal / content_angle 注入选题/正文上下文。
    """
    from app.services.debug_artifacts import new_run_id, save_stage
    from app.services.writing_intent import has_assisted_creation_commitment

    run_id = new_run_id("agent")
    subject = (request.research_subject or "").strip()
    task_goal = (request.task_goal or "").strip()
    angle = (request.content_angle or "").strip()
    creation_goal = str(getattr(request, "creation_goal", "") or "").strip()
    research_request = str(getattr(request, "research_request", "") or "").strip()
    writing_constraints_early = str(
        getattr(request, "writing_constraints", "") or ""
    ).strip()
    # P2-A：creation_goal 保持请求原值（可空）；仅空承诺时由确认快照/角度推断执行目标。
    from app.services.writing_intent import infer_execution_goal

    inferred_execution_goal = ""
    if not creation_goal:
        snap0 = getattr(request, "selected_opportunity_snapshot", None)
        if snap0 is not None:
            snap_data0 = (
                snap0.model_dump(mode="json")
                if hasattr(snap0, "model_dump")
                else dict(snap0 or {})
            )
            inferred_execution_goal = infer_execution_goal(
                confirmed_title=str(snap_data0.get("title") or "").strip(),
                confirmed_angle=str(
                    snap_data0.get("audience_need") or snap_data0.get("angle") or ""
                ).strip(),
                content_angle=angle,
                subject=subject,
            )
        if not inferred_execution_goal:
            inferred_execution_goal = infer_execution_goal(
                content_angle=angle,
                subject=subject,
            )

    # B2.3：Assisted 准入——仅 assisted_entry 时检查；不误伤 Direct / 旧通用调用
    if bool(getattr(request, "assisted_entry", False)):
        if not has_assisted_creation_commitment(
            creation_goal=creation_goal,
            selected_opportunity_snapshot=getattr(
                request, "selected_opportunity_snapshot", None
            ),
            aligned_intent_context=str(
                getattr(request, "aligned_intent_context", "") or ""
            ),
        ):
            raise ValueError(
                "Assisted 写稿需要先确认创作方向："
                "请先在选题研讨中确认要写什么（creation_goal 或 IntentPack 确认方向），"
                "纯研究任务不能直接进入写稿。Direct 独立写稿入口不受影响。"
            )

    source = getattr(request, "material_source", None)
    if source == "theme_only" and not (subject or task_goal or creation_goal):
        raise ValueError(
            "material_source=theme_only 需要非空 research_subject、"
            "creation_goal 或 task_goal，且不会加载内置 sample_notes。"
        )

    notes: List[NoteItem] = resolve_pipeline_notes(request)
    intent_block = format_task_context(
        research_subject=subject,
        task_goal=task_goal,
        content_angle=angle,
        creation_goal=creation_goal,
        research_request=research_request,
        writing_constraints=writing_constraints_early,
        inferred_execution_goal=inferred_execution_goal,
    )
    aligned_intent = (getattr(request, "aligned_intent_context", None) or "").strip()
    if aligned_intent:
        intent_block = merge_writing_context_blocks(aligned_intent, intent_block)
    # ⚠️ **2026-12-02（B2 / C4）**：把用户**已确认的方向**接进素材排序信号。
    # ⚠️ 来源**只用既有快照**，不新增字段：
    #   · `selected_opportunity_snapshot`（handoff 确认快照 / preview 选择）
    # ⚠️ 此前 `ammo_goal` 只有 subject + creation_goal/task_goal
    #    ⇒ 用户真正敲定的标题**完全不参与排序**（实测 `00_input_notes.json` 证据）。
    confirmed_title, confirmed_angle = _resolve_confirmed_direction(request)
    ammo_goal = compose_ammo_goal(
        research_subject=subject,
        task_goal=task_goal,
        content_angle=angle,
        creation_goal=creation_goal,
        confirmed_title=confirmed_title,
        confirmed_angle=confirmed_angle,
    )

    # 可选账号定位（复用 data/accounts + intent_analyzer.load_account_profile）
    account_block = ""
    account_profile = None
    account_id = (request.account_id or "").strip() or None
    if account_id:
        from app.services.content_opportunity import format_account_for_writing
        from app.services.intent_analyzer import load_account_profile

        account_profile = load_account_profile(account_id)
        account_block = format_account_for_writing(account_profile)

    # 内容机会：产品路径只注入「用户选中的一条」；跳过则不加机会块。
    # 优先：selected_opportunity_snapshot（handoff 确认快照，不依赖 preview TTL）
    # 其次：opportunity_preview_id + index（旧路径 / 仍有效的 preview）
    # 旧 A/B（enable_content_opportunities=True 且无 preview 选择）仍可现场分析全量。
    opportunity_pack = None
    opportunity_block = ""
    selected_meta: dict = {}
    preview_id = (request.opportunity_preview_id or "").strip() or None
    selected_idx = request.selected_opportunity_index

    snap = getattr(request, "selected_opportunity_snapshot", None)
    if snap is not None:
        from app.services.content_opportunity import format_selected_opportunity_block

        if hasattr(snap, "model_dump"):
            snap_data = snap.model_dump(mode="json")
        else:
            snap_data = dict(snap or {})
        title = str(snap_data.get("title") or "").strip()
        if not title:
            raise ValueError(
                "selected_opportunity_snapshot 缺少 title，无法注入内容机会；"
                "请返回选题研究重新确认方向，或显式跳过机会推荐。"
            )
        opportunity_block = format_selected_opportunity_block(snap_data)
        if not (opportunity_block or "").strip():
            raise ValueError(
                "selected_opportunity_snapshot 无法格式化为机会上下文；"
                "请返回选题研究重新确认，勿静默替换其他机会。"
            )
        selected_meta = {
            "selected_title": title,
            "opportunity_source": "handoff_snapshot",
        }
    elif preview_id is not None and selected_idx is not None:
        from app.services.content_opportunity import format_selected_opportunity_block
        from app.services.opportunity_preview_store import (
            get_selected_opportunity,
            load_opportunity_preview,
        )

        selected = get_selected_opportunity(preview_id, selected_idx)
        if selected is None:
            raise ValueError(
                "内容机会预览无效、已过期或下标越界；请重新预览后再生成，或跳过机会推荐。"
                "若来自选题研究交接，请使用含 snapshot 的 handoff 或重新确认方向。"
            )
        prev = load_opportunity_preview(preview_id) or {}
        # 预览时的账号优先补全（请求未带 account_id 时）
        if not account_id and (prev.get("account_id") or "").strip():
            account_id = str(prev["account_id"]).strip()
            from app.services.content_opportunity import format_account_for_writing
            from app.services.intent_analyzer import load_account_profile

            account_profile = load_account_profile(account_id)
            account_block = format_account_for_writing(account_profile)
        opportunity_block = format_selected_opportunity_block(selected)
        selected_meta = {
            "selected_title": selected.get("title"),
            "opportunity_source": "preview_store",
        }
    elif request.enable_content_opportunities:
        # 兼容旧脚本：无用户选择时注入全量机会块（产品 UI 不应走此分支）
        try:
            from app.services.content_opportunity import build_content_opportunities

            opportunity_pack = build_content_opportunities(
                notes,
                account_profile=account_profile,
                research_subject=subject,
                task_goal=task_goal,
                content_angle=angle,
            )
            opportunity_block = opportunity_pack.prompt_block or ""
        except Exception as e:
            from app.services.content_opportunity import OpportunityPack

            opportunity_pack = OpportunityPack(
                degraded=[f"opportunity_build_fail:{type(e).__name__}"]
            )

    # 历史人工反馈（按账号+主题保守匹配；失败则空，不影响主流程）
    history_block = ""
    try:
        from app.services.human_feedback_store import (
            format_history_feedback_block,
            load_relevant_feedbacks,
            save_human_feedback,
        )

        if account_id and (subject or angle or task_goal):
            hist_recs = load_relevant_feedbacks(
                account_id=account_id,
                research_subject=subject,
                content_angle=angle,
                task_goal=task_goal,
            )
            history_block = format_history_feedback_block(hist_recs)
        # 选中 / 显式跳过机会时落盘（需 account + research_subject；Direct 不写）
        note = (getattr(request, "human_feedback_note", None) or "").strip()
        skipped = bool(getattr(request, "skipped_opportunity", False))
        if account_id and subject:
            try:
                if selected_meta.get("selected_title") and (
                    (preview_id is not None and selected_idx is not None)
                    or selected_meta.get("opportunity_source") == "handoff_snapshot"
                ):
                    save_human_feedback(
                        {
                            "account_id": account_id,
                            "research_subject": subject,
                            "content_angle": angle,
                            "task_goal": task_goal,
                            "feedback_type": "select_opportunity",
                            "reason": note,
                            "preview_id": preview_id,
                            "selected_opportunity_index": selected_idx,
                            "opportunity_title": selected_meta.get("selected_title"),
                        }
                    )
                elif skipped:
                    save_human_feedback(
                        {
                            "account_id": account_id,
                            "research_subject": subject,
                            "content_angle": angle,
                            "task_goal": task_goal,
                            "feedback_type": "skip_opportunity",
                            "reason": note or "用户跳过机会推荐",
                        }
                    )
            except Exception:
                pass
    except Exception:
        history_block = ""

    # CreatorMemory 账号经验（Stage 4）：**用户主动开启才注入**。
    # 默认 use_creator_memory=False → 完全不读取、不注入。
    # 注入块与 history_block 分开，措辞不同（经验 ≠ 原始判断记录）。
    memory_block = ""
    try:
        from app.services.creator_memory_injection import build_memory_context

        memory_block = build_memory_context(
            account_id or "",
            use_creator_memory=bool(
                getattr(request, "use_creator_memory", False)
            ),
            selected_memory_ids=getattr(request, "selected_memory_ids", None),
            research_subject=subject,
            content_angle=angle,
            task_goal=task_goal,
            direction_ids=getattr(request, "current_direction_ids", None),
        )
    except Exception:
        memory_block = ""

    # CreatorReference 外部参考创作者的**创作指导**（用户明确选择时）。
    # 默认未指定 profile_id → 完全不读取、不注入。
    # ⚠️ 与 memory_block 语义不同：本块是**外部**创作者的方法论，不是本人账号经验；
    #    只影响写法与组织，不作为事实来源。
    reference_block = ""
    reference_info: Dict[str, Any] = {
        "profile_id": "",
        "version": None,
        "injected": False,
    }
    try:
        from app.services.creator_reference_injection import (
            build_reference_context,
            reference_trace,
        )

        ref_pid = getattr(request, "creator_reference_profile_id", None)
        ref_ver = getattr(request, "creator_reference_version", None)
        reference_block = build_reference_context(ref_pid, version=ref_ver)
        reference_info = reference_trace(ref_pid, version=ref_ver)
    except Exception:
        reference_block = ""
        reference_info = {"profile_id": "", "version": None, "injected": False}

    # S7：用户选定的**研究发现**上下文块。
    # ⚠️ 与机会块**并列、互不覆盖**：
    #   · opportunity_block = 用户确认的**创作方向**（写什么角度）
    #   · research_findings_block = 用户确认采用的**研究结论与证据依据**
    # ⚠️ 无 accepted 发现时为空串 ⇒ merge 自动跳过 ⇒ 行为与改动前完全一致。
    research_findings_block = ""
    research_snapshot_obj = getattr(request, "research_findings_snapshot", None)
    if research_snapshot_obj is not None:
        from app.services.content_opportunity import format_research_findings_block

        research_findings_block = format_research_findings_block(
            research_snapshot_obj
        )

    task_context = merge_writing_context_blocks(
        intent_block,
        account_block,
        opportunity_block,
        research_findings_block,
        history_block,
        memory_block,
        reference_block,
    )

    save_stage(
        "00_input_notes",
        {
            "audience": request.audience,
            "tone": request.tone,
            "research_subject": subject,
            "task_goal": task_goal,
            "content_angle": angle,
            "account_id": account_id,
            "enable_content_opportunities": request.enable_content_opportunities,
            "opportunity_preview_id": preview_id,
            "selected_opportunity_index": selected_idx,
            **selected_meta,
            "task_context": task_context,
            "creator_reference": reference_info,
            "ammo_goal": ammo_goal,
            "note_count": len(notes),
            "notes": [
                {
                    "title": n.title,
                    "content": (n.content or "")[:800],
                    "likes": n.likes,
                    "url": n.url,
                }
                for n in notes
            ],
        },
        run_id=run_id,
    )

    # Step 1: analyze（标题/互动规则分析，保留兼容）
    analysis_result = analyze_notes(notes)
    save_stage("01_analysis", analysis_result, run_id=run_id)

    # Step 1b: 写作素材包（正文语义分析 + 受众评论信号 + 外部事实核验；失败不阻断主流程）
    try:
        ammo_pack = build_writing_ammo(
            notes,
            audience=request.audience or "",
            goal=ammo_goal,
            topic=subject,
            angle=angle,
            # ⚠️ **2026-12-02**：把用户**已确认的方向**也接进外部源判定输入。
            # ⚠️ 此前判定只看 `angle`（泛的旧角度）⇒ 不知道用户实际要写哪个方向
            #    ⇒ 判出来的核验目标可能不准（与 B2 是同一个病根）。
            confirmed_direction=confirmed_direction_text(
                confirmed_title, confirmed_angle
            ),
            task_goal=task_goal,
            creation_goal=creation_goal,
            research_request=research_request,
            enable_external_research=True,
        )
    except Exception as e:
        from app.services.writing_ammo import WritingAmmoPack

        ammo_pack = WritingAmmoPack(degraded=[f"ammo_build_fail:{type(e).__name__}"])
    save_stage("01b_writing_ammo", ammo_pack.to_dict(), run_id=run_id)

    # Writer 的材料上下文：内容材料（第三方笔记正文）、受众洞察（评论区）、
    # 外部事实（公开来源核验结果）物理分区。
    # 旧的 prompt_block 仅保留在 01b 产物中供追溯，不再直接进 Writer。
    # 写法参考不进 Writer（防双头指挥）；仅进 Strategy。
    insights_text = merge_material_blocks(
        ammo_pack.content_material_block,
        ammo_pack.audience_insight_block,
        _as_block_text(getattr(ammo_pack, "external_reference_block", "")),
    )
    strategy_insights_text = merge_strategy_insight_blocks(
        ammo_pack.content_material_block,
        ammo_pack.audience_insight_block,
        _as_block_text(getattr(ammo_pack, "style_reference_block", "")),
        _as_block_text(getattr(ammo_pack, "external_reference_block", "")),
    )

    from app.services.creator_experience_utils import (
        coerce_allow_fictional_experience,
        is_provided_creator_experience,
    )
    from app.services.experience_confirmation import format_creator_experience_block

    creator_exp = str(getattr(request, "creator_experience", "") or "").strip()
    allow_fictional = coerce_allow_fictional_experience(
        getattr(request, "allow_fictional_experience", True), default=True
    )
    has_creator_exp = is_provided_creator_experience(creator_exp)
    exp_block = format_creator_experience_block(creator_exp) if has_creator_exp else ""
    if exp_block:
        task_context = merge_writing_context_blocks(task_context, exp_block)

    if opportunity_pack is not None:
        save_stage("01c_content_opportunities", opportunity_pack.to_dict(), run_id=run_id)

    # Step 2: generate topics（选题对齐标题路径遵守虚构授权）
    topic_result = generate_topics(TopicGenerateRequest(
        summary=analysis_result.summary,
        top_keywords=analysis_result.top_keywords,
        top_tags=analysis_result.top_tags,
        title_patterns=analysis_result.title_patterns,
        insight_points=analysis_result.insight_points,
        audience=request.audience,
        count=request.topic_count,
        audience_insights=insights_text,
        task_context=task_context,
        allow_fictional_experience=allow_fictional,
    ))
    save_stage("02_topics", topic_result, run_id=run_id)

    # ──────────────────────────────────────────────────────────────
    # 创作核心接线（项目二对齐）：策略 → Writer → Critic
    # API 缺省 False；正式路径（快照/已选机会/aligned_intent）服务端强制开启。
    # 启用时：策略块并入 task_context 供 Writer 使用；Critic 在 Writer 之后审稿。
    # 任一环节失败都不影响 Writer 结果，且必须留下执行状态。
    # ──────────────────────────────────────────────────────────────
    creation_core_status: Dict[str, str] = {}
    strategy_trace: Optional[Dict[str, Any]] = None
    critic_result: Optional[Dict[str, Any]] = None

    enable_core = resolve_enable_creation_core(request)
    writing_constraints = str(getattr(request, "writing_constraints", "") or "").strip()
    creation_core_status: Dict[str, str] = {"strategy": STRATEGY_SKIPPED}

    if enable_core:
        from app.services.shared_creation_core import (
            STRATEGY_GENERATED,
            run_shared_critic,
            run_shared_strategy,
            select_confirmed_topic,
        )

        # 选题优先级：用户已确认的选题 > IntentPack 标题 > 模型候选（仅回退）
        confirmed_title = ""
        confirmed_angle = ""
        opp_snapshot = getattr(request, "selected_opportunity_snapshot", None)
        if opp_snapshot is not None:
            data = (
                opp_snapshot.model_dump(mode="json")
                if hasattr(opp_snapshot, "model_dump")
                else dict(opp_snapshot or {})
            )
            confirmed_title = str(data.get("title") or "").strip()
            confirmed_angle = str(data.get("audience_need") or "").strip()
        fallback_topic = (
            topic_result.topics[0].title if topic_result.topics else ""
        ) or subject
        strategy_topic, strategy_reason = select_confirmed_topic(
            confirmed_title=confirmed_title,
            confirmed_angle=confirmed_angle,
            fallback_topic=fallback_topic,
        )

        opp_summary = opportunity_summary_text(request)
        # 证据范围：只描述覆盖面，不判定充分性；不可判定项显式标记为未知。
        from app.services.evidence_scope import (
            build_evidence_scope,
            format_evidence_scope,
        )

        opp_limits = ""
        opp_snapshot_obj = getattr(request, "selected_opportunity_snapshot", None)
        if opp_snapshot_obj is not None:
            opp_data = (
                opp_snapshot_obj.model_dump(mode="json")
                if hasattr(opp_snapshot_obj, "model_dump")
                else dict(opp_snapshot_obj or {})
            )
            opp_limits = str(opp_data.get("limitations") or "").strip()

        evidence_scope_text = format_evidence_scope(
            build_evidence_scope(
                ammo_pack,
                goal=ammo_goal,
                topic=subject,
                angle=angle,
                opportunity_limitations=opp_limits,
                external_fact_block=(
                    getattr(ammo_pack, "external_reference_block", "") or ""
                ),
            )
        )
        trace, strat_status, strategy_block = run_shared_strategy(
            topic=strategy_topic,
            reason=strategy_reason,
            task_goal=task_goal,
            content_angle=angle,
            tone=request.tone,
            audience=request.audience or "",
            research_subject=subject,
            audience_insights=strategy_insights_text,
            opportunity_summary=opp_summary,
            writing_constraints=writing_constraints,
            evidence_scope=evidence_scope_text,
            creator_experience=creator_exp,
            allow_fictional_experience=allow_fictional,
            creation_goal=creation_goal,
            inferred_execution_goal=inferred_execution_goal,
        )
        creation_core_status["strategy"] = strat_status
        strategy_trace = trace
        if strategy_block:
            task_context = merge_writing_context_blocks(task_context, strategy_block)
            if isinstance(strategy_trace, dict):
                strategy_trace["strategy_block_in_task_context"] = (
                    strategy_block in (task_context or "")
                )
        save_stage("02b_expression_strategy", strategy_trace or {}, run_id=run_id)

    # Step 3: generate contents per topic
    results = []
    for topic in topic_result.topics:
        content_result = generate_contents(ContentGenerateRequest(
            topic=topic.title,
            reason=topic.reason,
            audience=request.audience,
            tone=request.tone,
            count=request.content_count_per_topic,
            audience_insights=insights_text,
            task_context=task_context,
            prompt_template_path=(
                getattr(request, "prompt_template_path", None) or None
            ),
        ))
        results.append(AgentGeneratedTopicWithContents(
            topic=topic,
            contents=content_result.contents,
        ))

    # ──────────────────────────────────────────────────────────────
    # Critic（共享核）—— 在 Writer 之后运行；**不作为写稿阻断器**
    # ──────────────────────────────────────────────────────────────
    if enable_core:
        from app.services.shared_creation_core import (
            CRITIC_SKIPPED,
            run_shared_critic,
        )

        primary = None
        primary_topic = None
        for block in results:
            if block.contents:
                primary = block.contents[0]
                primary_topic = block.topic
                break

        if primary is None:
            creation_core_status["critic"] = CRITIC_SKIPPED
        else:
            strategy_reference = ""
            if isinstance(strategy_trace, dict):
                strategy_reference = str(
                    strategy_trace.get("constraint_block") or ""
                ).strip()
                if not strategy_reference and strategy_trace.get("strategy"):
                    try:
                        from app.services.direct_expression_strategy import (
                            format_strategy_constraint_block,
                        )
                        from app.models.expression_strategy import ExpressionStrategy

                        snap = strategy_trace.get("input_snapshot") or {}
                        strategy_reference = format_strategy_constraint_block(
                            ExpressionStrategy.model_validate(
                                strategy_trace["strategy"]
                            ),
                            has_creator_experience=bool(
                                snap.get("has_creator_experience", has_creator_exp)
                            ),
                            allow_fictional_experience=coerce_allow_fictional_experience(
                                snap.get(
                                    "allow_fictional_experience", allow_fictional
                                ),
                                default=True,
                            ),
                        )
                    except Exception:
                        strategy_reference = ""

            critic_result, critic_status = run_shared_critic(
                draft_title=primary.title,
                draft_body=primary.body,
                topic=(primary_topic.title if primary_topic else subject),
                reason=(primary_topic.reason if primary_topic else task_goal),
                audience=request.audience or "",
                tone=request.tone,
                task_context=task_context,
                audience_insights=insights_text,
                account_id=(account_id or None),
                research_subject=subject,
                task_goal=task_goal,
                content_angle=angle,
                writing_constraints=writing_constraints,
                aligned_intent_context=str(
                    getattr(request, "aligned_intent_context", "") or ""
                ),
                strategy_reference=strategy_reference,
                strategy_present=bool(strategy_reference),
            )
            creation_core_status["critic"] = critic_status
            save_stage(
                "04_critic",
                critic_result or {},
                run_id=run_id,
            )

    response = AgentRunResponse(
        analysis_summary=analysis_result.summary,
        top_keywords=analysis_result.top_keywords,
        top_tags=analysis_result.top_tags,
        title_patterns=analysis_result.title_patterns,
        insight_points=analysis_result.insight_points,
        results=results,
        audience_insights=insights_text or "",
        strategy_trace=strategy_trace,
        critic_result=critic_result,
        creation_core_status=creation_core_status or None,
    )
    save_stage("03_agent_generated", response, run_id=run_id)
    return response
