"""正文 Prompt 含素材依据约束（不调用 LLM）。"""

from pathlib import Path


def test_content_prompt_has_evidence_constraints():
    """身份向改写后，旧小标题「内容依据」已并入线索用法/事实边界。

    本断言钉住当前契约，不要求恢复旧字面量；也不在本轮改 Writer Prompt。
    若产品仍要「素材 ID / 研究报告」字面条款，列为后续独立项。
    """
    text = Path("app/prompts/content_generation_prompt.txt").read_text(encoding="utf-8")
    assert "线索用法" in text
    assert "事实边界" in text
    assert "根据评论区反馈" in text
    assert "大家都说" in text
    assert "线索没有的" in text or "别编" in text
    assert "我觉得" in text or "按我的经验" in text
    assert "可直接发布" in text or "可发布" in text
