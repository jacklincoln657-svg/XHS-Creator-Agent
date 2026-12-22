# -*- coding: utf-8 -*-
"""P1-1B：Direct 研究链 Debug Sidecar（验收观测，非业务契约）。

设计边界
--------
- 独立 JSON 旁路落盘；**不**把 ExternalFactBlock / research_meta 注入
  WritingAmmo / Strategy / Writer 的模型输入。
- 观测失败不得改变 Direct 业务结果；仅记入 sidecar.observation_errors，
  **不得**写入 WritingAmmoPack.degraded 或其它进入模型上下文的字段。
- 不修改预算、Prompt、Schema、to_dict 业务语义。

用法
----
在 Direct 写稿入口构造 ``DirectResearchSidecar``，经
``external_research_kwargs["_p1_research_sidecar"]`` 传入
``_attach_external_reference``（该键会被 pop，不会进入 LLM/工具）。
策略与 Writer 阶段由 Direct 编排调用 ``record_strategy`` / ``record_writer``，
最后 ``flush()``。
"""

from __future__ import annotations

import hashlib
import json
import re
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from app.services.debug_artifacts import ARTIFACT_ROOT, run_dir

SIDECAR_SCHEMA = "direct_research_sidecar_v1"
SIDECAR_KWARG = "_p1_research_sidecar"
SIDECAR_FILENAME = "01c_p1_research_sidecar.json"

