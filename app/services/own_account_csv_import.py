"""后台表现指标 CSV → 汇合进已有 own Dataset（不新建平行语料体系）。

主流程：选 own Dataset → 预览映射校验 → 确认 → 按匹配追加 metrics 历史。
不修改 join_public_and_creator；标题+日期仅产生 AMBIGUOUS 候选。
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import re
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from pydantic import BaseModel, Field

from app.models.own_account import (
    AccountPerformanceDataset,
    DatasetImportMeta,
    MetricImportOrphan,
    OwnWorkRecord,
    SourceRunResult,
    SourcedMetric,
)
from app.services.own_account_csv_mapping import (
    IDENTITY_ANY_OF,
    IGNORED_WRITE_FIELDS,
    MAPPING_PROFILE,
    METRIC_FIELDS,
    apply_user_mapping,
    mapping_coverage,
    suggest_mapping,
)
from app.services.own_account_opencli import utc_now_iso
from app.services.own_account_store import load_dataset, new_id, save_dataset
from app.services.own_account_urls import extract_note_id, normalize_url_key
from app.services.own_account_xlsx_units import (
    normalize_published_for_match,
    parse_ratio_like,
    parse_seconds,
)
from app.services.research.run_store import atomic_write_json

PREVIEW_DIR = Path("data/raw/own_account/import_previews")
FIXTURE_SYNTHETIC_CSV = Path(
    "data/fixtures/module_b/synthetic_creator_metrics_v1.csv"
)

_DURATION_RE = re.compile(
    r"^\s*(\d+(?:\.\d+)?)\s*(s|秒|m|分|min|ms)?\s*$", re.IGNORECASE
)


class ImportIssue(BaseModel):
    level: str  # error | warning
    row_index: Optional[int] = None
    code: str
    message: str


class RowMatchPreview(BaseModel):
    row_index: int
    match_status: str
    match_method: Optional[str] = None
    target_note_id: Optional[str] = None
    candidate_note_ids: List[str] = Field(default_factory=list)
    reason: str = ""
    note_id_hint: Optional[str] = None
    title: Optional[str] = None


class ImportPreviewResult(BaseModel):
    preview_id: str
    dataset_id: str
    file_name: str
    mapping_profile: str = MAPPING_PROFILE
    headers: List[str] = Field(default_factory=list)
    suggested_mapping: Dict[str, Optional[str]] = Field(default_factory=dict)
    mapping: Dict[str, Optional[str]] = Field(default_factory=dict)
    mapped_fields: List[str] = Field(default_factory=list)
    missing_required: List[str] = Field(default_factory=list)
    unmapped_metrics: List[str] = Field(default_factory=list)
    sample_rows: List[Dict[str, str]] = Field(default_factory=list)
    row_count: int = 0
    issues: List[ImportIssue] = Field(default_factory=list)
    match_preview: List[RowMatchPreview] = Field(default_factory=list)
    match_summary: Dict[str, int] = Field(default_factory=dict)
    declared_origin: str = "synthetic"
    metrics_are_synthetic: bool = True
    can_confirm: bool = False
    import_batch_id: str = ""
    analysis_capability_notes: List[str] = Field(default_factory=list)
    corpus_gate_hint: Dict[str, Any] = Field(default_factory=dict)
    """跨作品综合的**导入期**门槛提示（复算 `module_b_corpus_gate.evaluate_corpus_gate`）。

    ⚠️ 目的：让用户在**导入那一刻**就知道"作品数够不够跨作品分析"，
    而不是导入完跑分析后才在门禁框里看到。
    ⚠️ 复用既有门禁实现，不新建第二套判定。
    """


class ImportConfirmResult(BaseModel):
    dataset_id: str
    import_batch_id: str
    matched_count: int = 0
    ambiguous_count: int = 0
    unmatched_count: int = 0
    appended_metric_count: int = 0
    skipped_duplicate_batch: bool = False
    performance_comparison_available: bool = False
    analysis_capability_notes: List[str] = Field(default_factory=list)
    body_comments_preserved: bool = True
    orphan_count: int = 0


def _preview_path(preview_id: str) -> Path:
    safe = re.sub(r"[^\w\-]", "_", preview_id)[:120]
    return PREVIEW_DIR / f"{safe}.json"


def compute_performance_comparison_available(
    ds: AccountPerformanceDataset,
) -> Tuple[bool, List[str]]:
    """后端判定：仅 creator_backend + present 可开启表现对照。"""
    notes: List[str] = []
    has_backend = False
    has_synthetic_present = False
    for w in ds.works or []:
        for m in w.metrics or []:
            if m.presence == "present" and m.value is not None:
                if m.metric_class == "creator_backend":
                    has_backend = True
                elif m.metric_class == "synthetic":
                    has_synthetic_present = True
    notes: List[str] = []
    for o in ds.metric_import_orphans or []:
        backend_present = any(
            m.presence == "present"
            and m.value is not None
            and m.metric_class == "creator_backend"
            for m in (o.metrics or [])
        )
        if backend_present:
            # 每个 orphan 只提示一次
            notes.append(
                f"存在未匹配的 creator_backend 指标行（row={o.row_index}），"
                "未计入表现对照。"
            )
    for w in ds.works or []:
        for m in w.metrics or []:
            if m.presence == "present" and m.value is not None:
                if m.metric_class == "creator_backend":
                    has_backend = True
                elif m.metric_class == "synthetic":
                    has_synthetic_present = True

    if has_backend:
        notes.append("存在已匹配作品上的 creator_backend 有效指标；表现对照可用。")
        return True, notes
    if has_synthetic_present:
        notes.append(
            "仅有 synthetic 指标：可做正文/评论/跨作品分析，表现对照不可用；"
            "不得当作真实经营证据。"
        )
    else:
        notes.append("无可用后台指标：表现对照不可用；正文/评论分析仍可按证据约束运行。")
    # 正文评论能力提示
    body_ok = sum(1 for w in ds.works if w.body_status == "success" and w.content)
    cmt_ok = sum(
        1
        for w in ds.works
        if w.comments_status == "success"
        and any(c.attribution_ok and c.text for c in (w.comments or []))
    )
    notes.append(f"可分析正文作品≈{body_ok}，可分析评论作品≈{cmt_ok}。")
    return False, notes


def refresh_dataset_capability(ds: AccountPerformanceDataset) -> AccountPerformanceDataset:
    ok, notes = compute_performance_comparison_available(ds)
    ds.performance_comparison_available = ok
    ds.analysis_capability_notes = notes
    # 阶段 2 底座：附上具体的表现对照资格判定（不再单靠布尔值驱动报告决策）
    try:
        from app.services.module_b_metric_comparability import attach_comparability

        attach_comparability(ds)
    except Exception:  # 判定失败不得阻断数据流程
        pass
    return ds


def _decode_csv_bytes(raw: bytes) -> str:
    for enc in ("utf-8-sig", "utf-8", "gbk", "gb18030"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _parse_csv_text(text: str) -> Tuple[List[str], List[Dict[str, str]]]:
    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames:
        raise ValueError("CSV 无表头")
    headers = [str(h) for h in reader.fieldnames if h is not None]
    rows: List[Dict[str, str]] = []
    for row in reader:
        if not isinstance(row, dict):
            continue
        # 跳过全空行
        if not any(str(v or "").strip() for v in row.values()):
            continue
        rows.append({str(k): ("" if v is None else str(v)) for k, v in row.items() if k})
    return headers, rows


def _cell(row: Dict[str, str], mapping: Dict[str, Optional[str]], logical: str) -> str:
    col = mapping.get(logical)
    if not col:
        return ""
    return str(row.get(col, "") or "").strip()


def _parse_metric_value(
    raw: str, *, field: str
) -> Tuple[Optional[float], str, Optional[str], str]:
    """返回 (value, presence, error_code, unit)。

    空→missing；0→present(0)；非法→error。
    单位归一：封面点击率→ratio(0-1)；人均观看时长→seconds；其余 count。
    """
    text = (raw or "").strip()
    if text == "":
        return None, "missing", None, "count"
    if text in ("-", "—", "暂无", "暂不可用", "null", "None", "N/A", "n/a"):
        return None, "unavailable", None, "count"

    if field == "cover_ctr":
        val, unit = parse_ratio_like(text)
        if val is None:
            return None, "unavailable", "invalid_number", "ratio"
        return val, "present", None, unit

    if field == "avg_watch_duration":
        val, unit = parse_seconds(text)
        if val is None:
            return None, "unavailable", "invalid_number", "seconds"
        if val < 0:
            return None, "unavailable", "negative_number", "seconds"
        return val, "present", None, unit

    cleaned = text.replace(",", "").replace("%", "").strip()
    try:
        num = float(cleaned)
    except ValueError:
        return None, "unavailable", "invalid_number", "count"
    if num < 0:
        return None, "unavailable", "negative_number", "count"
    return num, "present", None, "count"


def _normalize_title(t: str) -> str:
    return re.sub(r"\s+", "", (t or "").strip().lower())


def _normalize_pub(p: str) -> str:
    """发布时间归一为日期级数字键（忽略时分秒）。

    真实导出用 '2026年10月13日18时10分36秒'，爬虫侧可能是 '2026年10月13日'；
    匹配必须只比日期，否则永远对不上。
    """
    s = (p or "").strip()
    if not s:
        return ""
    return normalize_published_for_match(s)


def _build_work_indexes(ds: AccountPerformanceDataset) -> Dict[str, Any]:
    by_id: Dict[str, OwnWorkRecord] = {}
    by_url: Dict[str, str] = {}
    by_title_pub: Dict[Tuple[str, str], List[str]] = {}
    by_title: Dict[str, List[str]] = {}
    by_pub: Dict[str, List[str]] = {}
    for w in ds.works or []:
        by_id[w.note_id] = w
        if w.public_url:
            key = normalize_url_key(w.public_url)
            if key:
                by_url[key] = w.note_id
            nid = extract_note_id(w.public_url)
            if nid and nid not in by_id:
                by_id[nid] = w
        nt = _normalize_title(w.title or "")
        np = _normalize_pub(w.published_at or "")
        if nt:
            by_title.setdefault(nt, []).append(w.note_id)
            if np:
                by_title_pub.setdefault((nt, np), []).append(w.note_id)
        if np:
            by_pub.setdefault(np, []).append(w.note_id)
    return {
        "by_id": by_id,
        "by_url": by_url,
        "by_title_pub": by_title_pub,
        "by_title": by_title,
        "by_pub": by_pub,
    }


def match_csv_row_to_dataset(
    *,
    note_id: str,
    public_url: str,
    title: str,
    published_at: str,
    indexes: Dict[str, Any],
) -> RowMatchPreview:
    """导入适配层匹配：不调用 join_public_and_creator；不按标题静默 MATCHED。"""
    by_id: Dict[str, OwnWorkRecord] = indexes["by_id"]
    by_url: Dict[str, str] = indexes["by_url"]
    by_title_pub = indexes["by_title_pub"]
    by_title = indexes["by_title"]
    by_pub = indexes.get("by_pub") or {}

    nid = (note_id or "").strip()
    if nid and nid in by_id:
        return RowMatchPreview(
            row_index=0,
            match_status="MATCHED",
            match_method="note_id",
            target_note_id=nid,
            note_id_hint=nid,
            title=title or None,
            reason="note_id 精确匹配",
        )

    if public_url.strip():
        # URL 抽出 noteId
        from_url = extract_note_id(public_url)
        if from_url and from_url in by_id:
            return RowMatchPreview(
                row_index=0,
                match_status="MATCHED",
                match_method="public_url",
                target_note_id=from_url,
                note_id_hint=nid or from_url,
                title=title or None,
                reason="URL 中 noteId 匹配",
            )
        key = normalize_url_key(public_url)
        if key and key in by_url:
            tid = by_url[key]
            return RowMatchPreview(
                row_index=0,
                match_status="MATCHED",
                match_method="public_url",
                target_note_id=tid,
                note_id_hint=nid or tid,
                title=title or None,
                reason="规范化 URL 匹配",
            )

    nt = _normalize_title(title)
    np = _normalize_pub(published_at)
    if nt and np:
        cands = list(dict.fromkeys(by_title_pub.get((nt, np), [])))
        if len(cands) == 1:
            return RowMatchPreview(
                row_index=0,
                match_status="AMBIGUOUS",
                match_method="title_published_at",
                candidate_note_ids=cands,
                note_id_hint=nid or None,
                title=title or None,
                reason="标题+发布时间唯一候选，须人工确认，不得自动 MATCHED",
            )
        if len(cands) > 1:
            return RowMatchPreview(
                row_index=0,
                match_status="AMBIGUOUS",
                match_method="title_published_at",
                candidate_note_ids=cands,
                note_id_hint=nid or None,
                title=title or None,
                reason=f"标题+发布时间命中 {len(cands)} 个候选，存在歧义",
            )
    if nt:
        cands = list(dict.fromkeys(by_title.get(nt, [])))
        if cands:
            return RowMatchPreview(
                row_index=0,
                match_status="AMBIGUOUS",
                match_method="title_only",
                candidate_note_ids=cands,
                note_id_hint=nid or None,
                title=title or None,
                reason="仅标题候选，不得自动 MATCHED",
            )

    # 无标题但有发布时间（真实导出常见：标题列为空）→ 仅发布时间候选
    if np and not nt:
        cands = list(dict.fromkeys(by_pub.get(np, [])))
        if cands:
            return RowMatchPreview(
                row_index=0,
                match_status="AMBIGUOUS",
                match_method="published_at_only",
                candidate_note_ids=cands,
                note_id_hint=nid or None,
                title=title or None,
                reason=(
                    "CSV 标题为空，仅发布时间唯一候选（导出表无 ID/链接）；"
                    "须人工确认，不得自动 MATCHED"
                ),
            )

    if nid:
        return RowMatchPreview(
            row_index=0,
            match_status="CREATOR_ONLY",
            match_method=None,
            note_id_hint=nid,
            title=title or None,
            reason="CSV 有 note_id 但 Dataset 中无对应作品；保留为未汇合指标",
        )

    return RowMatchPreview(
        row_index=0,
        match_status="UNMATCHED",
        match_method=None,
        note_id_hint=nid or None,
        title=title or None,
        reason="无法匹配到 Dataset 作品（禁止用指标数值反推）",
    )


def _metric_class_and_source(
    *, declared_origin: str, batch_id: str
) -> Tuple[str, str]:
    if declared_origin == "synthetic":
        return "synthetic", f"SYNTHETIC:csv_import:{batch_id}"
    return "creator_backend", f"creator_export_csv:unverified:{batch_id}"


def _build_metrics_for_row(
    row: Dict[str, str],
    mapping: Dict[str, Optional[str]],
    *,
    declared_origin: str,
    batch_id: str,
    read_at: str,
    default_stat_window: str,
    issues: List[ImportIssue],
    row_index: int,
) -> List[SourcedMetric]:
    mclass, source = _metric_class_and_source(
        declared_origin=declared_origin, batch_id=batch_id
    )
    window = _cell(row, mapping, "stat_window") or default_stat_window or ""
    out: List[SourcedMetric] = []
    for field in METRIC_FIELDS:
        if not mapping.get(field):
            # 缺失列：不造指标行（与「空单元格」区分：空单元格仍写 missing）
            continue
        raw = _cell(row, mapping, field)
        value, presence, err, unit = _parse_metric_value(raw, field=field)
        if err == "invalid_number":
            issues.append(
                ImportIssue(
                    level="error",
                    row_index=row_index,
                    code="invalid_number",
                    message=f"字段 {field} 非法数值: {raw!r}",
                )
            )
            continue
        if err == "negative_number":
            issues.append(
                ImportIssue(
                    level="error",
                    row_index=row_index,
                    code="negative_number",
                    message=f"字段 {field} 不得为负数: {raw!r}",
                )
            )
            continue
        logical_name = "comments" if field == "comments_count" else field
        mc = mclass
        if presence in ("missing", "unavailable"):
            # 无值时 metric_class 标 missing，避免把空值当成有效后台证据
            if declared_origin == "synthetic":
                mc = "synthetic"
            else:
                mc = "missing"
        notes = "synthetic_csv_fixture; not real creator-center data"
        if declared_origin != "synthetic":
            notes = "creator_export_csv; format compatibility not yet verified"
        out.append(
            SourcedMetric(
                name=logical_name,
                value=value,
                value_raw=raw if raw != "" else None,
                source=source,
                read_at=read_at,
                presence=presence,  # type: ignore[arg-type]
                stat_window=window or None,
                notes=notes,
                metric_class=mc,  # type: ignore[arg-type]
                import_batch_id=batch_id,
                unit=unit,  # type: ignore[arg-type]
            )
        )
    return out


def _dataset_has_batch(ds: AccountPerformanceDataset, batch_id: str) -> bool:
    for w in ds.works or []:
        for m in w.metrics or []:
            if m.import_batch_id == batch_id:
                return True
    for o in ds.metric_import_orphans or []:
        if o.import_batch_id == batch_id:
            return True
        for m in o.metrics or []:
            if m.import_batch_id == batch_id:
                return True
    return False


def create_preview(
    *,
    dataset_id: str,
    file_name: str,
    raw_bytes: bytes,
    mapping_overrides: Optional[Dict[str, Optional[str]]] = None,
    declared_origin: str = "synthetic",
) -> ImportPreviewResult:
    text = _decode_csv_bytes(raw_bytes)
    headers, rows = _parse_csv_text(text)
    return create_preview_from_rows(
        dataset_id=dataset_id,
        file_name=file_name,
        headers=headers,
        rows=rows,
        mapping_overrides=mapping_overrides,
        declared_origin=declared_origin,
        content_hash=hashlib.sha256(raw_bytes).hexdigest(),
    )


def create_preview_from_rows(
    *,
    dataset_id: str,
    file_name: str,
    headers: List[str],
    rows: List[Dict[str, str]],
    mapping_overrides: Optional[Dict[str, Optional[str]]] = None,
    declared_origin: str = "synthetic",
    content_hash: Optional[str] = None,
    extra_notes: Optional[List[str]] = None,
) -> ImportPreviewResult:
    """预览核心（CSV / XLSX 共用）。rows 为已解析的字典行。"""
    ds = load_dataset(dataset_id)
    if ds is None:
        raise FileNotFoundError(f"dataset not found: {dataset_id}")
    if ds.account_role != "own":
        raise ValueError(
            "仅允许向 account_role=own 的 Dataset 汇合后台指标；"
            "external_public / demo_account 不得参与自有账号汇合。"
        )

    suggested = suggest_mapping(headers)
    mapping = apply_user_mapping(suggested, mapping_overrides)
    mapped, missing_req, unmapped = mapping_coverage(mapping)

    if content_hash is None:
        content_hash = hashlib.sha256(
            json.dumps(rows, sort_keys=True, ensure_ascii=False).encode("utf-8")
        ).hexdigest()
    batch_id = "batch_" + hashlib.sha256(
        (content_hash + dataset_id).encode("utf-8")
    ).hexdigest()[:16]
    issues: List[ImportIssue] = []

    if missing_req:
        issues.append(
            ImportIssue(
                level="error",
                code="missing_identity",
                message="缺少身份列：需要 note_id、public_url 或 title 至少一列可映射",
            )
        )
    if not any(mapping.get(f) for f in METRIC_FIELDS):
        issues.append(
            ImportIssue(
                level="error",
                code="no_metric_columns",
                message="未识别到任何表现指标列（观看/点赞/收藏等）",
            )
        )
    if mapping.get("content"):
        issues.append(
            ImportIssue(
                level="warning",
                code="content_ignored",
                message="CSV 含正文列将被忽略，不会覆盖 Dataset 已有正文",
            )
        )

    # 行级校验 + 匹配预览
    indexes = _build_work_indexes(ds)
    match_preview: List[RowMatchPreview] = []
    seen_keys: Dict[str, int] = {}
    read_at = utc_now_iso()

    for i, row in enumerate(rows):
        nid = _cell(row, mapping, "note_id")
        url = _cell(row, mapping, "public_url")
        title = _cell(row, mapping, "title")
        pub = _cell(row, mapping, "published_at")
        if not any((nid, url, title, pub)):
            issues.append(
                ImportIssue(
                    level="error",
                    row_index=i,
                    code="row_missing_identity",
                    message="该行缺少 note_id / url / title / published_at",
                )
            )
            continue
        # 重复键
        dup_key = nid or extract_note_id(url) or f"title:{_normalize_title(title)}|{_normalize_pub(pub)}"
        if dup_key in seen_keys:
            issues.append(
                ImportIssue(
                    level="warning",
                    row_index=i,
                    code="duplicate_row",
                    message=f"与第 {seen_keys[dup_key]} 行重复身份键 {dup_key!r}；确认导入时后者覆盖同批计划写入",
                )
            )
        seen_keys[dup_key] = i

        # 触发数值校验（收集 error）
        _build_metrics_for_row(
            row,
            mapping,
            declared_origin=declared_origin,
            batch_id=batch_id,
            read_at=read_at,
            default_stat_window=_cell(row, mapping, "stat_window"),
            issues=issues,
            row_index=i,
        )

        mp = match_csv_row_to_dataset(
            note_id=nid,
            public_url=url,
            title=title,
            published_at=pub,
            indexes=indexes,
        )
        mp.row_index = i
        match_preview.append(mp)

    summary = {
        "MATCHED": 0,
        "AMBIGUOUS": 0,
        "UNMATCHED": 0,
        "CREATOR_ONLY": 0,
        "total_rows": len(rows),
    }
    for m in match_preview:
        if m.match_status in summary:
            summary[m.match_status] += 1

    errors = [x for x in issues if x.level == "error"]
    can_confirm = len(errors) == 0 and len(rows) > 0 and not missing_req

    preview_id = new_id("imp_")
    notes_cap: List[str] = list(extra_notes or [])
    if declared_origin == "synthetic":
        notes_cap.append(
            "当前声明为 synthetic：确认导入后不会开启 performance_comparison_available。"
        )
    notes_cap.append(
        f"目标 Dataset={dataset_id}（own）；正文/评论保持原样，仅追加指标历史。"
    )

    # --- 跨作品综合门槛提示（导入期就让用户知道作品数够不够）---
    # ⚠️ 复用 `module_b_corpus_gate.evaluate_corpus_gate`（既有唯一判定源），
    #    **不新建第二套门槛逻辑**。
    corpus_gate_hint: Dict[str, Any] = {}
    try:
        from app.services.module_b_corpus_gate import evaluate_corpus_gate

        gate = evaluate_corpus_gate(ds)
        corpus_gate_hint = {
            "capability": gate.capability,
            "capability_reason": gate.capability_reason,
            "passed_for_cross_work": gate.passed_for_cross_work,
            "body_readable": gate.body_readable,
            "comments_attributed": gate.comments_attributed,
            "reasons": list(gate.reasons or []),
            "min_body_works": 3,
            "min_comment_works": 3,
        }
    except Exception as exc:  # 判定失败不得阻断导入流程
        corpus_gate_hint = {"error": f"门槛判定失败（不影响导入）：{exc}"}

    result = ImportPreviewResult(
        preview_id=preview_id,
        dataset_id=dataset_id,
        file_name=file_name,
        headers=headers,
        suggested_mapping=suggested,
        mapping=mapping,
        mapped_fields=mapped,
        missing_required=missing_req,
        unmapped_metrics=unmapped,
        sample_rows=rows[:5],
        row_count=len(rows),
        issues=issues,
        match_preview=match_preview,
        match_summary=summary,
        declared_origin=declared_origin,
        metrics_are_synthetic=(declared_origin == "synthetic"),
        can_confirm=can_confirm,
        import_batch_id=batch_id,
        analysis_capability_notes=notes_cap,
        corpus_gate_hint=corpus_gate_hint,
    )

    PREVIEW_DIR.mkdir(parents=True, exist_ok=True)
    payload = {
        "result": result.model_dump(mode="json"),
        "rows": rows,
        "raw_sha256": content_hash,
        "created_at": utc_now_iso(),
        "consumed": False,
    }
    atomic_write_json(_preview_path(preview_id), payload)
    return result


def load_preview(preview_id: str) -> Dict[str, Any]:
    path = _preview_path(preview_id)
    if not path.is_file():
        raise FileNotFoundError(preview_id)
    return json.loads(path.read_text(encoding="utf-8"))


def confirm_import(
    *,
    preview_id: str,
    mapping_overrides: Optional[Dict[str, Optional[str]]] = None,
) -> ImportConfirmResult:
    """用户确认后写入；失败不落半成品（先算后 save 一次）。"""
    blob = load_preview(preview_id)
    if blob.get("consumed"):
        raise ValueError("该预览已确认导入，请重新上传生成新预览（幂等：同文件同 Dataset 批次将跳过）")

    prev = ImportPreviewResult.model_validate(blob["result"])
    rows: List[Dict[str, str]] = blob["rows"]
    mapping = apply_user_mapping(prev.mapping, mapping_overrides)

    # 重新校验 can_confirm
    mapped, missing_req, _ = mapping_coverage(mapping)
    if missing_req:
        raise ValueError("映射仍缺少身份字段，拒绝写入")

    ds = load_dataset(prev.dataset_id)
    if ds is None:
        raise FileNotFoundError(prev.dataset_id)
    if ds.account_role != "own":
        raise ValueError("external_public 不得汇合自有后台指标")

    batch_id = prev.import_batch_id
    if _dataset_has_batch(ds, batch_id):
        refresh_dataset_capability(ds)
        save_dataset(ds)
        # 标记 preview consumed，避免半状态
        blob["consumed"] = True
        atomic_write_json(_preview_path(preview_id), blob)
        return ImportConfirmResult(
            dataset_id=ds.dataset_id,
            import_batch_id=batch_id,
            skipped_duplicate_batch=True,
            performance_comparison_available=ds.performance_comparison_available,
            analysis_capability_notes=list(ds.analysis_capability_notes or []),
            orphan_count=len(ds.metric_import_orphans or []),
        )

    # 快照正文/评论指纹，确认不被覆盖
    body_snap = {
        w.note_id: (w.content, w.body_status, len(w.comments or []))
        for w in ds.works
    }

    indexes = _build_work_indexes(ds)
    read_at = utc_now_iso()
    issues: List[ImportIssue] = []
    orphans: List[MetricImportOrphan] = []
    matched = ambiguous = unmatched = 0
    appended = 0

    # 同文件内重复身份：后者生效（先收集）
    planned: Dict[str, Tuple[int, Dict[str, str], RowMatchPreview]] = {}
    for i, row in enumerate(rows):
        nid = _cell(row, mapping, "note_id")
        url = _cell(row, mapping, "public_url")
        title = _cell(row, mapping, "title")
        pub = _cell(row, mapping, "published_at")
        if not any((nid, url, title, pub)):
            raise ValueError(f"第 {i} 行缺少身份字段，拒绝写入整批")
        mp = match_csv_row_to_dataset(
            note_id=nid, public_url=url, title=title, published_at=pub, indexes=indexes
        )
        mp.row_index = i
        dup_key = nid or extract_note_id(url) or f"title:{_normalize_title(title)}|{_normalize_pub(pub)}"
        planned[dup_key] = (i, row, mp)

    for dup_key, (i, row, mp) in planned.items():
        metrics = _build_metrics_for_row(
            row,
            mapping,
            declared_origin=prev.declared_origin,
            batch_id=batch_id,
            read_at=read_at,
            default_stat_window=_cell(row, mapping, "stat_window"),
            issues=issues,
            row_index=i,
        )
        err_here = [x for x in issues if x.row_index == i and x.level == "error"]
        if err_here:
            raise ValueError(
                f"第 {i} 行校验失败: {err_here[0].message}；整批未写入"
            )
        if not metrics:
            issues.append(
                ImportIssue(
                    level="warning",
                    row_index=i,
                    code="no_metrics_parsed",
                    message="该行未解析出任何指标",
                )
            )

        if mp.match_status == "MATCHED" and mp.target_note_id:
            work = indexes["by_id"].get(mp.target_note_id)
            if work is None:
                raise ValueError(f"内部错误：匹配目标丢失 {mp.target_note_id}")
            # 追加，不整表替换
            work.metrics = list(work.metrics or []) + list(metrics)
            if "csv_metrics_import" not in (work.sources_seen or []):
                work.sources_seen = list(work.sources_seen or []) + ["csv_metrics_import"]
            appended += len(metrics)
            matched += 1
        else:
            status = mp.match_status
            if status == "AMBIGUOUS":
                ambiguous += 1
            elif status == "CREATOR_ONLY":
                unmatched += 1
            else:
                unmatched += 1
                status = "UNMATCHED" if status not in ("AMBIGUOUS", "CREATOR_ONLY") else status
            orphans.append(
                MetricImportOrphan(
                    row_index=i,
                    match_status=status,  # type: ignore[arg-type]
                    match_method=mp.match_method,
                    candidate_note_ids=list(mp.candidate_note_ids or []),
                    reason=mp.reason,
                    note_id_hint=mp.note_id_hint,
                    title=_cell(row, mapping, "title") or None,
                    public_url=_cell(row, mapping, "public_url") or None,
                    published_at=_cell(row, mapping, "published_at") or None,
                    metrics=metrics,
                    import_batch_id=batch_id,
                )
            )

    # 正文评论未被改写
    for w in ds.works:
        snap = body_snap.get(w.note_id)
        if snap and snap != (w.content, w.body_status, len(w.comments or [])):
            raise RuntimeError("正文/评论在导入过程中被改写，已中止保存")

    # 追加 orphans（同 batch 先去掉旧 orphan 再加，避免重复；其他 batch 保留）
    ds.metric_import_orphans = [
        o for o in (ds.metric_import_orphans or []) if o.import_batch_id != batch_id
    ] + orphans

    meta = DatasetImportMeta(
        preview_id=preview_id,
        file_name=prev.file_name,
        mapping_profile=MAPPING_PROFILE,
        declared_origin=prev.declared_origin,  # type: ignore[arg-type]
        metrics_are_synthetic=(prev.declared_origin == "synthetic"),
        row_count=prev.row_count,
        matched_count=matched,
        ambiguous_count=ambiguous,
        unmatched_count=unmatched,
        appended_metric_count=appended,
        skipped_duplicate_batch=False,
        last_import_batch_id=batch_id,
    )
    ds.import_meta = meta
    ds.source_results = list(ds.source_results or []) + [
        SourceRunResult(
            source="csv_metrics_import",
            status="success",
            item_count=matched + ambiguous + unmatched,
            started_at=read_at,
            finished_at=utc_now_iso(),
            detail={
                "import_batch_id": batch_id,
                "declared_origin": prev.declared_origin,
                "matched": matched,
                "ambiguous": ambiguous,
                "unmatched": unmatched,
                "appended_metrics": appended,
                "mapping_profile": MAPPING_PROFILE,
            },
        )
    ]
    # 限制说明
    limit = (
        "本批指标来自 CSV 导入（synthetic）；不得当作真实经营证据。"
        if prev.declared_origin == "synthetic"
        else "本批指标来自用户上传导出（格式兼容性未验证）。"
    )
    if limit not in (ds.known_limits or []):
        ds.known_limits = list(ds.known_limits or []) + [limit]

    refresh_dataset_capability(ds)
    ds.updated_at = utc_now_iso()
    save_dataset(ds)

    blob["consumed"] = True
    atomic_write_json(_preview_path(preview_id), blob)

    return ImportConfirmResult(
        dataset_id=ds.dataset_id,
        import_batch_id=batch_id,
        matched_count=matched,
        ambiguous_count=ambiguous,
        unmatched_count=unmatched,
        appended_metric_count=appended,
        skipped_duplicate_batch=False,
        performance_comparison_available=ds.performance_comparison_available,
        analysis_capability_notes=list(ds.analysis_capability_notes or []),
        body_comments_preserved=True,
        orphan_count=len(orphans),
    )


def synthetic_fixture_path() -> Path:
    return FIXTURE_SYNTHETIC_CSV


class OrphanBindResult(BaseModel):
    dataset_id: str = ""
    bound_count: int = 0
    rejected_count: int = 0
    bound_note_ids: List[str] = Field(default_factory=list)
    messages: List[str] = Field(default_factory=list)
    performance_comparison_available: bool = False
    analysis_capability_notes: List[str] = Field(default_factory=list)


def bind_orphans(
    *,
    dataset_id: str,
    assignments: List[Dict[str, Any]],
) -> OrphanBindResult:
    """人工确认歧义/未匹配行 → 绑定到指定作品。

    assignments: [{"row_index": int, "note_id": str}, ...]
    - 只能绑定 Dataset 中已存在的作品（禁止凭空新建作品）
    - 绑定后把该 orphan 的指标追加到目标作品（追加，不覆盖）
    - 绑定的 orphan 从 metric_import_orphans 移除
    - 同一 row_index 只能绑定一次
    """
    ds = load_dataset(dataset_id)
    if ds is None:
        raise FileNotFoundError(f"dataset not found: {dataset_id}")
    if ds.account_role != "own":
        raise ValueError("仅 own Dataset 支持人工归属")

    by_note = {w.note_id: w for w in ds.works or []}
    result = OrphanBindResult(dataset_id=dataset_id)
    used_rows = set()

    remaining: List[MetricImportOrphan] = []
    for o in ds.metric_import_orphans or []:
        target = None
        for a in assignments:
            if int(a.get("row_index", -1)) == o.row_index:
                target = a
                break
        if target is None:
            remaining.append(o)
            continue
        if o.row_index in used_rows:
            result.rejected_count += 1
            result.messages.append(f"row {o.row_index} 重复绑定，已忽略")
            remaining.append(o)
            continue
        note_id = str(target.get("note_id") or "").strip()
        work = by_note.get(note_id)
        if work is None:
            result.rejected_count += 1
            result.messages.append(
                f"row {o.row_index}: 目标作品 {note_id!r} 不在 Dataset 中，拒绝绑定"
            )
            remaining.append(o)
            continue
        if not o.metrics:
            result.rejected_count += 1
            result.messages.append(f"row {o.row_index}: 无指标可绑定")
            remaining.append(o)
            continue
        work.metrics = list(work.metrics or []) + list(o.metrics)
        if "csv_metrics_import" not in (work.sources_seen or []):
            work.sources_seen = list(work.sources_seen or []) + ["csv_metrics_import"]
        used_rows.add(o.row_index)
        result.bound_count += 1
        result.bound_note_ids.append(note_id)
        result.messages.append(
            f"row {o.row_index} → {note_id}（原状态 {o.match_status}，{len(o.metrics)} 条指标）"
        )

    ds.metric_import_orphans = remaining
    refresh_dataset_capability(ds)
    ds.updated_at = utc_now_iso()
    save_dataset(ds)
    result.performance_comparison_available = ds.performance_comparison_available
    result.analysis_capability_notes = list(ds.analysis_capability_notes or [])
    return result
