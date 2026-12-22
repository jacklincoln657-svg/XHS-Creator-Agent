"""自有账号受众报告：采集 / 单篇分析 / 报告生成（M1 / M2 / M5）。

文件生命周期
------------
1. **M1 采集** → 写入 ``audience_tmp/{run_id}/``（临时）
2. **M2 单篇分析** → 结果写回同一临时目录
3. **M3 汇总** → 写入 ``audience_digest/{dataset_id}.md``（保留）
4. **M4 账号级分析** → 产出报告
5. **M5 清理** → **无论成功失败，都删除临时目录**（``finally``）

设计要点
--------
- **单篇失败不中断整批**：任一篇分析异常只记录状态，账号级报告仍能产出。
- **作者本人评论不进 LLM**：置顶引导语不是读者反馈，会污染受众画像。
- **清理限定范围**：只删本次 ``run_id`` 目录，绝不碰其它 run / 既有 bundle。
- **清理留痕**：清理结果写入报告元信息（删了多少文件、多少 KB）。
"""
from __future__ import annotations

import asyncio
import json
import shutil
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from app.services.own_account_audience_digest import (
    AudienceDigest,
    DigestWork,
    build_digest,
    save_digest,
)

# ---------------------------------------------------------------- 路径常量

OWN_ACCOUNT_ROOT = Path("data/raw/own_account")
TMP_ROOT = OWN_ACCOUNT_ROOT / "audience_tmp"
REPORT_DIR = OWN_ACCOUNT_ROOT / "audience_report"

#: 单篇分析时每篇送入 LLM 的评论条数上限
DEFAULT_MAX_COMMENTS_PER_NOTE = 50

#: 并发度（LLM 调用并发，避免打爆服务端）
DEFAULT_CONCURRENCY = 4


# ---------------------------------------------------------------- 数据结构


@dataclass
class SingleAnalysis:
    """单篇作品的单篇评论分析结果。"""

    note_id: str
    status: str = "absent"  # present / failed / absent / skipped
    snapshot: Optional[Dict[str, Any]] = None
    error: str = ""
    comments_used: int = 0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "note_id": self.note_id,
            "status": self.status,
            "snapshot": self.snapshot,
            "error": self.error,
            "comments_used": self.comments_used,
        }


@dataclass
class CleanupResult:
    """临时目录清理结果（写入报告元信息，留痕）。"""

    attempted: bool = False
    succeeded: bool = False
    removed_files: int = 0
    removed_bytes: int = 0
    tmp_dir: str = ""
    error: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "attempted": self.attempted,
            "succeeded": self.succeeded,
            "removed_files": self.removed_files,
            "removed_bytes": self.removed_bytes,
            "removed_kb": round(self.removed_bytes / 1024, 1),
            "tmp_dir": self.tmp_dir,
            "error": self.error,
        }


@dataclass
class CollectOutcome:
    """M1 + M2 的执行结果。"""

    run_id: str
    dataset_id: str
    tmp_dir: str
    works_total: int = 0
    works_collected: int = 0
    works_failed: int = 0
    comments_collected: int = 0
    analyses_present: int = 0
    analyses_failed: int = 0
    errors: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "run_id": self.run_id,
            "dataset_id": self.dataset_id,
            "tmp_dir": self.tmp_dir,
            "works_total": self.works_total,
            "works_collected": self.works_collected,
            "works_failed": self.works_failed,
            "comments_collected": self.comments_collected,
            "analyses_present": self.analyses_present,
            "analyses_failed": self.analyses_failed,
            "errors": list(self.errors),
        }


# ---------------------------------------------------------------- 工具


def new_run_id() -> str:
    """本次运行的唯一目录名（沿用项目 %Y%m%d_%H%M%S 惯例）。"""
    return datetime.now().strftime("%Y%m%d_%H%M%S")


def tmp_dir_for(run_id: str) -> Path:
    return TMP_ROOT / run_id


def _dir_stats(path: Path) -> Tuple[int, int]:
    """返回 (文件数, 总字节)。"""
    if not path.exists():
        return 0, 0
    files = 0
    total = 0
    for p in path.rglob("*"):
        if p.is_file():
            files += 1
            try:
                total += p.stat().st_size
            except OSError:
                pass
    return files, total


def cleanup_tmp_dir(run_id: str) -> CleanupResult:
    """删除本次运行的临时目录。

    **只删 ``audience_tmp/{run_id}/``** —— 不触碰其它 run 目录、
    ``data/raw/notes/`` 或任何既有产物。
    """
    result = CleanupResult(attempted=True, tmp_dir=str(tmp_dir_for(run_id)))
    target = tmp_dir_for(run_id)

    # 安全阀：目录名必须像 run_id（数字/下划线），否则拒绝删除
    if not run_id or not all(ch.isdigit() or ch == "_" for ch in run_id):
        result.error = "run_id 格式异常，拒绝删除"
        return result

    if not target.exists():
        result.succeeded = True
        return result

    files, total = _dir_stats(target)
    result.removed_files = files
    result.removed_bytes = total

    try:
        shutil.rmtree(target)
        result.succeeded = True
    except Exception as e:  # noqa: BLE001 —— 清理失败不得影响主流程
        result.error = f"{type(e).__name__}: {e}"
    return result


