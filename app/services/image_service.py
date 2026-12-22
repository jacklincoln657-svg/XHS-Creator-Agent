"""
image_service.py
配图与文案凭证分离。

支持：
  - siliconflow：硅基流动 POST /v1/images/generations（推荐，国内便宜）
  - openai：OpenAI / 兼容中转（dall-e-3 等）
"""

from __future__ import annotations

import base64
import time
from pathlib import Path

import httpx
from openai import AsyncOpenAI

from app.core.config import settings
from app.models.schemas import ContentItem, TopicItem


def _build_image_prompt(topic: TopicItem, content: ContentItem) -> str:
    prompt = (
        f"Create a high-quality, vibrant social media image for Xiaohongshu (Little Red Book). "
        f"Topic: {topic.title}. "
        f"Visual concept: {content.image_suggestion}. "
        f"Style: warm, lifestyle, authentic, bright colors, suitable for a Chinese female audience aged 18-28. "
        f"No text overlay. Square composition 1:1."
    )
    try:
        from app.services.debug_artifacts import get_run_id, save_stage

        save_stage(
            "04_image_prompt",
            {
                "topic_title": topic.title,
                "image_suggestion": content.image_suggestion,
                "prompt": prompt,
                "model_hint": "see IMAGE_MODEL in .env",
            },
            run_id=get_run_id(),
        )
    except Exception:
        pass
    return prompt


def _require_image_key() -> str:
    api_key = (settings.image_api_key or "").strip()
    if not api_key:
        raise RuntimeError(
            "未配置 IMAGE_API_KEY。请在 .env 填写硅基流动（或其它图像服务）的 API Key。"
        )
    return api_key


async def _download_bytes(url: str) -> bytes:
    async with httpx.AsyncClient(timeout=120) as http:
        resp = await http.get(url)
        resp.raise_for_status()
        return resp.content


async def _generate_siliconflow(prompt: str, image_count: int) -> list[bytes]:
    """
    硅基流动图片生成。
    文档: https://docs.siliconflow.cn/cn/api-reference/images/images-generations
    注意字段是 image_size（不是 size）；返回多为 URL，需立刻下载。
    """
    api_key = _require_image_key()
    base = (settings.image_base_url or "https://api.siliconflow.cn/v1").rstrip("/")
    url = f"{base}/images/generations"
    model = settings.image_model
    size = settings.image_size
    batch = max(1, min(int(image_count), 4))

    payload = {
        "model": model,
        "prompt": prompt,
        "image_size": size,
        "batch_size": batch,
    }

    async with httpx.AsyncClient(timeout=180) as http:
        resp = await http.post(
            url,
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            json=payload,
        )
        if resp.status_code >= 400:
            raise RuntimeError(
                f"硅基流动生图失败 HTTP {resp.status_code}: {resp.text[:500]}"
            )
        data = resp.json()

    images = data.get("images") or data.get("data") or []
    if not images:
        raise RuntimeError(f"硅基流动返回无图片: {data}")

    out: list[bytes] = []
    for item in images:
        if isinstance(item, dict):
            if item.get("b64_json"):
                out.append(base64.b64decode(item["b64_json"]))
            elif item.get("url"):
                out.append(await _download_bytes(item["url"]))
            else:
                raise ValueError(f"无法解析图片项: {item}")
        else:
            raise ValueError(f"无法解析图片项: {item}")
    return out


async def _generate_openai(prompt: str, image_count: int) -> list[bytes]:
    api_key = _require_image_key()
    client = AsyncOpenAI(
        api_key=api_key,
        base_url=(settings.image_base_url or "").strip() or None,
    )
    model = settings.image_model
    size = settings.image_size
    count = max(1, min(int(image_count), 4))
    out: list[bytes] = []

    for _ in range(count):
        kwargs = {"model": model, "prompt": prompt, "size": size, "n": 1}
        if model.startswith("dall-e"):
            kwargs["response_format"] = "b64_json"
        response = await client.images.generate(**kwargs)
        image_data = response.data[0]
        if image_data.b64_json:
            out.append(base64.b64decode(image_data.b64_json))
        elif image_data.url:
            out.append(await _download_bytes(image_data.url))
        else:
            raise ValueError("图片数据为空")
    return out


async def generate_images(
    topic: TopicItem,
    content: ContentItem,
    image_count: int = 1,
) -> list[str]:
    prompt = _build_image_prompt(topic, content)
    provider = (settings.image_provider or "siliconflow").strip().lower()

    if provider in ("siliconflow", "sf", "silicon"):
        blobs = await _generate_siliconflow(prompt, image_count)
    elif provider in ("openai", "oai"):
        blobs = await _generate_openai(prompt, image_count)
    else:
        raise RuntimeError(
            f"未知 IMAGE_PROVIDER={provider!r}，请使用 siliconflow 或 openai"
        )

    output_dir = Path(settings.image_output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    ts = int(time.time())
    saved: list[str] = []
    for idx, img_bytes in enumerate(blobs):
        file_path = output_dir / f"{ts}_{idx}.png"
        file_path.write_bytes(img_bytes)
        saved.append(str(file_path.resolve()))
    return saved
