"""
通过 OpenCLI 将完整成品写入小红书创作中心草稿箱。

自动正式发布（xiaohongshu-mcp publish_content）当前不稳定时，用草稿作为交付形态：
保证 title/content/images/topics 与 prepare 组装结果一致，不做二次缩短。
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import List

from app.models.schemas import SendPublishResponse, XHSMCPToolArgs
from app.services.research.adapters.opencli_adapter import _resolve_opencli_cmd


def _ensure_jpeg_under(path: Path, max_kb: int = 900) -> Path:
    """过大 PNG 会导致 OpenCLI bridge 失败；压成 jpg 再上传。"""
    try:
        size_kb = path.stat().st_size / 1024
        if size_kb <= max_kb and path.suffix.lower() in {".jpg", ".jpeg", ".webp"}:
            return path
        from PIL import Image

        out_dir = Path("data/output/images_pub")
        out_dir.mkdir(parents=True, exist_ok=True)
        out = out_dir / f"{path.stem}_draft.jpg"
        im = Image.open(path).convert("RGB")
        im.thumbnail((1280, 1280))
        quality = 85
        im.save(out, quality=quality, optimize=True)
        while out.stat().st_size / 1024 > max_kb and quality > 50:
            quality -= 10
            im.save(out, quality=quality, optimize=True)
        return out
    except Exception as e:
        print(f"[draft] compress skip ({e}), use original: {path}")
        return path


async def save_draft_via_opencli(args: XHSMCPToolArgs) -> SendPublishResponse:
    """
    调用：opencli xiaohongshu publish <content> --title ... --images ... --topics ... --draft true
    使用完整 content（body+cta 已在 prepare 组装），不截断正文。
    """
    title = (args.title or "").strip()[:20]
    content = (args.content or "").strip()
    if not title or not content:
        return SendPublishResponse(
            success=False,
            message="草稿缺少标题或正文",
            mode="opencli-draft",
        )
    if not args.images:
        return SendPublishResponse(
            success=False,
            message="草稿至少需要 1 张图片",
            mode="opencli-draft",
        )

    resolved_images: List[str] = []
    for raw in args.images:
        p = Path(raw)
        if not p.is_file():
            return SendPublishResponse(
                success=False,
                message=f"图片不存在: {raw}",
                mode="opencli-draft",
            )
        resolved_images.append(str(_ensure_jpeg_under(p).resolve()))

    topics = ",".join(t.lstrip("#").strip() for t in (args.tags or []) if t and t.strip())
    cmd_prefix = _resolve_opencli_cmd()
    cmd: List[str] = [
        *cmd_prefix,
        "xiaohongshu",
        "publish",
        content,
        "--title",
        title,
        "--images",
        ",".join(resolved_images),
    ]
    if topics:
        cmd.extend(["--topics", topics])
    cmd.extend(["--draft", "true", "--window", "foreground", "-f", "json"])

    try:
        from app.services.debug_artifacts import get_run_id, save_stage

        rid = get_run_id()
        save_stage(
            "05_draft_request",
            {
                "title": title,
                "content": content,
                "content_chars": len(content),
                "images": resolved_images,
                "topics": topics,
                "cmd_preview": [
                    c if i < 4 or not (isinstance(c, str) and len(c) > 80) else c[:80] + "…"
                    for i, c in enumerate(cmd)
                ],
            },
            run_id=rid,
        )
    except Exception:
        rid = None

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=180)
    except asyncio.TimeoutError:
        proc.kill()
        return SendPublishResponse(
            success=False,
            message="OpenCLI 存草稿超时（180s）",
            mode="opencli-draft",
        )

    text = (stdout or b"").decode("utf-8", errors="replace").strip()
    err_text = (stderr or b"").decode("utf-8", errors="replace").strip()
    payload = None
    if text:
        try:
            payload = json.loads(text)
        except json.JSONDecodeError:
            lines = [ln for ln in text.splitlines() if ln.strip().startswith(("{", "["))]
            if lines:
                try:
                    payload = json.loads(lines[-1])
                except json.JSONDecodeError:
                    payload = None

    ok = False
    message = err_text or text or "无输出"
    data = None
    if isinstance(payload, dict):
        if payload.get("ok") is False:
            err = payload.get("error") or {}
            message = (
                err.get("message")
                if isinstance(err, dict)
                else str(err)
            ) or message
            ok = False
        else:
            data = payload.get("data", payload)
            raw = json.dumps(data, ensure_ascii=False)
            ok = ("暂存成功" in raw) or ("保存成功" in raw) or (payload.get("ok") is True)
            message = raw if isinstance(data, (list, dict)) else str(data)
    elif proc.returncode == 0 and ("暂存成功" in text or "保存成功" in text):
        ok = True
        message = text[:500]

    try:
        from app.services.debug_artifacts import get_run_id, save_stage

        save_stage(
            "06_draft_response",
            {
                "success": ok,
                "message": message,
                "returncode": proc.returncode,
                "stdout": text[:2000],
                "stderr": err_text[:800],
                "payload": payload,
            },
            run_id=rid or get_run_id(),
        )
    except Exception:
        pass

    return SendPublishResponse(
        success=ok,
        message=message if ok else f"存草稿失败: {message}",
        mode="opencli-draft",
        data=data if isinstance(data, dict) else {"raw": data},
    )
