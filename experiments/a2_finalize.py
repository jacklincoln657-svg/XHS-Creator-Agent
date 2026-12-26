"""以第四轮的 19 个议题为基准，补齐契约字段并局部修正越界描述。

只读原文件：读取 a2.json（第四轮）与 a2_round5.json（第五轮），
写出 a2_round4_final.json，**不覆盖**任何已有结果。

用法：
    .venv\\Scripts\\python.exe experiments\\a2_finalize.py
"""

from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "data" / "raw" / "a2_smoke"

#: 第四轮中确实越界的 description 局部修正（只改表达，不改议题取舍）。
#: 判据：原文直接断言用户内心状态；改为「评论自述 / 有人表示」的讨论层表述。
DESCRIPTION_PATCHES: dict[str, str] = {
    "低谷对心气的消磨与躺平保命": (
        "评论描述持续受挫后失去兴趣、表达欲与行动动力，"
        "也有人表示不敢试错、只想躺平保命，另有评论怀念从前的心气。"
    ),
    "待业毕业生的求职焦虑与自我否定": (
        "毕业后数月甚至一年待业、投简历无回音，并因身边人上岸而焦虑，"
        "评论中出现想哭、自我否定与害怕面试的表达。"
    ),
    "育儿与母职中的两难": (
        "评论自述因孩子无人依靠而无法离开、看宝宝时看不到未来、一边崩溃一边自愈，"
        "也有人正面临失去胎儿的痛苦。"
    ),
}


def load(name: str) -> dict:
    return json.loads((OUT / name).read_text(encoding="utf-8"))


def main() -> None:
    base, r5 = load("a2.json"), load("a2_round5.json")

    # 契约字段：复用第五轮已通过检查的内容。
    # ⚠️ 这两段是在第五轮（14 个议题）下生成的，复用到第四轮前需确认仍然成立。
    final = {
        "summary": r5["summary"],
        "limitations": r5["limitations"],
        **base,
    }

    patched = 0
    for t in final["topics"]:
        if t["name"] in DESCRIPTION_PATCHES:
            t["description"] = DESCRIPTION_PATCHES[t["name"]]
            patched += 1

    (OUT / "a2_round4_final.json").write_text(
        json.dumps(final, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    # 验证：除 description 外，其余内容必须与第四轮完全一致。
    assert len(final["topics"]) == len(base["topics"]), "议题数变化"
    for a, b in zip(final["topics"], base["topics"]):
        for key in ("name", "merged_from", "evidence_refs", "counter_evidence_refs",
                    "by_source", "interpretation", "relevance"):
            assert a[key] == b[key], f"{b['name']} 的 {key} 发生变化"
    for key in ("overview", "controversy_axes", "discussion_patterns", "notable_phenomena"):
        assert final[key] == base[key], f"{key} 发生变化"

    print(f"议题 {len(final['topics'])} 条，修正 description {patched} 条")
    print(f"summary ({len(final['summary'])} 字)：{final['summary']}")
    print(f"limitations ({len(final['limitations'])} 字)：{final['limitations']}")
    print("其余字段与第四轮一致 ✓")


if __name__ == "__main__":
    main()
