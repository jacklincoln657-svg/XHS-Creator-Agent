"""
分环节落盘调试产物，用于定位：
  - 文案问题出在 LLM 生成 / 后处理拼接 / 填入编辑器哪一步
  - 发布失败出在入参、登录态还是平台回执

产物目录：data/debug/runs/<run_id>/
"""

from __future__ import annotations

import json
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

ARTIFACT_ROOT = Path("data/debug/runs")

# 进程内当前 run（auto / agent / publish 串联时复用）
_current_run_id: Optional[str] = None


def new_run_id(prefix: str = "run") -> str:
    global _current_run_id
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    _current_run_id = f"{prefix}_{ts}_{uuid.uuid4().hex[:6]}"
    return _current_run_id


def get_run_id() -> str:
    global _current_run_id
    if not _current_run_id:
        return new_run_id()
    return _current_run_id


def run_dir(run_id: Optional[str] = None) -> Path:
    rid = run_id or get_run_id()
    d = ARTIFACT_ROOT / rid
    d.mkdir(parents=True, exist_ok=True)
    return d


def _jsonable(obj: Any) -> Any:
    if obj is None or isinstance(obj, (str, int, float, bool)):
        return obj
    if isinstance(obj, Path):
        return str(obj)
    if isinstance(obj, dict):
        return {str(k): _jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_jsonable(x) for x in obj]
    if hasattr(obj, "model_dump"):
        return obj.model_dump()
    if hasattr(obj, "dict"):
        return obj.dict()
    return str(obj)


def save_stage(stage: str, payload: Any, *, run_id: Optional[str] = None) -> Path:
    """
    保存某一环节快照。stage 建议用数字前缀，例如：
      01_agent_generated
      02_prepare_input_content
      03_prepare_assembled_payload
      04_image_prompt
      05_publish_request
      06_publish_response
      07_publish_precheck
    """
    rid = run_id or get_run_id()
    path = run_dir(rid) / f"{stage}.json"
    envelope = {
        "run_id": rid,
        "stage": stage,
        "saved_at": datetime.now().isoformat(timespec="seconds"),
        "unix_ms": int(time.time() * 1000),
        "data": _jsonable(payload),
    }
    path.write_text(json.dumps(envelope, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[debug-artifact] {path}")
    return path


def write_text_compare(
    *,
    source_title: str,
    source_body: str,
    assembled_title: str,
    assembled_body: str,
    editor_title: Optional[str] = None,
    editor_body: Optional[str] = None,
    notes: Optional[list[str]] = None,
    run_id: Optional[str] = None,
) -> Path:
    """把「模型输出 / 组装后 / 编辑器所见」并排写入，方便肉眼 diff。"""
    rid = run_id or get_run_id()
    path = run_dir(rid) / "TEXT_PIPELINE_COMPARE.md"
    lines = [
        f"# 文案链路对比 · {rid}",
        "",
        f"保存时间：{datetime.now().isoformat(timespec='seconds')}",
        "",
        "## A. 模型生成（agent/content 原始字段）",
        "",
        f"**title** ({len(source_title)} 字)",
        "```",
        source_title,
        "```",
        "",
        f"**body+相关** ({len(source_body)} 字)",
        "```",
        source_body,
        "```",
        "",
        "## B. 组装后准备填入发布（title[:20] / body+\\\\n\\\\n+cta 等）",
        "",
        f"**title** ({len(assembled_title)} 字)",
        "```",
        assembled_title,
        "```",
        "",
        f"**content** ({len(assembled_body)} 字)",
        "```",
        assembled_body,
        "```",
        "",
    ]
    if assembled_title != source_title[:20] and assembled_title != source_title:
        lines += ["> 注意：组装标题与原始标题不一致（可能截断或改写）。", ""]
    if source_title and assembled_title == source_title[:20] and len(source_title) > 20:
        lines += [f"> 标题被截断到 20 字：原文 {len(source_title)} → 组装 {len(assembled_title)}", ""]

    if editor_title is not None or editor_body is not None:
        lines += [
            "## C. 最终进入编辑器（人工粘贴 / OpenCLI 填入 / 截图转录）",
            "",
            f"**title** ({len(editor_title or '')} 字)",
            "```",
            editor_title or "",
            "```",
            "",
            f"**body** ({len(editor_body or '')} 字)",
            "```",
            editor_body or "",
            "```",
            "",
        ]
        if editor_title is not None and editor_title != assembled_title:
            lines += ["> 编辑器标题 ≠ 组装标题 → 问题在填页/二次改写，不在 LLM。", ""]
        if editor_body is not None and editor_body.strip() != assembled_body.strip():
            lines += ["> 编辑器正文 ≠ 组装正文 → 问题在填页/二次改写，不在 LLM。", ""]
        if (
            editor_title == assembled_title
            and (editor_body or "").strip() == assembled_body.strip()
        ):
            lines += ["> 编辑器与组装一致 → 不通顺来自生成或组装规则，不是填页。", ""]

    if notes:
        lines += ["## 备注", ""]
        lines += [f"- {n}" for n in notes]
        lines += [""]

    path.write_text("\n".join(lines), encoding="utf-8")
    print(f"[debug-artifact] {path}")
    return path