# ---------------------------------------------------------------- M1 采集


async def collect_comments(
    dataset: Any,
    *,
    run_id: Optional[str] = None,
    comment_limit: int = 80,
    max_works: Optional[int] = None,
    client: Optional[Any] = None,
) -> CollectOutcome:
    """重新采集作品评论，写入临时目录。

    复用 ``own_account_opencli.fetch_comments`` 采集，
    落盘格式与 ``NoteBundle`` 对齐但**位置隔离**（不写 ``data/raw/notes/``）。
    """
    from app.services.own_account_opencli import OwnAccountOpenCLI

    run_id = run_id or new_run_id()
    target_dir = tmp_dir_for(run_id)
    target_dir.mkdir(parents=True, exist_ok=True)

    outcome = CollectOutcome(
        run_id=run_id,
        dataset_id=getattr(dataset, "dataset_id", "") or "",
        tmp_dir=str(target_dir),
    )

    works_all = list(getattr(dataset, "works", []) or [])
    if max_works is not None:
        works_all = works_all[: int(max_works)]
    outcome.works_total = len(works_all)

    owns_client = client is None
    if owns_client:
        client = OwnAccountOpenCLI()

    try:
        for work in works_all:
            note_id = getattr(work, "note_id", "") or ""
            url = getattr(work, "public_url", "") or ""
            title = getattr(work, "title", "") or ""
            if not note_id or not url:
                outcome.works_failed += 1
                outcome.errors.append(f"{note_id or title or '?'}: 缺少 note_id 或 url")
                continue

            try:
                res = await client.fetch_comments(url, limit=int(comment_limit))
            except Exception as e:  # noqa: BLE001
                outcome.works_failed += 1
                outcome.errors.append(f"{note_id}: 采集异常 {type(e).__name__}")
                continue

            if not res.get("success"):
                outcome.works_failed += 1
                outcome.errors.append(
                    f"{note_id}: 采集失败 {res.get('error') or res.get('error_code') or '未知'}"
                )
                continue

            rows = res.get("comments") or []
            texts = [_comment_text(r) for r in rows]
            texts = [t for t in texts if t]

            payload = {
                "note_id": note_id,
                "title": title,
                "url": url,
                "author": getattr(work, "author", "") or "",
                "comments_raw": texts,
                "comment_snapshot": None,
                "fetched_at": datetime.now().isoformat(timespec="seconds"),
                "comment_limit": int(comment_limit),
                "comments_fetched": len(texts),
            }
            (target_dir / f"{note_id}.json").write_text(
                json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
            )

            outcome.works_collected += 1
            outcome.comments_collected += len(texts)
    finally:
        if owns_client:
            close = getattr(client, "aclose", None)
            if close:
                try:
                    await close()
                except Exception:  # noqa: BLE001
                    pass

    return outcome


def _comment_text(row: Any) -> str:
    """从采集结果的一行里取评论文本（兼容 dict / dataclass / pydantic）。"""
    if isinstance(row, str):
        return row.strip()
    if isinstance(row, dict):
        for key in ("text", "content", "comment", "desc", "note"):
            v = row.get(key)
            if v:
                return str(v).strip()
        return ""
    # 对象（OwnCommentRecord 等）：优先取 text 字段
    for key in ("text", "content", "comment", "desc"):
        v = getattr(row, key, None)
        if v:
            return str(v).strip()
    return ""


async def stage_comments_from_dataset(
    dataset: Any,
    *,
    run_id: Optional[str] = None,
    max_works: Optional[int] = None,
) -> CollectOutcome:
    """把 **dataset 里已采到的评论** 落到临时目录（不重新联网采集）。

    用于一步模式：``build_dataset`` 已经采集过评论，这里直接复用，
    避免同一批评论被抓两次（省时间、也降低被限流的概率）。
    """
    run_id = run_id or new_run_id()
    target_dir = tmp_dir_for(run_id)
    target_dir.mkdir(parents=True, exist_ok=True)

    outcome = CollectOutcome(
        run_id=run_id,
        dataset_id=getattr(dataset, "dataset_id", "") or "",
        tmp_dir=str(target_dir),
    )

    works_all = list(getattr(dataset, "works", []) or [])
    if max_works is not None:
        works_all = works_all[: int(max_works)]
    outcome.works_total = len(works_all)

    for work in works_all:
        note_id = getattr(work, "note_id", "") or ""
        if not note_id:
            outcome.works_failed += 1
            continue

        texts = [
            _comment_text(c) for c in (getattr(work, "comments", []) or [])
        ]
        texts = [t for t in texts if t]

        if not texts:
            outcome.works_failed += 1
            outcome.errors.append(f"{note_id}: 无评论（采集阶段未取得）")
            continue

        payload = {
            "note_id": note_id,
            "title": getattr(work, "title", "") or "",
            "url": getattr(work, "public_url", "") or "",
            "author": getattr(work, "author", "") or "",
            "comments_raw": texts,
            "comment_snapshot": None,
            "fetched_at": datetime.now().isoformat(timespec="seconds"),
            "comments_fetched": len(texts),
        }
        (target_dir / f"{note_id}.json").write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        outcome.works_collected += 1
        outcome.comments_collected += len(texts)

    return outcome


