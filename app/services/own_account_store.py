"""自有账号 Dataset 落盘：自有与外部测试语料分目录。"""

from __future__ import annotations

import json
import re
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

from app.models.own_account import AccountPerformanceDataset, AccountRole
from app.services.research.run_store import atomic_write_json

OWN_DATASETS_DIR = Path("data/raw/own_account/datasets")
EXTERNAL_DATASETS_DIR = Path("data/raw/module_b_external/datasets")
DEMO_DATASETS_DIR = Path("data/raw/module_b_demo/datasets")
# 模拟创作者 Dataset：独立目录，与 own / external / demo 完全隔离
SIMULATED_DATASETS_DIR = Path("data/raw/module_b_simulated/datasets")
# 兼容旧常量名
DATASETS_DIR = OWN_DATASETS_DIR

def all_datasets_dirs() -> tuple:
    """全部 Dataset 目录（动态读取模块常量，便于测试隔离）。"""
    return (
        OWN_DATASETS_DIR,
        EXTERNAL_DATASETS_DIR,
        DEMO_DATASETS_DIR,
        SIMULATED_DATASETS_DIR,
    )


def new_id(prefix: str = "") -> str:
    hid = uuid.uuid4().hex[:16]
    return f"{prefix}{hid}" if prefix else hid


def datasets_dir_for(role: AccountRole | str) -> Path:
    if str(role) == "external_public":
        return EXTERNAL_DATASETS_DIR
    if str(role) == "demo_account":
        return DEMO_DATASETS_DIR
    if str(role) == "simulated":
        return SIMULATED_DATASETS_DIR
    return OWN_DATASETS_DIR


def dataset_path(dataset_id: str, *, role: AccountRole | str = "own") -> Path:
    safe = re.sub(r"[^\w\-]", "_", dataset_id)[:120]
    return datasets_dir_for(role) / f"{safe}.json"


def _find_path(dataset_id: str) -> Optional[Path]:
    safe = re.sub(r"[^\w\-]", "_", dataset_id)[:120]
    for base in all_datasets_dirs():
        p = base / f"{safe}.json"
        if p.is_file():
            return p
    return None


def save_dataset(ds: AccountPerformanceDataset | Dict[str, Any]) -> AccountPerformanceDataset:
    if isinstance(ds, dict):
        rec = AccountPerformanceDataset.model_validate(ds)
    else:
        rec = ds
    path = dataset_path(rec.dataset_id, role=rec.account_role)
    atomic_write_json(path, rec.model_dump(mode="json"))
    return rec


def load_dataset(dataset_id: str) -> Optional[AccountPerformanceDataset]:
    path = _find_path(dataset_id)
    if path is None:
        return None
    try:
        return AccountPerformanceDataset.model_validate(
            json.loads(path.read_text(encoding="utf-8"))
        )
    except Exception:
        return None


def list_datasets(*, limit: int = 40, role: Optional[str] = None) -> List[Dict[str, Any]]:
    bases: List[Path] = []
    if role == "external_public":
        bases = [EXTERNAL_DATASETS_DIR]
    elif role == "own":
        bases = [OWN_DATASETS_DIR]
    elif role == "demo_account":
        bases = [DEMO_DATASETS_DIR]
    elif role == "simulated":
        bases = [SIMULATED_DATASETS_DIR]
    else:
        bases = list(all_datasets_dirs())
    rows: List[Dict[str, Any]] = []
    for base in bases:
        if not base.exists():
            continue
        for p in base.glob("*.json"):
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                rows.append(
                    {
                        "dataset_id": data.get("dataset_id"),
                        "run_id": data.get("run_id"),
                        "account_user_id": data.get("account_user_id"),
                        "account_role": data.get("account_role") or "own",
                        "display_label": data.get("display_label") or "",
                        "demo_identity": data.get("demo_identity"),
                        "simulated_identity": data.get("simulated_identity"),
                        "homepage_url": data.get("homepage_url"),
                        "status": data.get("status"),
                        "created_at": data.get("created_at"),
                        "updated_at": data.get("updated_at"),
                        "work_count": len(data.get("works") or []),
                        # Stage 5.3：未确认归属的导入行数（待处理导入待办用）
                        # 列表接口带上该字段，避免前端为计数逐个拉详情。
                        "orphan_count": len(data.get("metric_import_orphans") or []),
                        "match_summary": data.get("match_summary") or {},
                        "whoami": data.get("whoami"),
                        "corpus_gate": data.get("corpus_gate"),
                    }
                )
            except Exception:
                continue
    rows.sort(key=lambda r: r.get("updated_at") or r.get("created_at") or "", reverse=True)
    return rows[: max(1, int(limit))]
