"""归纳切片的**磁盘缓存适配**（线程安全）。

## 为什么需要

`synthesize_insights` 以并发 4 运行批次，每个成功批次都会调用 `cache_put`。
若 `cache_put` 是「读整个 JSON → 改 → 写回」，多个线程会互相覆盖，
甚至写出损坏的文件。本模块用一把 `threading.Lock` 串行化读改写，
并用**原子替换**保证文件不会停留在半写状态。

## 边界

- 只做存取，**不决定**缓存键。键由 `insight_pipeline.slice_cache_key`
  生成（切片内容 + 提示词 sha + 模型 + 温度），本模块不重复该逻辑。
- 缓存失效靠键变化自然发生，不设过期时间，也不按 `run_id` 判断。
- 损坏或缺失的缓存文件 ⇒ 视为空缓存，**不抛异常**（宁可重算，不可中断）。
"""
from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from app.services.research.insight_induction import InducedRecord

logger = logging.getLogger(__name__)


class DiskSliceCache:
    """一个 JSON 文件承载全部切片缓存，读写均在锁内。"""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._lock = threading.Lock()
        self._store: Dict[str, List[Dict[str, Any]]] = {}
        self._loaded = False

    # ── 内部 ──────────────────────────────────────────────────────────
    def _ensure_loaded(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        if not self.path.is_file():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            # 损坏的缓存不应让整次运行失败：丢弃并重算。
            logger.warning("slice cache unreadable, starting empty: %s", exc)
            return
        if isinstance(raw, dict):
            self._store = {
                str(k): v for k, v in raw.items() if isinstance(v, list)
            }

    def _flush(self) -> None:
        """原子写：先写临时文件，再替换目标。调用方必须已持锁。"""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(
            dir=str(self.path.parent), prefix=self.path.name, suffix=".tmp"
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(self._store, fh, ensure_ascii=False)
            os.replace(tmp, self.path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    # ── 对外（与 insight_pipeline.CacheGet / CachePut 同签名）──────────
    def get(self, key: str) -> Optional[List[InducedRecord]]:
        with self._lock:
            self._ensure_loaded()
            rows = self._store.get(key)
            if rows is None:
                return None
            # 深拷贝语义：返回新对象，避免调用方改动缓存内容。
            # ⚠️ `to_dict()` 含派生字段（如 `support_count`，是 property），
            #    由 `InducedRecord.from_dict` 负责忽略。
            return [InducedRecord.from_dict(r) for r in rows]

    def put(self, key: str, records: Sequence[InducedRecord]) -> None:
        rows = [r.to_dict() for r in records]
        with self._lock:
            self._ensure_loaded()
            self._store[key] = rows
            try:
                self._flush()
            except OSError as exc:
                # 写失败只是下次重算，不得中断归纳。
                logger.warning("slice cache write failed: %s", exc)

    def __len__(self) -> int:
        with self._lock:
            self._ensure_loaded()
            return len(self._store)
