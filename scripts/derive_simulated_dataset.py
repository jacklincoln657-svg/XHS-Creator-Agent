"""派生「模拟创作者」Dataset。

用途
----
以一个**真实公开创作者**为原型，派生出一份**独立模拟身份**的 Dataset，
使模拟创作者能在自己的命名空间（`sim_*`）里跑通模块 B 全链路，
而不触碰真实自有账号（`own_*`）的任何语义。

设计立场
--------
1. **不重新爬取**：作品正文、评论、指标一律从原型 Dataset **逐字复制**。
   原型 Dataset 文件本身**只读**，一个字节都不改。
2. **指标来源标记原样保留**：
   - `public_engagement`（真实公开互动）→ 保留 `metric_class` 与 `source`；
   - `synthetic`（模拟后台指标）→ 保留 `SYNTHETIC:` 前缀来源与 `metric_class=synthetic`。
   **不新增、不改写、不提升**任何指标的真实性等级。
3. **身份独立**：新 Dataset 的 `account_user_id` 是 `sim_*` 键，
   与原型账号 UID（他人公开账号）**完全无关**。
   原型 UID 只作为 `simulated_identity.source_platform_user_id` 记录，
   用于说明内容出处，**不构成**拥有权或绑定关系。
4. **单篇分析缓存一并复制**：`work_uid` 由 `index:public_url:内容指纹` 派生，
   内容逐字不变 → 缓存键不变 → Stage 2 单篇层零 LLM 调用、零重复成本。

用法
----
    python scripts/derive_simulated_dataset.py \
        --source demo_6c55b9e40b364625 \
        --sim-creator-id history_creator_001

    python scripts/derive_simulated_dataset.py --audit-only --source demo_6c55b9e40b364625
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path
from typing import Any, Dict, List

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.models.own_account import (  # noqa: E402
    AccountPerformanceDataset,
    OwnWorkRecord,
    SimulatedCreatorIdentity,
    SourcedMetric,
)
from app.services.own_account_opencli import utc_now_iso  # noqa: E402
from app.services.own_account_store import (  # noqa: E402
    SIMULATED_DATASETS_DIR,
    load_dataset,
    save_dataset,
)

# 模拟身份的账号 UID = owner_account_key = sim_{sim_creator_id}
SIM_PREFIX = "sim_"

# 原型 Dataset 里的身份类限制说明不继承（demo 措辞会误导身份）
_DEMO_ONLY_MARKERS = ("演示数据：", "演示账号：", "本模块不写入 CreatorMemory")


def _sha256_file(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def _copy_metrics(metrics: List[SourcedMetric]) -> List[SourcedMetric]:
    """逐字复制指标（保留 metric_class 与 source，含 SYNTHETIC 前缀）。"""
    out: List[SourcedMetric] = []
    for m in metrics or []:
        out.append(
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
                import_batch_id=m.import_batch_id,
                unit=m.unit,
                is_change_rate=m.is_change_rate,
            )
        )
    return out


def _copy_work(w: OwnWorkRecord) -> OwnWorkRecord:
    """逐字复制作品（正文、评论、指标全量）。"""
    return OwnWorkRecord(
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
        # 评论对象直接复用（原对象不可变），保证文本逐字一致
        comments=list(w.comments or []),
        metrics=_copy_metrics(w.metrics or []),
        sources_seen=list(w.sources_seen or []),
        limitations=list(w.limitations or [])
        + [
            "本篇内容派生自公开原型账号；本 Dataset 属于独立模拟身份，"
            "不代表用户自有账号作品。"
        ],
    )


def derive(
    *,
    source_dataset_id: str,
    sim_creator_id: str,
    dataset_id: str | None = None,
    max_works: int = 10,
) -> AccountPerformanceDataset:
    """从原型 Dataset 派生模拟身份 Dataset（不修改原型文件）。"""
    src = load_dataset(source_dataset_id)
    if src is None:
        raise FileNotFoundError(f"dataset not found: {source_dataset_id}")

    # 原型必须是公开来源，不得从用户自有账号 Dataset 派生模拟身份
    if src.account_role == "own":
        raise ValueError(
            "模拟身份 Dataset 必须基于公开语料（demo_account / external_public）派生，"
            "不得从用户本人自有账号 Dataset 复制。"
        )

    sim_creator_id = (sim_creator_id or "").strip()
    if not sim_creator_id:
        raise ValueError("sim_creator_id 不能为空")
    sim_uid = SIM_PREFIX + sim_creator_id

    now = utc_now_iso()
    ds_id = dataset_id or ("simds_" + sim_creator_id)

    works: List[OwnWorkRecord] = [
        _copy_work(w) for w in (src.works or [])[: max(1, int(max_works))]
    ]

    # 只继承与「数据本身」相关的限制说明；demo 身份措辞不继承
    inherited_limits = [
        lim
        for lim in (src.known_limits or [])
        if not lim.startswith(_DEMO_ONLY_MARKERS)
    ]

    proto_uid = (src.account_user_id or "").strip()
    proto_name = ""
    for w in (src.works or []):
        if (w.author or "").strip():
            proto_name = (w.author or "").strip()
            break

    ds = AccountPerformanceDataset(
        dataset_id=ds_id,
        run_id="run_"
        + hashlib.sha256(f"{ds_id}:{now}".encode("utf-8")).hexdigest()[:16],
        account_user_id=sim_uid,
        account_role="simulated",
        display_label="模拟创作者语料",
        homepage_url=src.homepage_url,
        homepage_url_input=src.homepage_url,
        status="completed",
        created_at=now,
        updated_at=now,
        max_notes=len(works),
        comment_limit=src.comment_limit,
        works=works,
        source_results=[],
        match_summary=dict(src.match_summary or {}),
        known_limits=[
            "模拟身份：内容派生自公开原型账号的公开作品与评论；"
            "本账号为独立模拟身份，与原型账号不存在拥有权或绑定关系，"
            "结论仅在模拟环境内有效，不代表任何真实账号的经营经验。",
            *inherited_limits,
        ],
        simulated_identity=SimulatedCreatorIdentity(
            sim_creator_id=sim_creator_id,
            display_name=proto_name,
            source_platform_user_id=proto_uid,
            source_homepage_url=src.homepage_url,
            account_user_id=sim_uid,
            data_origin="derived_from_public_prototype",
            provenance_note=(
                f"原型账号为他人公开账号（{proto_uid}）；"
                "本 Dataset 为独立模拟身份，不得视为用户自有账号，"
                "不得对外声称已绑定该原型账号。"
            ),
        ),
        # 单篇分析缓存一并复制 → Stage 2 单篇层零 LLM 调用
        single_analysis_cache=dict(src.single_analysis_cache or {}),
        performance_comparison_available=False,
        analysis_capability_notes=list(src.analysis_capability_notes or []),
    )
    save_dataset(ds)
    return ds


def _audit(ds: AccountPerformanceDataset, src_id: str) -> Dict[str, Any]:
    """派生结果的核对表（供人工验收）。"""
    from app.services.module_b_corpus_gate import is_synthetic_metric
    from app.services.module_b_single_cache import (
        compute_analysis_version,
        compute_work_uid,
        lookup_cached,
    )

    pub = 0
    syn = 0
    for w in ds.works:
        for m in (w.metrics or []):
            if is_synthetic_metric(m):
                syn += 1
            elif m.metric_class == "public_engagement":
                pub += 1

    av = compute_analysis_version()
    hits = 0
    for idx, w in enumerate(ds.works):
        uid = compute_work_uid(w, index=idx)
        if lookup_cached(ds, w, work_uid=uid, analysis_version=av) is not None:
            hits += 1

    src = load_dataset(src_id)
    src_pub = sum(
        1
        for w in (src.works or [])
        for m in (w.metrics or [])
        if m.metric_class == "public_engagement" and not is_synthetic_metric(m)
    )
    src_syn = sum(
        1
        for w in (src.works or [])
        for m in (w.metrics or [])
        if is_synthetic_metric(m)
    )

    return {
        "dataset_id": ds.dataset_id,
        "account_user_id": ds.account_user_id,
        "account_role": ds.account_role,
        "display_label": ds.display_label,
        "sim_creator_id": getattr(ds.simulated_identity, "sim_creator_id", ""),
        "source_platform_user_id": getattr(
            ds.simulated_identity, "source_platform_user_id", ""
        ),
        "works": len(ds.works),
        "comments": sum(len(w.comments or []) for w in ds.works),
        "public_engagement_metrics": pub,
        "synthetic_metrics": syn,
        "source_public_engagement_metrics": src_pub,
        "source_synthetic_metrics": src_syn,
        "cache_hits": hits,
        "cache_total": len(ds.works),
        "analysis_version": av,
        "path": str(SIMULATED_DATASETS_DIR / f"{ds.dataset_id}.json"),
    }


def _find_source_file(dataset_id: str) -> Path | None:
    """定位原型 Dataset 的实际文件路径（用于 hash 前后对比）。"""
    from app.services.own_account_store import all_datasets_dirs

    for base in all_datasets_dirs():
        p = base / f"{dataset_id}.json"
        if p.is_file():
            return p
    return None


def main(argv: List[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="派生模拟创作者 Dataset")
    ap.add_argument("--source", default="", help="原型 Dataset id")
    ap.add_argument("--sim-creator-id", default="", help="内部模拟创作者 id（无前缀）")
    ap.add_argument(
        "--dataset-id", default="", help="自定义 dataset_id（默认 simds_{sim_creator_id}）"
    )
    ap.add_argument("--max-works", type=int, default=10)
    ap.add_argument("--audit-only", action="store_true", help="只核对，不派生")
    args = ap.parse_args(argv)

    if args.audit_only:
        if not args.source:
            print("--audit-only 需要 --source")
            return 2
        src = load_dataset(args.source)
        if src is None:
            print(f"dataset not found: {args.source}")
            return 1
        print(json.dumps(_audit(src, args.source), ensure_ascii=False, indent=2))
        return 0

    if not args.source or not args.sim_creator_id:
        ap.print_help()
        return 2

    src_file = _find_source_file(args.source)
    before = _sha256_file(src_file) if src_file else ""

    ds = derive(
        source_dataset_id=args.source,
        sim_creator_id=args.sim_creator_id,
        dataset_id=args.dataset_id or None,
        max_works=args.max_works,
    )

    after = _sha256_file(src_file) if src_file else ""
    report = _audit(ds, args.source)
    report["source_file"] = str(src_file) if src_file else ""
    report["source_file_sha256_before"] = before[:16]
    report["source_file_sha256_after"] = after[:16]
    report["source_file_unchanged"] = bool(before) and before == after
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
