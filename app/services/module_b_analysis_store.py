"""账号表现分析结果落盘（与 Dataset / CreatorMemory 分离）。"""

from __future__ import annotations

import json
import re
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

from app.models.module_b_analysis import ModuleBAnalysisRun
from app.services.research.run_store import atomic_write_json

ANALYSIS_DIR = Path("data/raw/module_b_analysis")


def new_analysis_id() -> str:
    return "an_" + uuid.uuid4().hex[:16]


def analysis_path(analysis_id: str) -> Path:
    safe = re.sub(r"[^\w\-]", "_", analysis_id)[:120]
    return ANALYSIS_DIR / f"{safe}.json"


def save_analysis(run: ModuleBAnalysisRun | Dict[str, Any]) -> ModuleBAnalysisRun:
    if isinstance(run, dict):
        rec = ModuleBAnalysisRun.model_validate(run)
    else:
        rec = run
    atomic_write_json(analysis_path(rec.analysis_id), rec.model_dump(mode="json"))
    return rec


def load_analysis(analysis_id: str) -> Optional[ModuleBAnalysisRun]:
    path = analysis_path(analysis_id)
    if not path.is_file():
        return None
    try:
        return ModuleBAnalysisRun.model_validate(
            json.loads(path.read_text(encoding="utf-8"))
        )
    except Exception:
        return None


def list_analyses(*, limit: int = 40) -> List[Dict[str, Any]]:
    if not ANALYSIS_DIR.exists():
        return []
    rows: List[Dict[str, Any]] = []
    for p in ANALYSIS_DIR.glob("*.json"):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            rows.append(
                {
                    "analysis_id": data.get("analysis_id"),
                    "dataset_id": data.get("dataset_id"),
                    "account_role": data.get("account_role"),
                    "display_label": data.get("display_label"),
                    "status": data.get("status"),
                    "created_at": data.get("created_at"),
                    "updated_at": data.get("updated_at"),
                    "single_note_count": len(data.get("single_note") or []),
                    "cross_work_count": len(data.get("cross_work") or []),
                    "candidate_count": len(data.get("experience_candidates") or []),
                }
            )
        except Exception:
            continue
    rows.sort(key=lambda r: r.get("updated_at") or r.get("created_at") or "", reverse=True)
    return rows[: max(1, int(limit))]
