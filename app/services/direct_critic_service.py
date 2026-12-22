"""
Direct Critic 适配：复用 critic_and_revise；C1-B 支持审稿持久化与 A/B 采用。

材料仅来自当前 Task 的 run_id / angle_snapshot / writer_result。
"""

from __future__ import annotations

import copy
import hashlib
from typing import Any, Dict, List, Optional, Sequence

from app.services.critic_service import critic_and_revise, verify_protected_sentences
from app.services.direct_insights_service import (
    DirectTaskInsightsError,
    items_to_note_items,
    load_task_bound_items,
)
from app.services.direct_task_store import _utc_now, load_task, save_task
from app.services.direct_strategy_context import (
    derive_tone_from_strategy,
    format_strategy_reference,
    resolve_strategy_context,
)
from app.services.review_contract import STATUS_NEEDS_STRATEGY_REVIEW
from app.services.experience_confirmation import (
    _normalize,
    _split_sentences,
    build_experience_confirmation,
)
from app.services.writing_ammo import build_writing_ammo
from app.services.writing_intent import merge_writing_context_blocks
from app.services.material_blocks import (
    AUDIENCE_BLOCK_HEADER,
    CONTENT_BLOCK_HEADER,
)

# 单条受保护文本上限：防止整篇正文被当成一句锁定
_MAX_PROTECTED_CHARS = 160
# 与创作者经历素材对齐时要求的最短连续子串（避免 4 字滑窗误锁）
_MIN_CREATOR_OVERLAP_CHARS = 12

# ── 材料版本识别 ───────────────────────────────────────────────────────
# writer_result.audience_insights 保存的是 Writer 实际使用的材料。
# 但材料分区（内容材料 / 受众洞察）是后期才落地的，历史任务里保存的是
# 旧版「帖子/评论线索」合并块。二者语义不同：**不得只凭字段非空**就当新版用。
MATERIAL_SOURCE_WRITER_RESULT = "writer_result"
MATERIAL_SOURCE_REBUILT = "rebuilt_prompt_block"
MATERIAL_SOURCE_NONE = "none"

MATERIAL_VERSION_PARTITIONED = "partitioned"      # 新版：内容材料 + 受众洞察分区
MATERIAL_VERSION_LEGACY = "legacy"                # 旧版：帖子/评论线索合并块
MATERIAL_VERSION_UNKNOWN = "unknown"              # 无法确认

# 旧版合并块的块头。历史上出现过多种文案变体：
#   【写作素材包】测试…
#   【写作素材包】
#   【写作素材包——仅供选题与正文参考】
#   【你刚才翻过的帖/评论线索——用来想清楚读者卡点，不要汇报引用】
#   【你刚才翻过的帖/评论线索——写进自己的经历感里，不要汇报引用】
# 全部属于「合并块」形态：有块头，但没有独立的受众洞察区块。
# 这里只取**稳定前缀**，不枚举全部变体 —— 变体太多，枚举必然漏。
_LEGACY_BLOCK_MARKERS = ("【写作素材包", "【你刚才翻过的帖", "扫到的帖子")

# 内容材料区块的**全部历史块头**。
# 当前块头见 material_blocks.CONTENT_BLOCK_HEADER（已回退为含「第三方笔记」）；
# Step2 期间曾短暂改为不含该词的中间态，历史产物里两种文案都可能出现。
# 判定只依据「是否存在内容材料区块 + 受众洞察区块」这一**结构**，
# 不依赖单一文案 —— 否则块头一改，历史产物就会被误判为 unknown。
_CONTENT_BLOCK_HEADERS = (
    CONTENT_BLOCK_HEADER,
    "【内容材料（第三方笔记，未核实不得当作官方事实）】",
    "【内容材料（未核实，不得当作官方事实）】",  # Step2 中间态
)