# ---------------------------------------------------------------- M2 单篇分析


def analyze_single_note(
    comments: Sequence[Any],
    *,
    note_title: str = "",
    max_comments: int = DEFAULT_MAX_COMMENTS_PER_NOTE,
) -> Tuple[Optional[Dict[str, Any]], str]:
    """分析单篇作品的评论，返回 (snapshot dict, error)。

    失败返回 (None, 错误信息)，**不抛异常** —— 单篇失败不应中断整批。
    """
    from app.services.comment.comment_analyzer import analyze_comments

    inputs = []
    for c in comments:
        if isinstance(c, str):
            inputs.append(c)
        elif isinstance(c, dict):
            inputs.append(c)
        else:
            text = getattr(c, "text", "") or ""
            if text:
                inputs.append({"text": text, "likes": getattr(c, "likes", 0) or 0})
    if not inputs:
        return None, "无评论"

    try:
        snap = analyze_comments(
            inputs,
            note_title=note_title,
            max_comments=int(max_comments),
        )
    except Exception as e:  # noqa: BLE001
        return None, f"{type(e).__name__}: {e}"

    return snap.model_dump(mode="json"), ""


async def analyze_collected(
    tmp_dir: Path,
    *,
    dataset: Any = None,
    concurrency: int = DEFAULT_CONCURRENCY,
    max_comments: int = DEFAULT_MAX_COMMENTS_PER_NOTE,
) -> Dict[str, SingleAnalysis]:
    """并发分析临时目录里的每篇作品评论。

    返回 ``{note_id: SingleAnalysis}``。
    """
    if not tmp_dir.exists():
        return {}

    files = sorted(tmp_dir.glob("*.json"))
    if not files:
        return {}

    titles: Dict[str, str] = {}
    if dataset is not None:
        for w in getattr(dataset, "works", []) or []:
            titles[getattr(w, "note_id", "") or ""] = getattr(w, "title", "") or ""

    sem = asyncio.Semaphore(max(1, int(concurrency)))

    async def one(path: Path) -> Tuple[str, SingleAnalysis]:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except Exception as e:  # noqa: BLE001
            return path.stem, SingleAnalysis(
                note_id=path.stem, status="failed", error=f"读取失败 {type(e).__name__}"
            )

        note_id = payload.get("note_id") or path.stem
        title = payload.get("title") or titles.get(note_id, "")
        comments = payload.get("comments_raw") or []

        if not comments:
            return note_id, SingleAnalysis(
                note_id=note_id, status="skipped", error="无评论", comments_used=0
            )

        async with sem:
            snap, err = await asyncio.to_thread(
                analyze_single_note,
                comments,
                note_title=title,
                max_comments=max_comments,
            )

        if snap is None:
            return note_id, SingleAnalysis(
                note_id=note_id, status="failed", error=err, comments_used=len(comments)
            )

        # 写回临时目录
        payload["comment_snapshot"] = snap
        payload["analyzed_at"] = datetime.now().isoformat(timespec="seconds")
        try:
            path.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        except OSError as e:
            return note_id, SingleAnalysis(
                note_id=note_id, status="failed", error=f"写回失败 {e}", comments_used=len(comments)
            )

        return note_id, SingleAnalysis(
            note_id=note_id,
            status="present",
            snapshot=snap,
            comments_used=len(comments),
        )

    results = await asyncio.gather(*(one(p) for p in files))
    return {nid: res for nid, res in results}


# ---------------------------------------------------------------- 汇总（M3 接线）


def build_digest_from_collected(
    dataset: Any,
    analyses: Dict[str, SingleAnalysis],
    *,
    source_note: str = "",
    max_works: Optional[int] = None,
    text_limit: int = 200,
    account_name: str = "",
) -> AudienceDigest:
    """把采集结果 + 单篇分析合成为 ``AudienceDigest``（M3）。"""
    snapshots: Dict[str, Dict[str, Any]] = {}
    status: Dict[str, str] = {}
    for nid, res in (analyses or {}).items():
        status[nid] = res.status
        if res.snapshot:
            snapshots[nid] = res.snapshot

    return build_digest(
        dataset,
        snapshots=snapshots,
        snapshot_status=status,
        text_limit=text_limit,
        source_note=source_note,
        generated_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        max_works=max_works,
        account_name=account_name,
    )


__all__ = [
    "CollectOutcome",
    "CleanupResult",
    "SingleAnalysis",
    "analyze_collected",
    "analyze_single_note",
    "build_digest_from_collected",
    "cleanup_tmp_dir",
    "collect_comments",
    "new_run_id",
    "stage_comments_from_dataset",
    "tmp_dir_for",
    "TMP_ROOT",
    "REPORT_DIR",
    "DEFAULT_CONCURRENCY",
    "DEFAULT_MAX_COMMENTS_PER_NOTE",
]
