"""Step2 已回退：Critic 仍不得被污染；Writer/材料不得再带 Step2 专属口径。"""

from pathlib import Path

PROMPTS = Path("app/prompts")


def _read(name: str) -> str:
    p = PROMPTS / name
    return p.read_text(encoding="utf-8") if p.exists() else ""


def test_critic_prompts_not_renamed_or_added():
    """不得新增 Critic / Revision Prompt 的 s2 变体文件。"""
    names = {p.name for p in PROMPTS.glob("*.txt")}
    assert not any("critic" in n.lower() and "s2" in n.lower() for n in names)
    assert not any("revision" in n.lower() and "s2" in n.lower() for n in names)


def test_step2_did_not_touch_critic_source():
    """Critic / Revision 相关源码不得出现 Step2 Writer 专属关键词。"""
    step2_markers = (
        "写之前，先过这四个判断",
        "上限，不是配额",
        "读者适配",
        "数字断言",
        "动机断言",
        "但允许自然的归属表达",
    )
    targets = [
        "app/services/critic_service.py",
        "app/services/revision_service.py",
        "app/services/direct/critic_service.py",
        "app/services/direct_revision_service.py",
    ]
    for rel in targets:
        p = Path(rel)
        if not p.exists():
            continue
        src = p.read_text(encoding="utf-8")
        for marker in step2_markers:
            assert marker not in src, f"{rel} 混入了第 2 步的 Writer 约束：{marker}"


def test_critic_prompt_untouched_by_meta_term_policy():
    """Critic Prompt 不得被 Step2「第三方笔记」口径改动污染。"""
    critic_files = list(PROMPTS.glob("*critic*.txt")) + list(
        PROMPTS.glob("*review*.txt")
    )
    for p in critic_files:
        text = p.read_text(encoding="utf-8")
        assert "但允许自然的归属表达" not in text, f"{p.name} 被第 2 步越界修改"


def test_step2_writer_and_material_rolled_back():
    """回退后：Writer / 材料块不得再含 Step2 专属口径。"""
    writer = _read("content_generation_prompt.txt")
    assert "写之前，先过这四个判断" not in writer
    blocks = Path("app/services/material_blocks.py").read_text(encoding="utf-8")
    assert "默认直接表达" not in blocks
    assert "第三方笔记" in blocks
