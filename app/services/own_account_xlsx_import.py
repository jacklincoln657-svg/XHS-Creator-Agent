"""真实 XLSX（小红书创作者后台导出）接入。

分工：
- 笔记列表明细表 → 交给阶段 1 的匹配/校验/追加链路（单篇作品级）
- 账号周期大盘 → dataset.account_period_stats（账号级，不拆到单篇）
- 粉丝数据 → dataset.follower_stats（时间序列/快照，账号级）

真实样本观察（只读检查于 2026-10-30）：
- 明细表首行为合并横幅「最多导出排序后前1000条笔记」，第二行才是表头。
- 明细表无 note_id / URL，只有 笔记标题 + 首次发布时间 → 与自有 Dataset 的作品
  通过标题+发布时间产生候选（AMBIGUOUS），需人工确认，不自动合并。
- 日期为中文文本串（'2026年10月13日18时10分36秒'），非 Excel 日期序列号。
- 同一指标存在多种表示：比例 0.191 / 百分数 31.1 / 字符串 '28%'；
  时长 29.0(s) / 14.4(s) / '16秒'。统一归一到 ratio 与 seconds。
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from pydantic import BaseModel, Field

from app.models.own_account import (
    AccountPerformanceDataset,
    AccountPeriodStat,
    FollowerStatPoint,
    SourceRunResult,
)
from app.services.own_account_csv_import import (
    ImportConfirmResult,
    ImportPreviewResult,
    create_preview_from_rows,
    confirm_import,
)
from app.services.own_account_opencli import utc_now_iso
from app.services.own_account_store import load_dataset, save_dataset
from app.services.own_account_xlsx_units import (
    UNIT_COUNT,
    UNIT_PERCENT,
    UNIT_RATIO,
    UNIT_SECONDS,
    UNIT_UNKNOWN,
    display_unit,
    normalize_published_for_match,
    parse_count,
    parse_published_at,
    parse_ratio_like,
    parse_ratio_percent_change,
    parse_seconds,
)
from app.services.research.run_store import atomic_write_json
from app.services.xlsx_reader import Sheet, read_workbook

XLSX_PREVIEW_DIR = Path("data/raw/own_account/import_previews")

# 明细表列名 → 阶段 1 逻辑字段
DETAIL_COLUMN_MAP: Dict[str, str] = {
    "笔记标题": "title",
    "首次发布时间": "published_at",
    "体裁": "content_type",
    "曝光": "impressions",
    "观看量": "reads",
    "封面点击率": "cover_ctr",
    "点赞": "likes",
    "评论": "comments_count",
    "收藏": "collects",
    "涨粉": "follower_delta",
    "分享": "shares",
    "人均观看时长": "avg_watch_duration",
    "弹幕": "danmaku",
    "笔记链接": "public_url",
    "笔记ID": "note_id",
}

# 账号周期大盘：sheet 名 → 指标名
ACCOUNT_SHEET_METRICS: Dict[str, str] = {
    "账号总体观看数据": "account_views",
    "账号总体互动数据": "account_interaction",
    "账号总体发布数据": "account_publish",
    "账号总体涨粉数据": "account_follower",
}

# 指标名 → 单位判定
_PERCENT_METRICS = {
    "封面点击率",
    "封面点击率(%)",
    "主页转粉率(%)",
    "总完播率(%)",
}
_SECONDS_METRICS = {
    "平均观看时长(s)",
    "总观看时长(s)",
}
# 趋势表名 → 指标名（去掉「趋势」后缀）
_TREND_SUFFIX = "趋势"


class XlsxIssue(BaseModel):
    level: str
    code: str
    message: str
    sheet: str = ""


class XlsxPreviewResult(BaseModel):
    preview_id: str = ""
    dataset_id: str = ""
    file_name: str = ""
    sheets: List[str] = Field(default_factory=list)
    detected: Dict[str, str] = Field(default_factory=dict)
    detail_preview: Optional[ImportPreviewResult] = None
    account_rows: int = 0
    follower_rows: int = 0
    issues: List[XlsxIssue] = Field(default_factory=list)
    can_confirm: bool = False
    declared_origin: str = "creator_export"
    notes: List[str] = Field(default_factory=list)


def _norm_header(v: Any) -> str:
    return re.sub(r"\s+", "", str(v or "").strip())


def _find_header_row(sheet: Sheet) -> Tuple[int, List[str]]:
    """找表头行：优先含已知指标列的行；跳过合并横幅行。"""
    known = set(DETAIL_COLUMN_MAP) | {"指标", "数值", "日期"}
    best: Tuple[int, List[str]] = (-1, [])
    for idx, row in enumerate(sheet.text_rows()):
        cells = [_norm_header(c) for c in row]
        hits = sum(1 for c in cells if c in known)
        if hits >= 2:
            best = (idx, cells)
            break
    if best[0] < 0:
        # 退化：取第一行非空
        for idx, row in enumerate(sheet.text_rows()):
            cells = [_norm_header(c) for c in row]
            if any(cells):
                return idx, cells
        return 0, []
    return best


def _detail_rows(sheet: Sheet) -> Tuple[List[str], List[Dict[str, str]], List[XlsxIssue]]:
    """解析明细表 → 阶段 1 逻辑列。"""
    issues: List[XlsxIssue] = []
    hdr_idx, header_cells = _find_header_row(sheet)
    if hdr_idx < 0:
        return [], [], [XlsxIssue(level="error", code="no_header", message="明细表无表头", sheet=sheet.name)]

    logical_cols: List[str] = []
    for c in header_cells:
        logical_cols.append(DETAIL_COLUMN_MAP.get(c, c))
    if hdr_idx > 0:
        issues.append(
            XlsxIssue(
                level="info",
                code="skipped_banner",
                message=f"已跳过表头上方 {hdr_idx} 行（含合并横幅/说明行）",
                sheet=sheet.name,
            )
        )

    rows: List[Dict[str, str]] = []
    text_rows = sheet.text_rows()
    for r in text_rows[hdr_idx + 1 :]:
        if not any(str(x).strip() for x in r):
            continue
        row: Dict[str, str] = {}
        for i, logical in enumerate(logical_cols):
            if not logical:
                continue
            val = r[i] if i < len(r) else ""
            row[logical] = "" if val is None else str(val).strip()
        if not any(row.get(k) for k in ("note_id", "public_url", "title", "published_at")):
            issues.append(
                XlsxIssue(
                    level="warning",
                    code="row_without_identity",
                    message="该行没有任何作品标识字段，已跳过",
                    sheet=sheet.name,
                )
            )
            continue
        rows.append(row)
    return logical_cols, rows, issues


def _account_period_rows(sheet: Sheet) -> List[Dict[str, Any]]:
    """解析 '指标|数值' 形态的账号周期大盘表。"""
    out: List[Dict[str, Any]] = []
    hdr_idx, header_cells = _find_header_row(sheet)
    if hdr_idx < 0:
        return out
    text_rows = sheet.text_rows()
    for r in text_rows[hdr_idx + 1 :]:
        if len(r) < 2:
            continue
        name = str(r[0]).strip()
        if not name:
            continue
        raw_val = r[1]
        out.append({"metric": name, "raw": raw_val, "sheet": sheet.name})
    return out


def _follower_trend_rows(sheet: Sheet, metric_name: str) -> List[Dict[str, Any]]:
    """解析 '日期|数值' 形态的趋势表。"""
    out: List[Dict[str, Any]] = []
    hdr_idx, header_cells = _find_header_row(sheet)
    if hdr_idx < 0:
        return out
    text_rows = sheet.text_rows()
    for r in text_rows[hdr_idx + 1 :]:
        if len(r) < 2:
            continue
        date = str(r[0]).strip()
        if not date:
            continue
        out.append({"metric": metric_name, "date": date, "raw": r[1], "sheet": sheet.name})
    return out


def _classify_metric(name: str, raw: Any) -> Tuple[Optional[float], str, Optional[float]]:
    """返回 (value, unit, change_rate)。"""
    text = str(raw).strip() if raw is not None else ""
    if name in _PERCENT_METRICS:
        v, _ = parse_ratio_like(text)
        return v, UNIT_RATIO, None
    if name in _SECONDS_METRICS:
        v, _ = parse_seconds(text)
        return v, UNIT_SECONDS, None
    v, _ = parse_count(text)
    return v, UNIT_COUNT, None


def detect_workbook(path: str | Path) -> Dict[str, Any]:
    """只读检测工作簿结构。"""
    sheets = read_workbook(path)
    out: Dict[str, Any] = {
        "file_name": Path(path).name,
        "sheets": [],
        "detail_sheet": None,
        "account_sheets": [],
        "follower_sheets": [],
    }
    for s in sheets:
        hdr_idx, header = _find_header_row(s)
        info = {
            "name": s.name,
            "rows": len(s.rows),
            "header_row_index": hdr_idx,
            "headers": [h for h in header if h],
            "merged": s.merged,
        }
        out["sheets"].append(info)
        norm = {_norm_header(h) for h in header}
        if norm & set(DETAIL_COLUMN_MAP):
            out["detail_sheet"] = s.name
        elif "指标" in norm and "数值" in norm:
            if s.name in ACCOUNT_SHEET_METRICS:
                out["account_sheets"].append(s.name)
            else:
                out["account_sheets"].append(s.name)
        elif "日期" in norm and "数值" in norm:
            out["follower_sheets"].append(s.name)
    return out


def _preview_path(preview_id: str) -> Path:
    safe = re.sub(r"[^\w\-]", "_", preview_id)[:120]
    return XLSX_PREVIEW_DIR / f"{safe}.json"


def create_xlsx_preview(
    *,
    dataset_id: str,
    file_name: str,
    file_path: str | Path,
    declared_origin: str = "creator_export",
    detail_sheet_name: Optional[str] = None,
) -> XlsxPreviewResult:
    """预览 XLSX：明细表 → 阶段 1 预览；周期/粉丝表 → 账号级统计预览。"""
    ds = load_dataset(dataset_id)
    if ds is None:
        raise FileNotFoundError(f"dataset not found: {dataset_id}")
    if ds.account_role != "own":
        raise ValueError(
            "仅允许向 account_role=own 的 Dataset 汇合后台指标；"
            "external_public / demo_account 不得参与自有账号汇合。"
        )

    sheets = read_workbook(file_path)
    issues: List[XlsxIssue] = []
    detected: Dict[str, str] = {}
    detail_preview: Optional[ImportPreviewResult] = None
    account_rows = 0
    follower_rows = 0
    account_payload: List[Dict[str, Any]] = []
    follower_payload: List[Dict[str, Any]] = []

    for s in sheets:
        hdr_idx, header = _find_header_row(s)
        norm = {_norm_header(h) for h in header}
        if norm & set(DETAIL_COLUMN_MAP):
            if detail_sheet_name and s.name != detail_sheet_name:
                continue
            cols, rows, iss = _detail_rows(s)
            issues.extend(iss)
            detected["detail_sheet"] = s.name
            detected["detail_columns"] = ",".join(c for c in cols if c)
            if rows:
                content_hash = hashlib.sha256(
                    json.dumps(rows, sort_keys=True, ensure_ascii=False).encode("utf-8")
                ).hexdigest()
                detail_preview = create_preview_from_rows(
                    dataset_id=dataset_id,
                    file_name=file_name,
                    headers=cols,
                    rows=rows,
                    declared_origin=declared_origin,
                    content_hash=content_hash,
                    extra_notes=[
                        f"来源工作表：{s.name}（真实创作者后台导出结构）",
                        "明细表无 note_id/URL：以 笔记标题+首次发布时间 与自有 Dataset 作品做候选匹配。",
                    ],
                )
            else:
                issues.append(
                    XlsxIssue(
                        level="error",
                        code="no_detail_rows",
                        message=f"工作表 {s.name} 未解析出数据行",
                        sheet=s.name,
                    )
                )
        elif "指标" in norm and "数值" in norm:
            detected.setdefault("account_sheets", "")
            detected["account_sheets"] = (
                detected.get("account_sheets", "") + "," + s.name
            ).lstrip(",")
            rows = _account_period_rows(s)
            account_payload.extend(rows)
            account_rows += len(rows)
        elif "日期" in norm and "数值" in norm:
            metric = s.name
            if metric.endswith(_TREND_SUFFIX):
                metric = metric[: -len(_TREND_SUFFIX)]
            rows = _follower_trend_rows(s, metric)
            follower_payload.extend(rows)
            follower_rows += len(rows)

    notes: List[str] = [
        "账号周期大盘与粉丝趋势按账号级保存，不拆到单篇作品。",
        "单位已归一：封面点击率→比例(0-1)，观看时长→秒，环比→百分数值（可负）。",
    ]
    if declared_origin == "creator_export":
        notes.append(
            "declared_origin=creator_export：来自用户本人创作者后台导出；"
            "指标口径以真实文件为准，仍需人工核对统计窗口。"
        )

    can_confirm = detail_preview is not None and detail_preview.can_confirm
    preview_id = detail_preview.preview_id if detail_preview else ""
    result = XlsxPreviewResult(
        preview_id=preview_id,
        dataset_id=dataset_id,
        file_name=file_name,
        sheets=[s.name for s in sheets],
        detected=detected,
        detail_preview=detail_preview,
        account_rows=account_rows,
        follower_rows=follower_rows,
        issues=issues,
        can_confirm=can_confirm,
        declared_origin=declared_origin,
        notes=notes,
    )

    if preview_id:
        XLSX_PREVIEW_DIR.mkdir(parents=True, exist_ok=True)
        path = _preview_path(preview_id)
        payload: Dict[str, Any] = {}
        if path.is_file():
            payload = json.loads(path.read_text(encoding="utf-8"))
        payload["xlsx_account_payload"] = account_payload
        payload["xlsx_follower_payload"] = follower_payload
        payload["xlsx_file_name"] = file_name
        payload["xlsx_declared_origin"] = declared_origin
        payload["xlsx_file_sha256"] = hashlib.sha256(
            Path(file_path).read_bytes()
        ).hexdigest()
        atomic_write_json(path, payload)

    return result


def confirm_xlsx_import(
    *,
    preview_id: str,
) -> ImportConfirmResult:
    """确认导入：明细表走阶段 1 链路；周期/粉丝表写账号级结构。"""
    from app.services.own_account_csv_import import load_preview

    blob = load_preview(preview_id)
    base = confirm_import(preview_id=preview_id)

    ds = load_dataset(base.dataset_id)
    if ds is None:
        raise FileNotFoundError(base.dataset_id)

    account_payload = blob.get("xlsx_account_payload") or []
    follower_payload = blob.get("xlsx_follower_payload") or []
    declared_origin = blob.get("xlsx_declared_origin") or "creator_export"
    read_at = utc_now_iso()
    export_batch = base.import_batch_id
    source = f"creator_export_xlsx:{export_batch}"

    mclass = "synthetic" if declared_origin == "synthetic" else "creator_backend"

    # 账号周期大盘
    stats: List[AccountPeriodStat] = []
    for row in account_payload:
        name = str(row.get("metric") or "").strip()
        if not name:
            continue
        change_rate = None
        change_raw = None
        base_name = name
        if "环比" in name:
            base_name = name.split("环比")[0].strip() or name
            cr, _ = parse_ratio_percent_change(row.get("raw"))
            change_rate = cr
            change_raw = str(row.get("raw"))
        value, unit, _ = _classify_metric(base_name, row.get("raw"))
        stats.append(
            AccountPeriodStat(
                metric_name=base_name,
                value=value,
                value_raw=None if row.get("raw") is None else str(row.get("raw")),
                unit=unit,  # type: ignore[arg-type]
                display_unit=display_unit(unit),
                change_rate=change_rate,
                change_rate_raw=change_raw,
                source=source,
                read_at=read_at,
                export_batch_id=export_batch,
                metric_class=mclass,  # type: ignore[arg-type]
                notes=f"来自工作表 {row.get('sheet')}",
            )
        )

    # 粉丝趋势
    fstats: List[FollowerStatPoint] = []
    for row in follower_payload:
        name = str(row.get("metric") or "").strip()
        if not name:
            continue
        value, unit, _ = _classify_metric(name, row.get("raw"))
        iso, _raw = parse_published_at(row.get("date"))
        fstats.append(
            FollowerStatPoint(
                date=iso or str(row.get("date")),
                metric_name=name,
                value=value,
                value_raw=None if row.get("raw") is None else str(row.get("raw")),
                unit=unit,  # type: ignore[arg-type]
                display_unit=display_unit(unit),
                source=source,
                read_at=read_at,
                export_batch_id=export_batch,
                metric_class=mclass,  # type: ignore[arg-type]
                kind="timeseries",
                notes=f"来自工作表 {row.get('sheet')}",
            )
        )

    # 同批次去重（幂等）：先移除同 export_batch 的旧记录再追加
    ds.account_period_stats = [
        s for s in (ds.account_period_stats or []) if s.export_batch_id != export_batch
    ] + stats
    ds.follower_stats = [
        s for s in (ds.follower_stats or []) if s.export_batch_id != export_batch
    ] + fstats

    ds.source_results = list(ds.source_results or []) + [
        SourceRunResult(
            source="creator_export_xlsx",
            status="success",
            item_count=len(stats) + len(fstats),
            started_at=read_at,
            finished_at=utc_now_iso(),
            detail={
                "export_batch_id": export_batch,
                "declared_origin": declared_origin,
                "account_period_stats": len(stats),
                "follower_stats": len(fstats),
                "file_name": blob.get("xlsx_file_name"),
            },
        )
    ]
    limit = (
        "账号周期与粉丝指标来自用户本人创作者后台导出；统计窗口与口径需人工确认。"
        if declared_origin != "synthetic"
        else "账号周期与粉丝指标为模拟数据，不得当作真实经营证据。"
    )
    if limit not in (ds.known_limits or []):
        ds.known_limits = list(ds.known_limits or []) + [limit]

    ds.updated_at = utc_now_iso()
    save_dataset(ds)

    return base


__all__ = [
    "XlsxIssue",
    "XlsxPreviewResult",
    "confirm_xlsx_import",
    "create_xlsx_preview",
    "detect_workbook",
]