def _sha256_text(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def classify_material_version(material: str) -> str:
    """判断给定材料文本属于哪一版结构。

    判定只看**实际材料文本的结构**，不看数据对象里是否有对应字段：

    - partitioned：同一份文本中**同时**存在内容材料区块与受众洞察区块
    - legacy     ：只有旧版合并材料结构（帖子/评论线索 / 写作素材包），没有独立受众洞察区块
    - unknown    ：材料为空、结构不完整，或无法可靠判断

    注意：仅凭「数据对象里分别存在 content_material_block 与
    audience_insight_block 两个字段」**不足以**判定 partitioned ——
    必须检查实际提供给 Writer / Critic 的那份材料文本。
    """
    text = (material or "").strip()
    if not text:
        return MATERIAL_VERSION_UNKNOWN
    has_content = any(h in text for h in _CONTENT_BLOCK_HEADERS)
    has_audience = AUDIENCE_BLOCK_HEADER in text
    if has_content and has_audience:
        return MATERIAL_VERSION_PARTITIONED
    if any(marker in text for marker in _LEGACY_BLOCK_MARKERS):
        return MATERIAL_VERSION_LEGACY
    return MATERIAL_VERSION_UNKNOWN


def resolve_critic_angle(rec: Dict[str, Any]) -> str:
    """取 Critic 应使用的切入角度，规则与 Writer 完全一致。

    Writer（direct_writer_service.py:443）：
        angle = confirmed_fields["angle"] or content_angle

    即：**确认快照的 angle 优先**，任务级 content_angle 仅作回退。
    content_angle 本身不被覆盖 —— 它代表用户额外提出的写作要求，
    由 build_direct_task_context 单独呈现。
    """
    snap = rec.get("angle_snapshot") if isinstance(rec.get("angle_snapshot"), dict) else {}
    opp = snap.get("opportunity") if isinstance(snap.get("opportunity"), dict) else {}
    confirmed = str(snap.get("angle") or "").strip() or str(opp.get("audience_need") or "").strip()
    if confirmed:
        return confirmed
    return str(rec.get("content_angle") or "").strip()


def resolve_critic_audience(rec: Dict[str, Any]) -> str:
    """取 Critic 应使用的目标受众，规则与 Writer 一致（不再硬编码）。

    Writer 用的是 agent_req.audience，其在 Task 里的落盘来源是
    `writer_input_trace.audience` —— Writer 运行时的实际入参，最权威。

    取不到时返回空串（**不伪造受众**），由调用方标记缺失。
    """
    trace = rec.get("writer_input_trace") if isinstance(rec.get("writer_input_trace"), dict) else {}
    aud = str(trace.get("audience") or "").strip()
    if aud:
        return aud
    return ""


def _strictly_covered_by_creator(sentence: str, creator_experience: str) -> bool:
    """
    保护用严格覆盖：仅当稿中单句被经历素材明确包含
    （整句互含，或 ≥12 字连续子串命中），不做 4 字模糊重叠。
    """
    exp = _normalize(creator_experience)
    sent = _normalize(sentence)
    if not exp or not sent:
        return False
    if sent in exp or exp in sent:
        return True
    if len(sent) < _MIN_CREATOR_OVERLAP_CHARS:
        return False
    # 滑动窗口取连续子串；任一命中经历素材即视为明确覆盖
    n = _MIN_CREATOR_OVERLAP_CHARS
    for i in range(0, len(sent) - n + 1):
        if sent[i : i + n] in exp:
            return True
    return False


class DirectCriticError(Exception):
    def __init__(self, code: str, message: str, *, task: Optional[Dict[str, Any]] = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.task = task


def extract_primary_draft(writer_result: Optional[Dict[str, Any]]) -> Dict[str, str]:
    """取第一条 content 的 title/body；无则空串。"""
    wr = writer_result if isinstance(writer_result, dict) else {}
    for block in wr.get("results") or []:
        if not isinstance(block, dict):
            continue
        topic = block.get("topic") if isinstance(block.get("topic"), dict) else {}
        for c in block.get("contents") or []:
            if not isinstance(c, dict):
                continue
            title = str(c.get("title") or topic.get("title") or "").strip()
            body = str(c.get("body") or c.get("content") or "").strip()
            if title or body:
                return {
                    "title": title,
                    "body": body,
                    "topic_title": str(topic.get("title") or "").strip(),
                    "topic_reason": str(topic.get("reason") or "").strip(),
                }
    return {"title": "", "body": "", "topic_title": "", "topic_reason": ""}


def collect_protected_sentences(
    *,
    experience_confirmation: Optional[Dict[str, Any]] = None,
    creator_experience: str = "",
    draft_title: str = "",
    draft_body: str = "",
    extra_protected: Optional[Sequence[str]] = None,
) -> List[str]:
    """
    受保护内容（C1-B 收紧）：
    1) B.1 accepted_sentences（确认真实）——须为具体短句
    2) resolution_log 中 edit 的 replacement（用户手改）
    3) 创作者经历素材**明确覆盖**的稿中单句（_covered_by_creator，禁止模糊整篇锁定）
    4) 显式 extra_protected（须同样满足长度上限）

    不把模型推测或 4 字滑窗重叠当成用户确认。
    """
    out: List[str] = []
    seen = set()

    def _add(s: str) -> None:
        t = (s or "").strip()
        if not t or t in seen:
            return
        if len(t) > _MAX_PROTECTED_CHARS:
            return
        if "\n\n" in t:
            return
        seen.add(t)
        out.append(t)

    conf = experience_confirmation if isinstance(experience_confirmation, dict) else {}
    for s in conf.get("accepted_sentences") or []:
        _add(str(s))
    for row in conf.get("resolution_log") or []:
        if not isinstance(row, dict):
            continue
        if (row.get("action") or "").strip() == "edit":
            _add(str(row.get("replacement") or ""))
    for s in extra_protected or []:
        _add(str(s))

    exp = (creator_experience or "").strip()
    if exp:
        candidates: List[str] = []
        for part in (draft_title or "", draft_body or ""):
            candidates.extend(_split_sentences(part))
            # 无句号的短标题可单独作为候选，但不接受整段正文
            p = (part or "").strip()
            if p and "\n" not in p and len(p) <= _MAX_PROTECTED_CHARS:
                candidates.append(p)
        for sent in candidates:
            if _strictly_covered_by_creator(sent, exp):
                _add(sent)
    return out


def _format_opportunity_block(angle_snapshot: Optional[Dict[str, Any]]) -> str:
    snap = angle_snapshot if isinstance(angle_snapshot, dict) else {}
    opp = snap.get("opportunity") if isinstance(snap.get("opportunity"), dict) else {}
    lines: List[str] = ["【已确认选题 / opportunity（仅本 Task）】"]
    title = str(opp.get("title") or snap.get("title") or "").strip()
    if title:
        lines.append(f"标题：{title}")
    angle = str(snap.get("angle") or opp.get("audience_need") or "").strip()
    if angle:
        lines.append(f"角度/受众需求：{angle}")
    why = str(snap.get("why") or opp.get("novelty") or "").strip()
    if why:
        lines.append(f"为何值得写：{why}")
    caution = str(snap.get("caution") or opp.get("limitations") or "").strip()
    if caution:
        lines.append(f"局限：{caution}")
    writer_block = str(snap.get("writer_opportunity_block") or "").strip()
    if writer_block:
        lines.append("存档块：")
        lines.append(writer_block[:1600])
    evs = opp.get("evidence") if isinstance(opp.get("evidence"), list) else snap.get("evidence")
    if isinstance(evs, list) and evs:
        lines.append("证据摘录：")
        for e in evs[:12]:
            if not isinstance(e, dict):
                continue
            text = str(e.get("text") or e.get("quote") or "").strip()
            if not text:
                continue
            kind = str(e.get("kind") or "")
            nid = str(e.get("note_id") or "")
            lines.append(f"- ({kind}) {nid}: {text[:200]}")
    if len(lines) <= 1:
        return ""
    return "\n".join(lines)


def _format_research_snapshot_block(research_snapshot: Optional[Dict[str, Any]]) -> str:
    rs = research_snapshot if isinstance(research_snapshot, dict) else {}
    if not rs:
        return ""
    lines = ["【研究发现摘要（本 Task research_snapshot）】"]
    narrative = str(rs.get("narrative") or "").strip()
    if narrative:
        lines.append(narrative[:1200])
    for key, label in (
        ("findings", "发现"),
        ("audience_signals", "受众信号"),
        ("gaps", "缺口"),
    ):
        rows = rs.get(key)
        if not isinstance(rows, list) or not rows:
            continue
        lines.append(f"{label}：")
        for row in rows[:8]:
            if isinstance(row, dict):
                text = str(row.get("content") or row.get("text") or "").strip()
            else:
                text = str(row).strip()
            if text:
                lines.append(f"- {text[:240]}")
    return "\n".join(lines) if len(lines) > 1 else ""


def build_direct_critic_materials(
    rec: Dict[str, Any],
    *,
    writer_result: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    组装 Critic 材料。

    主路径：**直接复用 Writer 实际使用的材料**（writer_result.audience_insights），
    不再为 Critic 重新调用 build_writing_ammo 做一次材料分析。

    - 新任务：writer_result.audience_insights 即 Writer 的
      merge_material_blocks(content_material_block, audience_insight_block)，
      与 Writer 逐字一致。
    - 历史任务：材料分区落地前保存的是旧版「帖子/评论线索」合并块。
      识别为 legacy 后走兜底重建路径，并显式标记版本，**不冒充新版材料**。
    - 版本无法确认：标记 unknown，不静默当作新版。

    机会块与 research_snapshot 仍来自当前 Task。
    """
    try:
        run_id, raw_items, _payload = load_task_bound_items(rec)
    except DirectTaskInsightsError as e:
        raise DirectCriticError(e.code, e.message) from e

    notes = items_to_note_items(raw_items)
    subject = str(rec.get("subject") or "").strip()
    goal = str(rec.get("user_goal") or "").strip()
    # 角度：与 Writer 一致（确认 angle 优先，content_angle 仅回退）
    angle = resolve_critic_angle(rec)
    ammo_goal = " ".join(p for p in (subject, goal, angle) if p)
    audience = resolve_critic_audience(rec)

    parts: List[str] = []
    missing: List[str] = []
    degraded: List[str] = []

    if not audience:
        # 明确标记受众缺失，不伪造（历史任务可能没有 writer_input_trace）。
        missing.append("audience_missing")

    wr = writer_result if isinstance(writer_result, dict) else rec.get("writer_result")
    # 保留**原始字节**：Writer 收到的就是这一份，落盘的也是这一份。
    # 不做 strip，保证 SHA256 可与 Writer 侧逐字比对。
    saved_insights = ""
    if isinstance(wr, dict):
        saved_insights = str(wr.get("audience_insights") or "")

    material_version = classify_material_version(saved_insights)
    material_source = MATERIAL_SOURCE_NONE
    writer_material_sha256 = ""

    if material_version == MATERIAL_VERSION_PARTITIONED:
        # ── 主路径：Writer 实际使用的材料，逐字复用 ──────────────────
        parts.append(saved_insights)
        material_source = MATERIAL_SOURCE_WRITER_RESULT
        writer_material_sha256 = _sha256_text(saved_insights)
    else:
        # ── 兜底：历史任务或版本不明，重建一次 ─────────────────────
        if saved_insights:
            missing.append(
                f"writer_material_version:{material_version}"
            )
        else:
            missing.append("writer_material_absent")
        pack = build_writing_ammo(
            notes,
            audience=audience,
            goal=ammo_goal,
            topic=subject,
            angle=angle,
            persist_snapshot=False,
            allow_on_demand_analyze=True,
            # 兜底重建**不重复做外部研究**：Writer 已做过一次，
            # 且此处材料可能与 Writer 实际使用的不一致（重建路径）。
            # 显式关闭，避免重复联网与费用。
            enable_external_research=False,
        )
        if pack.prompt_block:
            parts.append(pack.prompt_block)
            material_source = MATERIAL_SOURCE_REBUILT
        else:
            missing.append("writing_ammo_empty")
        degraded.extend(list(pack.degraded or []))

    opp_block = _format_opportunity_block(
        rec.get("angle_snapshot") if isinstance(rec.get("angle_snapshot"), dict) else None
    )
    if opp_block:
        parts.append(opp_block)
    else:
        missing.append("opportunity_block_empty")

    rs_block = _format_research_snapshot_block(
        rec.get("research_snapshot") if isinstance(rec.get("research_snapshot"), dict) else None
    )
    if rs_block:
        parts.append(rs_block)

    text = "\n\n".join(p for p in parts if p).strip()
    return {
        "run_id": run_id,
        "note_count": len(notes),
        "note_titles": [n.title for n in notes[:12]],
        "audience_insights": text,
        "ammo_chars": len(text),
        "missing": missing,
        "degraded": degraded,
        # ── 材料来源与版本（可追溯）────────────────────────────────
        "material_source": material_source,
        "material_version": material_version,
        "writer_material_sha256": writer_material_sha256,
        "angle": angle,
        "audience": audience,
    }


def build_direct_task_context(rec: Dict[str, Any]) -> str:
    creator = str(rec.get("creator_experience") or "").strip()
    blocks: List[str] = []
    lines = ["【Direct 本次创作任务】"]
    if rec.get("subject"):
        lines.append(f"研究主题：{rec.get('subject')}")
    if rec.get("user_goal"):
        lines.append(f"创作目标：{rec.get('user_goal')}")
    snap = rec.get("angle_snapshot") if isinstance(rec.get("angle_snapshot"), dict) else {}
    # 切入角度：与 Writer 一致 —— 确认快照的 angle 优先于任务创建时的 content_angle。
    # 统一走 resolve_critic_angle，避免本处与 Critic 调用点出现优先级不一致。
    #
    # 说明：任务级 content_angle 是**确认前**的角度草案。Writer 一旦有确认 angle，
    # 其 task_context 里就只有确认 angle（见 writing_intent.format_task_context），
    # 草案不再出现。这里保持同样口径 —— 把草案塞进 Critic 对照块会让 Critic
    # 按一个 Writer 从未遵循的角度去判「偏题」，产生误报。
    confirmed_angle = resolve_critic_angle(rec)
    if confirmed_angle:
        lines.append(f"内容角度：{confirmed_angle}")
    # 「已确认切入」只在**确实来自确认快照**时才成立。
    snap_confirmed_angle = str(snap.get("angle") or "").strip()
    if not snap_confirmed_angle:
        opp = snap.get("opportunity") if isinstance(snap.get("opportunity"), dict) else {}
        snap_confirmed_angle = str(opp.get("audience_need") or "").strip()
    if rec.get("writing_constraints"):
        lines.append(f"写稿要求：{rec.get('writing_constraints')}")
    if snap.get("title"):
        lines.append(f"已确认选题：{snap.get('title')}")
    if snap_confirmed_angle:
        lines.append(f"已确认切入：{snap_confirmed_angle}")
    lines.append(
        "约束：证据只能用来自本 Task 研究材料的线索；"
        "不得把模型常识当作本次采集证据；"
        "不要把他人经历改写成创作者亲历；"
        "保留合理第一人称与共情；"
        "标题已由用户确认，审稿不得改写标题。"
    )
    blocks.append("\n".join(lines))
    if creator:
        blocks.append("【创作者已提供的真实经历】\n" + creator[:1500])
    return merge_writing_context_blocks(*blocks)


def _public_task(rec: Dict[str, Any]) -> Dict[str, Any]:
    from app.services.direct_task_service import _public_task as _pub

    return _pub(rec)


def apply_draft_to_writer_result(
    writer_result: Dict[str, Any],
    *,
    title: str,
    body: str,
) -> Dict[str, Any]:
    """仅替换第一条 content 的 title/body，保留其它字段；不重跑 Writer。"""
    wr = copy.deepcopy(writer_result)
    results = wr.get("results")
    if not isinstance(results, list) or not results:
        wr["results"] = [
            {
                "topic": {"title": title, "reason": ""},
                "contents": [{"title": title, "body": body, "hashtags": [], "cta": ""}],
            }
        ]
        return wr
    block = results[0] if isinstance(results[0], dict) else {}
    topic = block.get("topic") if isinstance(block.get("topic"), dict) else {}
    topic = dict(topic)
    topic["title"] = title
    block["topic"] = topic
    contents = block.get("contents")
    if not isinstance(contents, list) or not contents:
        block["contents"] = [{"title": title, "body": body, "hashtags": [], "cta": ""}]
    else:
        c0 = contents[0] if isinstance(contents[0], dict) else {}
        c0 = dict(c0)
        c0["title"] = title
        c0["body"] = body
        contents[0] = c0
        block["contents"] = contents
    results[0] = block
    wr["results"] = results
    return wr


def remap_accepted_after_adopt(
    *,
    previous_confirmation: Optional[Dict[str, Any]],
    new_title: str,
    new_body: str,
    creator_experience: str = "",
    new_writer_result: Dict[str, Any],
) -> Dict[str, Any]:
    """
    采用 B 后重建 experience_confirmation：
    - 仅当已确认句仍原样出现在新稿中时保留 accepted；
    - 手改 replacement 仍在新稿中则保留进 accepted；
    - 否则不继承，交由检测器重新提示。
    """
    prev = previous_confirmation if isinstance(previous_confirmation, dict) else {}
    blob = f"{new_title or ''}\n{new_body or ''}"
    kept_accepted: List[str] = []
    for s in prev.get("accepted_sentences") or []:
        t = str(s or "").strip()
        if t and t in blob:
            kept_accepted.append(t)
    kept_log: List[Dict[str, Any]] = []
    for row in prev.get("resolution_log") or []:
        if not isinstance(row, dict):
            continue
        action = (row.get("action") or "").strip()
        if action == "confirm":
            sent = str(row.get("sentence") or "").strip()
            if sent and sent in blob:
                kept_log.append(dict(row))
                if sent not in kept_accepted:
                    kept_accepted.append(sent)
        elif action == "edit":
            repl = str(row.get("replacement") or "").strip()
            if repl and repl in blob:
                kept_log.append(dict(row))
                if repl not in kept_accepted:
                    kept_accepted.append(repl)
        # delete 不继承
    kept_log.append(
        {
            "action": "critic_adopt_remap",
            "sentence": None,
            "replacement": None,
            "at": _utc_now(),
            "kept_accepted_count": len(kept_accepted),
        }
    )
    return build_experience_confirmation(
        new_writer_result,
        creator_experience=creator_experience or "",
        accepted_sentences=kept_accepted,
        resolution_log=kept_log,
    )


def run_direct_critic_on_task(
    task_id: str,
    *,
    writer_result_override: Optional[Dict[str, Any]] = None,
    experience_confirmation_override: Optional[Dict[str, Any]] = None,
    extra_protected: Optional[Sequence[str]] = None,
    audience: str = "",
    tone: str = "真实分享",
    persist: bool = False,
    strategy_override: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    对指定 Direct Task 跑现有 Critic。
    persist=True 时写入 critic_result，不改 writer_result。

    阶段 B：
    - strategy_override：显式评审参照（完整 strategy dict），优先级高于 Task 内的
      writer_run 策略快照；用于「用新策略复审旧稿」与验证样本。
    - 有有效策略时 tone 由 genre+stance 派生；无策略 → 保留原兼容值。
    - audience：缺省空串 —— 实际受众从 Writer 运行时的入参
      （writer_input_trace.audience）取得；取不到时标记缺失，不伪造受众。
    """
    tid = (task_id or "").strip()
    if not tid:
        raise DirectCriticError("task_not_found", "task_id 为空")
    rec = load_task(tid)
    if not rec:
        raise DirectCriticError("task_not_found", f"Direct 任务不存在：{tid}")

    wr = (
        writer_result_override
        if isinstance(writer_result_override, dict)
        else rec.get("writer_result")
    )
    if not isinstance(wr, dict) or rec.get("writer_status") != "succeeded":
        # override 场景（C1-A 脚本）可无 succeeded；正式 persist 路径要求成功稿
        if persist and (not isinstance(wr, dict) or rec.get("writer_status") != "succeeded"):
            raise DirectCriticError(
                "no_writer_result",
                "当前任务没有可审稿的成功稿件。",
                task=_public_task(rec),
            )
        if not isinstance(wr, dict):
            raise DirectCriticError("no_writer_result", "缺少 writer_result，无法审稿")

    draft = extract_primary_draft(wr)
    if not draft["title"] and not draft["body"]:
        raise DirectCriticError("empty_draft", "稿件标题与正文皆空", task=_public_task(rec))

    conf = (
        experience_confirmation_override
        if isinstance(experience_confirmation_override, dict)
        else rec.get("experience_confirmation")
    )
    protected = collect_protected_sentences(
        experience_confirmation=conf if isinstance(conf, dict) else {},
        creator_experience=str(rec.get("creator_experience") or ""),
        draft_title=draft["title"],
        draft_body=draft["body"],
        extra_protected=extra_protected,
    )

    materials = build_direct_critic_materials(rec, writer_result=wr)
    task_context = build_direct_task_context(rec)
    snap = rec.get("angle_snapshot") if isinstance(rec.get("angle_snapshot"), dict) else {}
    topic = draft["topic_title"] or str(snap.get("title") or draft["title"])
    reason = draft["topic_reason"] or str(snap.get("why") or snap.get("angle") or "")

    # 切入角度：与 Writer 一致 —— 确认快照的 angle 优先，content_angle 仅作回退。
    # content_angle 本身不被覆盖（它代表用户额外提出的写作要求），
    # 已由 build_direct_task_context 单独呈现。
    effective_angle = resolve_critic_angle(rec)
    # 目标受众：取 Writer 实际使用的入参；取不到时回退到调用方入参，
    # 不伪造受众。
    effective_audience = materials.get("audience") or audience

    # 阶段 B：策略参照（override 优先于 Task 内 writer_run 快照）
    strategy_ctx = resolve_strategy_context(rec, strategy_override)
    strategy_reference = format_strategy_reference(strategy_ctx)
    strategy_present = bool(strategy_reference)
    # 有策略 → tone 由 genre+stance 派生；无策略 → 保留原兼容值
    effective_tone = derive_tone_from_strategy(strategy_ctx) or (tone or "真实分享")

    raw = critic_and_revise(
        draft_title=draft["title"],
        draft_body=draft["body"],
        topic=topic,
        reason=reason,
        audience=effective_audience,
        tone=effective_tone,
        task_context=task_context,
        audience_insights=materials["audience_insights"],
        account_id=(rec.get("account_id") or None),
        research_subject=str(rec.get("subject") or ""),
        task_goal=str(rec.get("user_goal") or ""),
        content_angle=effective_angle,
        writing_constraints=str(rec.get("writing_constraints") or ""),
        aligned_intent_context=str(snap.get("writer_opportunity_block") or "")[:2000],
        protected_sentences=protected,
        strategy_reference=strategy_reference,
        strategy_present=strategy_present,
    )

    b = raw.get("draft_b") or {}
    protection = verify_protected_sentences(
        str(b.get("title") or ""),
        str(b.get("body") or ""),
        protected,
    )
    if protected and not protection.get("ok"):
        raw["adopted_ready"] = False
        raw["protection_violated"] = True
        raw["protection_check"] = protection

    # 无实质修改时不制造「假替代稿」语义：B 与 A 相同即可
    out = {
        "task_id": tid,
        "run_id": materials["run_id"],
        "expected_run_id": str(rec.get("run_id") or ""),
        "run_id_match": materials["run_id"] == str(rec.get("run_id") or ""),
        "draft_source": "override" if writer_result_override is not None else "task_store",
        "materials": {
            "note_count": materials["note_count"],
            "note_titles": materials["note_titles"],
            "ammo_chars": materials["ammo_chars"],
            "insights_chars": len(materials["audience_insights"] or ""),
            "missing": materials["missing"],
            "degraded": materials["degraded"],
            # ── 材料来源与版本（可追溯）──────────────────────────────
            "material_source": materials["material_source"],
            "material_version": materials["material_version"],
            "writer_material_sha256": materials["writer_material_sha256"],
            "angle": materials["angle"],
            "audience": materials["audience"],
        },
        "protected_sentences": protected,
        "input_draft": {"title": draft["title"], "body": draft["body"]},
        "critic_result": raw,
        "mark": "LIVE_LLM_ON_CRITIC",
    }

    if persist:
        rec = load_task(tid) or rec
        if not rec.get("writer_result") or rec.get("writer_status") != "succeeded":
            raise DirectCriticError(
                "no_writer_result",
                "保存审稿前稿件状态已变化，已中止。",
                task=_public_task(rec),
            )
        # 首次审稿时备份当前原稿；重复审稿不丢已有备份
        if not isinstance(rec.get("writer_result_pre_critic"), dict):
            rec["writer_result_pre_critic"] = copy.deepcopy(rec.get("writer_result"))
        snapshot = {
            "draft_a": raw.get("draft_a"),
            "draft_b": raw.get("draft_b"),
            "critic": raw.get("critic"),
            "revise": raw.get("revise"),
            "revised": raw.get("revised"),
            "changed": raw.get("changed"),
            "adopted_ready": raw.get("adopted_ready"),
            "review_status": raw.get("review_status"),
            "protection_check": raw.get("protection_check"),
            "protection_violated": raw.get("protection_violated"),
            "protected_sentences": protected,
            "run_id": materials["run_id"],
            "materials_meta": out["materials"],
            # 阶段 B：本次审稿使用的策略参照（便于事后核对 Critic 对照的是哪份策略）
            "strategy_present": strategy_present,
            "strategy_reference": strategy_reference,
            "strategy_source": strategy_ctx.get("source") or "",
            "strategy_writer_run_id": strategy_ctx.get("writer_run_id") or "",
            "effective_tone": effective_tone,
            "created_at": _utc_now(),
        }
        rec["critic_result"] = snapshot
        # 阶段 B：策略层问题独立成状态，不被误标为 ready / blocked
        if str(raw.get("review_status") or "") == STATUS_NEEDS_STRATEGY_REVIEW:
            rec["critic_status"] = "strategy_review"
        elif raw.get("protection_violated") or str(
            raw.get("review_status") or ""
        ) == "BLOCKED_NEEDS_EVIDENCE":
            rec["critic_status"] = "blocked"
        else:
            rec["critic_status"] = "ready"
        rec["critic_decision"] = None
        rec["critic_updated_at"] = _utc_now()
        try:
            save_task(rec)
        except Exception as e:
            raise DirectCriticError(
                "save_failed",
                f"保存审稿结果失败：{e}",
                task=_public_task(rec),
            ) from e
        out["task"] = _public_task(rec)
        out["critic_status"] = rec["critic_status"]
        out["persisted"] = True
    else:
        out["persisted"] = False

    return out


def get_direct_critic_result(task_id: str) -> Dict[str, Any]:
    rec = load_task(task_id)
    if not rec:
        raise DirectCriticError("task_not_found", "Direct 任务不存在或 id 无效")
    return {
        "task": _public_task(rec),
        "critic_status": rec.get("critic_status") or "none",
        "critic_decision": rec.get("critic_decision"),
        "critic_result": rec.get("critic_result"),
        "critic_updated_at": rec.get("critic_updated_at"),
        "writer_result": rec.get("writer_result"),
        "writer_result_pre_critic": rec.get("writer_result_pre_critic"),
        "experience_confirmation": rec.get("experience_confirmation"),
    }


def keep_direct_critic_draft(task_id: str) -> Dict[str, Any]:
    """保留原稿 A：不改 writer_result，仅记录决策。"""
    rec = load_task(task_id)
    if not rec:
        raise DirectCriticError("task_not_found", "Direct 任务不存在或 id 无效")
    snap = rec.get("critic_result")
    if not isinstance(snap, dict):
        raise DirectCriticError(
            "no_critic_result",
            "尚无审稿结果，无法保留/采用。",
            task=_public_task(rec),
        )
    rec["critic_decision"] = "keep_a"
    rec["critic_status"] = "kept"
    rec["critic_updated_at"] = _utc_now()
    try:
        save_task(rec)
    except Exception as e:
        raise DirectCriticError(
            "save_failed",
            f"保存失败：{e}",
            task=_public_task(rec),
        ) from e
    return {
        "task": _public_task(rec),
        "writer_result": rec.get("writer_result"),
        "experience_confirmation": rec.get("experience_confirmation"),
        "critic_status": rec.get("critic_status"),
        "critic_decision": rec.get("critic_decision"),
        "critic_result": rec.get("critic_result"),
        "writer_result_pre_critic": rec.get("writer_result_pre_critic"),
    }


def adopt_direct_critic_draft(task_id: str) -> Dict[str, Any]:
    """采用修订稿 B：写回 writer_result，重跑 B.1，保留 pre_critic 原稿。"""
    rec = load_task(task_id)
    if not rec:
        raise DirectCriticError("task_not_found", "Direct 任务不存在或 id 无效")
    if not rec.get("writer_result") or rec.get("writer_status") != "succeeded":
        raise DirectCriticError(
            "no_writer_result",
            "当前没有可替换的成功稿件。",
            task=_public_task(rec),
        )
    snap = rec.get("critic_result")
    if not isinstance(snap, dict):
        raise DirectCriticError(
            "no_critic_result",
            "尚无审稿结果，无法采用。",
            task=_public_task(rec),
        )
    if snap.get("protection_violated") or not snap.get("adopted_ready"):
        raise DirectCriticError(
            "not_adoptable",
            "当前修订稿不可采用（未就绪或破坏了受保护内容）。",
            task=_public_task(rec),
        )
    if not snap.get("changed"):
        raise DirectCriticError(
            "no_change",
            "修订稿与原稿无实质差异，无需采用。",
            task=_public_task(rec),
        )
    draft_b = snap.get("draft_b") if isinstance(snap.get("draft_b"), dict) else {}
    title_b = str(draft_b.get("title") or "").strip()
    body_b = str(draft_b.get("body") or "").strip()
    if not title_b and not body_b:
        raise DirectCriticError(
            "empty_draft_b",
            "修订稿为空，无法采用。",
            task=_public_task(rec),
        )

    protected = list(snap.get("protected_sentences") or [])
    prot = verify_protected_sentences(title_b, body_b, protected)
    if protected and not prot.get("ok"):
        raise DirectCriticError(
            "protection_failed",
            "受保护内容校验失败，拒绝采用。缺失："
            + "；".join(prot.get("missing") or []),
            task=_public_task(rec),
        )

    # 标题不可改写：确认选题的标题必须原样保留（Direct 专属约束）。
    # 修订只允许改正文；标题若被改写则回退为已确认的标题。
    confirmed_title = ""
    asnap = rec.get("angle_snapshot") if isinstance(rec.get("angle_snapshot"), dict) else {}
    confirmed_title = str(asnap.get("title") or "").strip()
    if confirmed_title and title_b != confirmed_title:
        title_b = confirmed_title

    current_wr = rec.get("writer_result")
    if not isinstance(current_wr, dict):
        raise DirectCriticError("invalid_writer_result", "稿件结构损坏。", task=_public_task(rec))

    # 备份：优先已有 pre_critic；否则采用前再存一份当前 A
    if not isinstance(rec.get("writer_result_pre_critic"), dict):
        rec["writer_result_pre_critic"] = copy.deepcopy(current_wr)

    new_wr = apply_draft_to_writer_result(current_wr, title=title_b, body=body_b)
    creator_exp = str(rec.get("creator_experience") or "")
    new_conf = remap_accepted_after_adopt(
        previous_confirmation=rec.get("experience_confirmation")
        if isinstance(rec.get("experience_confirmation"), dict)
        else {},
        new_title=title_b,
        new_body=body_b,
        creator_experience=creator_exp,
        new_writer_result=new_wr,
    )

    rec["writer_result"] = new_wr
    rec["experience_confirmation"] = new_conf
    rec["critic_decision"] = "adopt_b"
    rec["critic_status"] = "adopted"
    rec["critic_updated_at"] = _utc_now()
    # 同步 snapshot 内决策痕迹，不丢 A/B
    snap = dict(snap)
    snap["decision"] = "adopt_b"
    snap["decided_at"] = rec["critic_updated_at"]
    rec["critic_result"] = snap

    try:
        save_task(rec)
    except Exception as e:
        raise DirectCriticError(
            "save_failed",
            f"保存失败：{e}",
            task=_public_task(rec),
        ) from e

    return {
        "task": _public_task(rec),
        "writer_result": new_wr,
        "experience_confirmation": new_conf,
        "critic_status": rec.get("critic_status"),
        "critic_decision": rec.get("critic_decision"),
        "critic_result": rec.get("critic_result"),
        "writer_result_pre_critic": rec.get("writer_result_pre_critic"),
    }
