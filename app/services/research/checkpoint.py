"""轻量检查点：保存阶段进度，便于中断后观察（非完整自适应恢复）。"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from app.services.research.models import CheckpointState

CKPT_DIR = Path("data/raw/research_checkpoints")


def save_checkpoint(state: CheckpointState) -> Path:
    CKPT_DIR.mkdir(parents=True, exist_ok=True)
    path = CKPT_DIR / f"{state.run_id}.json"
    payload = {
        "run_id": state.run_id,
        "stage": state.stage,
        "used_keywords": state.used_keywords,
        "candidate_urls": state.candidate_urls,
        "accepted_urls": state.accepted_urls,
        "budget": state.budget,
        "saved_at": datetime.now().isoformat(timespec="seconds"),
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return path
