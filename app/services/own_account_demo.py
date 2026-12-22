"""演示账号数据（Module B 演示样本）。

严格分层：
- 演示内容：大 V 的真实公开作品/正文/评论 → account_role=demo_account，
  保留原始公开来源、账号标识、作品标识；不是用户本人作品。
- 演示指标：为演示生成的虚拟后台指标 → metric_class=synthetic，
  不开启真实表现对照，不作为 CreatorMemory 依据。

不修改生产证据门槛：演示 Dataset 通过 dataset 隔离 + role 标识，
而不是放松证据规则。
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from app.models.own_account import (
    AccountPerformanceDataset,
    DemoAccountIdentity,
    OwnWorkRecord,
    SourcedMetric,
)
from app.services.own_account_opencli import utc_now_iso
from app.services.own_account_store import (
    DEMO_DATASETS_DIR,
    load_dataset,
    new_id,
    save_dataset,
)
from app.services.research.run_store import atomic_write_json

DEMO_DATASET_INDEX = Path("data/raw/module_b_demo/index.json")

DEMO_DISPLAY_LABEL = "演示账号（大 V 公开语料）"
DEMO_ORIGIN_NOTE = (
    "演示数据：内容为公开抓取的他人账号作品与评论（非用户本人账号）；"
    "后台表现为按真实导出结构构造的模拟指标，不作真实绩效证据。"
)

# 模拟后台指标的字段与量级（依据真实导出明细表字段集合）
DEMO_METRIC_FIELDS: Tuple[Tuple[str, str], ...] = (
    ("impressions", "count"),
    ("reads", "count"),
    ("cover_ctr", "ratio"),
    ("likes", "count"),
    ("comments", "count"),
    ("collects", "count"),
    ("shares", "count"),
    ("follower_delta", "count"),
    ("avg_watch_duration", "seconds"),
)


def _stable(note_id: str, salt: str) -> int:
    return int(hashlib.md5(f"{note_id}:{salt}".encode("utf-8")).hexdigest()[:8], 16)


def build_demo_metrics(
    note_id: str,
    *,
    read_at: str,
    batch_id: str,
    stat_window: str = "lifetime",
) -> List[SourcedMetric]:
    """为演示作品生成稳定可复现的模拟后台指标（全部 synthetic）。"""
    seed = _stable(note_id, "demo")
    likes = 200 + (seed % 800)
    impressions = likes * (12 + (seed % 20))
    reads = int(impressions * (0.18 + (seed % 15) / 100.0))
    cover_ctr = round(0.15 + (seed % 30) / 100.0, 3)
    collects = likes // (2 + (seed % 4))
    comments = likes // (6 + (seed % 6))
    shares = likes // (12 + (seed % 8))
    follower_delta = max(0, likes // (40 + (seed % 60)))
    duration = float(8 + (seed % 40))
    values = {
        "impressions": impressions,
        "reads": reads,
        "cover_ctr": cover_ctr,
        "likes": likes,
        "comments": comments,
        "collects": collects,
        "shares": shares,
        "follower_delta": follower_delta,
        "avg_watch_duration": duration,
    }
    out: List[SourcedMetric] = []
    for name, unit in DEMO_METRIC_FIELDS:
        out.append(
            SourcedMetric(
                name=name,
                value=float(values[name]),
                value_raw=str(values[name]),
                source=f"SYNTHETIC:demo_backend_metrics:{batch_id}",
                read_at=read_at,
                presence="present",
                stat_window=stat_window,
                notes=(
                    "模拟后台指标（演示用）；字段集合对齐真实创作者后台导出结构，"
                    "非该账号真实创作者后台数据。"
                ),
                metric_class="synthetic",
                import_batch_id=batch_id,
                unit=unit,  # type: ignore[arg-type]
            )
        )
    return out


def build_demo_dataset(
    *,
    source_dataset_id: str,
    dataset_id: Optional[str] = None,
    max_works: int = 10,
) -> AccountPerformanceDataset:
    """从公开语料 Dataset 复制出隔离的演示 Dataset。

    只取公开作品/正文/评论；指标换成 synthetic 演示指标；
    原 Dataset 的 public_engagement 指标保留并标记来源。
    """
    src = load_dataset(source_dataset_id)
    if src is None:
        raise FileNotFoundError(f"dataset not found: {source_dataset_id}")
    if src.account_role == "own":
        raise ValueError(
            "演示 Dataset 必须基于公开语料（external_public）构建，"
            "不得从用户本人自有账号 Dataset 复制。"
        )

    now = utc_now_iso()
    batch_id = "demo_batch_" + hashlib.sha256(
        f"{source_dataset_id}:{now}".encode("utf-8")
    ).hexdigest()[:12]
    ds_id = dataset_id or new_id("demo_")

    works: List[OwnWorkRecord] = []
    for w in (src.works or [])[: max(1, int(max_works))]:
        demo_metrics = build_demo_metrics(
            w.note_id, read_at=now, batch_id=batch_id
        )
        # 保留公开互动指标（来源 public_*），叠加模拟后台指标
        public_metrics = [
            SourcedMetric(
                name=m.name,
                value=m.value,
                value_raw=m.value_raw,
                source=m.source,
                read_at=m.read_at,
                presence=m.presence,
                stat_window=m.stat_window,
                notes=m.notes,
                metric_class=m.metric_class,
                unit=m.unit,
            )
            for m in (w.metrics or [])
            if str(m.source or "").startswith("public")
        ]
        works.append(
            OwnWorkRecord(
                note_id=w.note_id,
                public_url=w.public_url,
                title=w.title,
                published_at=w.published_at,
                content=w.content,
                author=w.author,
                content_type=w.content_type,
                match_status=w.match_status,
                match_method=w.match_method,
                body_status=w.body_status,
                body_error=w.body_error,
                body_fetched_at=w.body_fetched_at,
                comments_status=w.comments_status,
                comments_error=w.comments_error,
                comments_fetched_at=w.comments_fetched_at,
                comments_count_fetched=w.comments_count_fetched,
                comments=list(w.comments or []),
                metrics=public_metrics + demo_metrics,
                sources_seen=list(w.sources_seen or [])
                + ["demo_public_content", "SYNTHETIC_demo_backend_metrics"],
                limitations=list(w.limitations or [])
                + [
                    "演示内容为公开抓取的他人账号作品/评论，非用户本人账号。",
                    "后台表现为模拟数据，不得作为真实绩效证据。",
                ],
            )
        )

    ds = AccountPerformanceDataset(
        dataset_id=ds_id,
        run_id=new_id("run_"),
        account_user_id=src.account_user_id,
        account_role="demo_account",
        display_label=DEMO_DISPLAY_LABEL,
        homepage_url=src.homepage_url,
        homepage_url_input=src.homepage_url,
        whoami=src.whoami,
        status="completed",
        created_at=now,
        updated_at=now,
        max_notes=len(works),
        works=works,
        source_results=[],
        match_summary=dict(src.match_summary or {}),
        known_limits=[
            DEMO_ORIGIN_NOTE,
            *list(src.known_limits or []),
        ],
        demo_identity=DemoAccountIdentity(
            display_name=(src.works[0].author if src.works else "") or "",
            homepage_url=src.homepage_url,
            account_user_id=src.account_user_id,
            data_origin="public_web",
            provenance_note=DEMO_ORIGIN_NOTE,
        ),
    )
    save_dataset(ds)
    _update_index(ds)
    return ds


def _update_index(ds: AccountPerformanceDataset) -> None:
    DEMO_DATASET_INDEX.parent.mkdir(parents=True, exist_ok=True)
    rows: List[Dict[str, Any]] = []
    if DEMO_DATASET_INDEX.is_file():
        try:
            rows = json.loads(DEMO_DATASET_INDEX.read_text(encoding="utf-8"))
        except Exception:
            rows = []
    rows = [r for r in rows if r.get("dataset_id") != ds.dataset_id]
    rows.append(
        {
            "dataset_id": ds.dataset_id,
            "source_dataset_id": ds.homepage_url,
            "account_role": ds.account_role,
            "display_label": ds.display_label,
            "work_count": len(ds.works or []),
            "created_at": ds.created_at,
            "demo_identity": ds.demo_identity.model_dump(mode="json")
            if ds.demo_identity
            else None,
            "notes": DEMO_ORIGIN_NOTE,
        }
    )
    atomic_write_json(DEMO_DATASET_INDEX, rows)


def list_demo_datasets() -> List[Dict[str, Any]]:
    if not DEMO_DATASET_INDEX.is_file():
        return []
    try:
        return json.loads(DEMO_DATASET_INDEX.read_text(encoding="utf-8"))
    except Exception:
        return []


def find_public_source_datasets() -> List[Dict[str, Any]]:
    """列出可用于构建演示 Dataset 的公开语料 Dataset。"""
    from app.services.own_account_store import list_datasets

    return [
        d
        for d in list_datasets(limit=50, role="external_public")
        if int(d.get("work_count") or 0) > 0
    ]


__all__ = [
    "DEMO_DISPLAY_LABEL",
    "DEMO_ORIGIN_NOTE",
    "build_demo_dataset",
    "build_demo_metrics",
    "find_public_source_datasets",
    "list_demo_datasets",
]