_SENSITIVE_KEY_RE = re.compile(
    r"(?i)(authorization|cookie|token|api[_-]?key|access[_-]?token|password|secret|passwd)"
)
# URL query 中明确敏感的参数名（仅替换对应 value，保留其余 query）
_SENSITIVE_QUERY_KEYS = frozenset(
    {
        "api_key",
        "apikey",
        "access_token",
        "access-token",
        "token",
        "auth",
        "authorization",
        "password",
        "passwd",
        "secret",
        "key",
        "client_secret",
        "refresh_token",
    }
)
# 字符串值中可识别的 Bearer / API Key 形态（不扫普通研究文本）
_BEARER_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._\-+=/]{8,}")
# 值遇 & / # / 空白 / 引号即停，避免吞掉 URL 后续 query
_API_KEY_ASSIGN_RE = re.compile(
    r"(?i)\b(api[_-]?key|access[_-]?token)\s*([:=])\s*[^\s\"'&#]{8,}"
)
_TVLY_KEY_RE = re.compile(r"\btvly-[A-Za-z0-9_\-]{8,}\b")
_SK_KEY_RE = re.compile(r"\bsk-[A-Za-z0-9_\-]{16,}\b")
_URL_IN_TEXT_RE = re.compile(r"https?://[^\s\"'<>]+", re.IGNORECASE)


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _sha256_text(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def _redact_url(url: str) -> str:
    """脱敏 URL query 中明确敏感参数的值；路径与非敏感 query 保持完整。"""
    from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

    try:
        parts = urlsplit(url)
    except Exception:
        return url
    if not parts.query:
        return url
    pairs = parse_qsl(parts.query, keep_blank_values=True)
    changed = False
    out_pairs = []
    for k, v in pairs:
        if str(k).lower() in _SENSITIVE_QUERY_KEYS and v:
            out_pairs.append((k, "***REDACTED***"))
            changed = True
        else:
            out_pairs.append((k, v))
    if not changed:
        return url
    return urlunsplit(
        (parts.scheme, parts.netloc, parts.path, urlencode(out_pairs), parts.fragment)
    )


def _redact_string(text: str) -> str:
    if not text or not isinstance(text, str):
        return text
    s = _URL_IN_TEXT_RE.sub(lambda m: _redact_url(m.group(0)), text)
    s = _BEARER_RE.sub("Bearer ***REDACTED***", s)
    s = _API_KEY_ASSIGN_RE.sub(r"\1\2***REDACTED***", s)
    s = _TVLY_KEY_RE.sub("tvly-***REDACTED***", s)
    s = _SK_KEY_RE.sub("sk-***REDACTED***", s)
    return s


def _redact(obj: Any) -> Any:
    if isinstance(obj, dict):
        out: Dict[str, Any] = {}
        for k, v in obj.items():
            if _SENSITIVE_KEY_RE.search(str(k)):
                out[k] = "***REDACTED***"
            else:
                out[k] = _redact(v)
        return out
    if isinstance(obj, list):
        return [_redact(x) for x in obj]
    if isinstance(obj, str):
        return _redact_string(obj)
    return obj


def _safe_model_dump(obj: Any) -> Any:
    if obj is None:
        return None
    try:
        if hasattr(obj, "model_dump"):
            return _redact(obj.model_dump(mode="json"))
    except Exception as e:
        return {"_dump_error": f"{type(e).__name__}:{e}"}
    if isinstance(obj, dict):
        return _redact(obj)
    return {"_repr": _redact(str(obj)[:2000])}


class DirectResearchSidecar:
    """单次 Direct run 的旁路观测收集器。"""

    def __init__(
        self,
        *,
        writer_run_id: str,
        task_id: str = "",
        research_run_id: str = "",
    ) -> None:
        self.writer_run_id = writer_run_id
        self.task_id = task_id
        self.research_run_id = research_run_id
        self.created_at = _utc_now()
        self.observation_errors: List[str] = []
        self.payload: Dict[str, Any] = {
            "sidecar_schema": SIDECAR_SCHEMA,
            "writer_run_id": writer_run_id,
            "task_id": task_id,
            "research_run_id": research_run_id,
            "created_at": self.created_at,
            "assessment": None,
            "external_research": None,
            "writing_ammo": None,
            "strategy": None,
            "writer": None,
            "guarantees": {
                "fact_block_not_injected_into_model_inputs": True,
                "writing_ammo_to_dict_semantics_unchanged": True,
                "note": (
                    "Sidecar is observational only; models still receive only "
                    "rendered external_reference_block / strategy constraint text."
                ),
            },
        }
        self._flushed_path: Optional[str] = None
        self._flush_done: bool = False

    def note_error(self, where: str, exc: BaseException) -> None:
        msg = f"{where}:{type(exc).__name__}:{exc}"
        self.observation_errors.append(msg)
        # 截断堆栈，避免撑爆文件
        tb = traceback.format_exc()
        self.observation_errors.append(f"{where}:traceback:{tb[-800:]}")

    def record_assessment(self, assessment: Any) -> None:
        try:
            dump = _safe_model_dump(assessment)
            self.payload["assessment"] = {
                "ok": getattr(assessment, "ok", None) if assessment is not None else None,
                "decision": getattr(assessment, "decision", None)
                if assessment is not None
                else None,
                "reason": getattr(assessment, "reason", None)
                if assessment is not None
                else None,
                "error": getattr(assessment, "error", None)
                if assessment is not None
                else None,
                "model_dump": dump,
            }
        except Exception as e:
            self.note_error("record_assessment", e)

    def record_external_research(
        self,
        *,
        branch: str,
        called_run_external_research: bool,
        reused_existing_fact_block: bool = False,
        claims_fallback_used: bool = False,
        fact_block: Any = None,
        extra: Optional[Dict[str, Any]] = None,
    ) -> None:
        try:
            block_dump = _safe_model_dump(fact_block) if fact_block is not None else None
            meta = None
            budget = None
            if isinstance(block_dump, dict):
                meta = block_dump.get("research_meta")
                budget = block_dump.get("budget_used")
            self.payload["external_research"] = {
                "branch": branch,
                "called_run_external_research": bool(called_run_external_research),
                "reused_existing_fact_block": bool(reused_existing_fact_block),
                "claims_fallback_used": bool(claims_fallback_used),
                "external_fact_block": block_dump,
                "research_meta": meta,
                "budget_used": budget,
                "extra": _redact(extra or {}),
            }
        except Exception as e:
            self.note_error("record_external_research", e)

    def record_ammo_render(
        self,
        *,
        external_reference_block: str,
        degraded: Optional[List[Any]] = None,
        fact_block_fingerprint: str = "",
    ) -> None:
        try:
            text = external_reference_block or ""
            self.payload["writing_ammo"] = {
                "external_reference_block": text,
                "external_reference_block_chars": len(text),
                "external_reference_block_sha256": _sha256_text(text),
                "degraded": list(degraded or []),
                "fact_block_fingerprint": fact_block_fingerprint or None,
                "note": (
                    "This string is what Strategy/Writer see via material merge; "
                    "not the full ExternalFactBlock."
                ),
            }
        except Exception as e:
            self.note_error("record_ammo_render", e)

    def record_strategy(
        self,
        *,
        input_snapshot: Optional[Dict[str, Any]] = None,
        strategy: Any = None,
        constraint_block: str = "",
        strategy_block_sha256: str = "",
    ) -> None:
        try:
            from app.services.internal_leak_guard import sanitize_strategy_structure

            strat_dump = _safe_model_dump(strategy) if strategy is not None else None
            raw_structure = ""
            raw_axis = ""
            if isinstance(strat_dump, dict):
                raw_structure = str(strat_dump.get("structure") or "")
                raw_axis = str(strat_dump.get("core_axis_reasoning") or "")
            elif strategy is not None:
                raw_structure = str(getattr(strategy, "structure", "") or "")
                raw_axis = str(getattr(strategy, "core_axis_reasoning", "") or "")
            sanitized = sanitize_strategy_structure(raw_structure)
            block = constraint_block or ""
            self.payload["strategy"] = {
                "input_snapshot": _redact(input_snapshot or {}),
                "strategy": strat_dump,
                "structure_raw": raw_structure,
                "structure_raw_chars": len(raw_structure),
                "structure_sanitized": sanitized,
                "structure_changed_by_sanitize": sanitized != (raw_structure or "").strip()
                and sanitized != raw_structure,
                "core_axis_reasoning_raw": raw_axis,
                "core_axis_reasoning_raw_chars": len(raw_axis),
                "constraint_block": block,
                "constraint_block_chars": len(block),
                "constraint_block_sha256": strategy_block_sha256
                or _sha256_text(block),
            }
        except Exception as e:
            self.note_error("record_strategy", e)

    def record_writer(
        self,
        *,
        writer_prompt_path: str = "",
        writer_prompt_sha256: str = "",
        writer_prompt_chars: int = 0,
        strategy_block_sha256: str = "",
        strategy_block_in_prompt: Optional[bool] = None,
        prompt_excerpt_strategy_header: str = "",
    ) -> None:
        try:
            self.payload["writer"] = {
                "writer_prompt_path": writer_prompt_path,
                "writer_prompt_sha256": writer_prompt_sha256,
                "writer_prompt_chars": writer_prompt_chars,
                "strategy_block_sha256": strategy_block_sha256,
                "strategy_block_in_prompt": strategy_block_in_prompt,
                "prompt_excerpt_strategy_header": (prompt_excerpt_strategy_header or "")[
                    :500
                ],
                "note": (
                    "Full prompt lives at writer_prompt_path; sidecar stores "
                    "path + sha256 to avoid duplicating large prompts by default."
                ),
            }
        except Exception as e:
            self.note_error("record_writer", e)

    def flush(self) -> Optional[Path]:
        """写入 ``data/debug/runs/<run_id>/01c_p1_research_sidecar.json``。

        幂等：同一实例成功 flush 后再次调用直接返回已有路径，不另写文件。
        """
        if self._flush_done and self._flushed_path:
            return Path(self._flushed_path)
        try:
            self.payload["observation_errors"] = list(self.observation_errors)
            self.payload["flushed_at"] = _utc_now()
            self.payload["ok"] = not bool(self.observation_errors)
            out_dir = run_dir(self.writer_run_id)
            path = out_dir / SIDECAR_FILENAME
            if path.exists() and not self._flush_done:
                # 同 run_id 残留旧文件时才加时间戳；本实例未 flush 过
                stamp = datetime.now().strftime("%H%M%S_%f")
                path = out_dir / f"01c_p1_research_sidecar_{stamp}.json"
            path.write_text(
                json.dumps(self.payload, ensure_ascii=False, indent=2, default=str),
                encoding="utf-8",
            )
            self._flushed_path = str(path)
            self._flush_done = True
            self.payload["sidecar_path"] = self._flushed_path
            print(f"[p1-research-sidecar] {path}")
            return path
        except Exception as e:
            self.note_error("flush", e)
            # 最后尝试写失败提示到同目录
            try:
                fail = run_dir(self.writer_run_id) / "01c_p1_research_sidecar_FAILED.txt"
                fail.write_text(
                    "\n".join(self.observation_errors[-5:]), encoding="utf-8"
                )
            except Exception:
                pass
            return None


def fingerprint_fact_block(block: Any) -> str:
    dump = _safe_model_dump(block)
    raw = json.dumps(dump, ensure_ascii=False, sort_keys=True, default=str)
    return _sha256_text(raw)


__all__ = [
    "SIDECAR_KWARG",
    "SIDECAR_SCHEMA",
    "SIDECAR_FILENAME",
    "DirectResearchSidecar",
    "fingerprint_fact_block",
]
