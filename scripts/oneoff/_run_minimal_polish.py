from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from langchain_core.messages import HumanMessage
from langchain_openai import ChatOpenAI

from app.core.config import settings

ROOT = Path(__file__).resolve().parents[2]
base = ROOT / "data/debug/baseline/stage2_content_react_20261110"
orig = json.loads((base / "gpt_env_sim_deepseek/writer_original.json").read_text(encoding="utf-8"))
gpt_ref = json.loads(
    (base / "gpt_env_sim_deepseek/gpt_online_reference.json").read_text(encoding="utf-8")
)
prev_reasoner = json.loads(
    (base / "gpt_env_sim_deepseek_reasoner/sim_reasoner_output.json").read_text(
        encoding="utf-8"
    )
)

title = orig["title"]
body = orig["body"]

user_msg = (
    "请以下面的文章为基础对此进行润色，你可以从文章的标题以及内容理解这个文章，然后由此优化。\n\n"
    f"标题：{title}\n\n"
    f"正文：\n{body}"
)

model_id = "deepseek-reasoner"
llm_kwargs = {"model": model_id, "api_key": settings.openai_api_key}
if settings.openai_base_url:
    llm_kwargs["base_url"] = settings.openai_base_url
llm = ChatOpenAI(**llm_kwargs)

t0 = datetime.now()
resp = llm.invoke([HumanMessage(content=user_msg)])
elapsed = int((datetime.now() - t0).total_seconds() * 1000)
out_body = (resp.content or "").strip()
rm = getattr(resp, "response_metadata", None) or {}

out_dir = base / "gpt_env_sim_minimal_prompt_reasoner"
out_dir.mkdir(parents=True, exist_ok=True)
meta = {
    "saved_at": datetime.now().isoformat(timespec="seconds"),
    "model_requested": model_id,
    "model_name_meta": rm.get("model_name"),
    "elapsed_ms": elapsed,
    "prompt_one_liner": "请以下面的文章为基础对此进行润色，你可以从文章的标题以及内容理解这个文章，然后由此优化。",
    "chars": len(out_body),
}
(out_dir / "00_meta.json").write_text(
    json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8"
)
(out_dir / "output.json").write_text(
    json.dumps({"title": title, "body": out_body}, ensure_ascii=False, indent=2),
    encoding="utf-8",
)
(out_dir / "prompt_used.txt").write_text(user_msg, encoding="utf-8")

md = f"""# 极简润色提示 · deepseek-reasoner

## 提示词
请以下面的文章为基础对此进行润色，你可以从文章的标题以及内容理解这个文章，然后由此优化。

（后接标题+正文）

- 模型请求：`{model_id}` · meta：`{rm.get("model_name")}` · {elapsed} ms

## 原稿

{body}

## 极简提示成稿

{out_body}

## 上一轮（长笔法提示 + reasoner）

{prev_reasoner.get("body")}

## 在线GPT参照

{gpt_ref.get("body")}
"""
(out_dir / "00_COMPARE.md").write_text(md, encoding="utf-8")
desk = Path(r"d:\360MoveData\Users\东北老汉\Desktop")
(desk / "kano_minimal_prompt_reasoner_COMPARE.md").write_text(md, encoding="utf-8")
(desk / "kano_minimal_prompt_reasoner_body.txt").write_text(out_body, encoding="utf-8")
print("OK", elapsed, len(out_body), rm.get("model_name"))
print(out_body)
