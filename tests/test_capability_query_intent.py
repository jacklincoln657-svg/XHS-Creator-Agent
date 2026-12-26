"""能力咨询意图：独立识别 + 能力介绍分支约束（不依赖 LLM）。

背景（2026-11-27）：
用户问「你会做什么」时，回复退化成近似的固定话术（三件事 + 要一个题材），
且不同问法产出几乎相同的内容。本测试锁定：
1. 能力咨询**问法覆盖**（多问法都能识别）；
2. 能力咨询**不会**误吞带题材的真实请求；
3. Prompt 里**确实**有独立的能力介绍分支、能力清单、测试入口、边界声明；
4. Prompt 里**确实**没有「丢个题材过来」这类固定收尾（能力分支内）。
"""

from pathlib import Path

from app.services.intent_analyzer import (
    _looks_like_capability_query,
    _looks_like_meta_intent,
    compose_intent_query,
)

PROMPT_PATH = Path("app/prompts/intent_analysis_prompt.txt")


# ── 1. 问法覆盖 ─────────────────────────────────────────────────────────


def test_capability_query_covers_common_phrasings():
    """各类「问能力」问法都要被识别为能力咨询。"""
    cases = [
        "你会做什么？",
        "你能做什么？",
        "你能做到什么事情？",
        "你能做到什么？",
        "你可以做什么？",
        "你有哪些功能？",
        "你有什么功能？",
        "你有啥功能",
        "你有哪些能力？",
        "你有什么能力？",
        "我可以用你做什么？",
        "我能用你做什么？",
        "我能用你做啥",
        "你能帮我做什么？",
        "你的能力是什么？",
        "你都能做什么？",
        "你都有哪些本事？",
        "有什么功能",
        "能帮我做到什么",
    ]
    missing = [q for q in cases if not _looks_like_capability_query(q)]
    assert not missing, f"未被识别为能力咨询: {missing}"


def test_capability_query_is_case_and_space_insensitive():
    assert _looks_like_capability_query("你会做什么")
    assert _looks_like_capability_query("  你能做什么？  ")
    assert _looks_like_capability_query("你能做什么啊？")


# ── 2. 不误吞真实创作请求 ───────────────────────────────────────────────


def test_capability_query_does_not_swallow_real_topic_requests():
    """带题材的真实请求**不能**被判成能力咨询 —— 否则会吞掉用户的活。"""
    cases = [
        "我想写《小王子》，你能帮我梳理一下吗？",
        "你会做什么？我想写一篇关于职场吐槽的笔记",
        "帮我研究一下读者对《小王子》狐狸这个角色有哪些不同解读",
        "狐狸是不是第三者？帮我找出支持和反对这两种解读的材料依据",
        "我想写一篇关于《小王子》的笔记，但还没想好角度，你先帮我梳理。",
    ]
    wrongly = [q for q in cases if _looks_like_capability_query(q)]
    assert not wrongly, f"被误判为能力咨询: {wrongly}"


def test_capability_query_requires_short_query():
    """超长输入不判能力咨询（长句多半是带题材的真实请求）。"""
    long_q = "你能做什么" + "，另外我还想写" + "关于职场吐槽的笔记" * 4
    assert len(long_q) > 40
    assert not _looks_like_capability_query(long_q)


def test_empty_query_is_not_capability():
    assert not _looks_like_capability_query("")
    assert not _looks_like_capability_query("   ")


# ── 3. 与旧 meta 判定的关系（不破坏旧行为） ────────────────────────────


def test_meta_intent_still_covers_identity_questions():
    """旧 `_META_INTENT_MARKERS` 必须仍然覆盖「你是谁 / 怎么用」。"""
    assert _looks_like_meta_intent("你是谁")
    assert _looks_like_meta_intent("怎么用")
    assert _looks_like_meta_intent("介绍一下你")
    # 能力问法也是 meta（超集关系）
    assert _looks_like_meta_intent("你会做什么")
    assert _looks_like_meta_intent("我可以用你做什么")


def test_compose_intent_query_unchanged_for_capability_plus_topic():
    """旧 API 行为：元问题 + 题材补充 → 只保留补充。"""
    assert compose_intent_query("你能做什么", "我想做些动漫题材的内容") == (
        "我想做些动漫题材的内容"
    )
    # 普通问题 + 补充 → 拼接
    out = compose_intent_query("帮我研究一下这个作品", "作品是《萨宁》")
    assert "帮我研究一下这个作品" in out
    assert "《萨宁》" in out


# ── 4. Prompt 静态约束 ─────────────────────────────────────────────────


def _prompt() -> str:
    return PROMPT_PATH.read_text(encoding="utf-8")


def test_prompt_has_capability_branch():
    text = _prompt()
    assert "能力咨询分支" in text
    assert "{capability_hint}" in text


def test_prompt_lists_all_five_capabilities():
    """五类能力必须在 Prompt 里写明（否则模型会自行扩展/漏掉）。"""
    text = _prompt()
    for kw in [
        "创作想法梳理",
        "小红书内容研究",
        "研究发现整理",
        "创作材料选择",
        "文章生成与审稿",
    ]:
        assert kw in text, f"能力清单缺: {kw}"


def test_prompt_has_test_entry_examples():
    """必须给出可复制的测试入口（每条含「输入 + 预期看到什么」）。"""
    text = _prompt()
    assert "试试创作想法梳理" in text
    assert "试试真实内容研究" in text
    assert "试试争议证据分析" in text
    assert "试试研究成果交接" in text
    # 入口要给的是**可直接照着说**的具体句子
    assert "我想写一篇关于《小王子》的笔记" in text
    assert "狐狸是不是第三者" in text


def test_prompt_declares_capability_boundaries():
    """两条边界必须说清（评论是子集 / 修改轮次有限且不保证零事实错误）。"""
    text = _prompt()
    assert "本轮实际采集到的子集" in text
    assert "有限轮次" in text
    assert "不保证" in text


def test_prompt_forbids_fixed_topic_closing():
    """能力分支禁止「丢个题材过来」式收尾。"""
    text = _prompt()
    assert "禁止用「给我一个题材" in text
    assert "丢个题目过来」作为收尾或唯一出口" in text


def test_prompt_forbids_fabricating_capabilities():
    """禁止编造清单外的能力。"""
    text = _prompt()
    assert "禁止编造清单里没有的能力" in text


def test_prompt_capability_query_must_not_gather():
    """能力咨询轮不得触发采集 / Handoff / Writer。"""
    text = _prompt()
    assert "不启动采集 / 不建 Handoff / 不调 Writer" in text


def test_prompt_keeps_existing_guardrails():
    """既有静态约束不能被改坏（回归保护）。"""
    text = _prompt()
    assert "创作帮手" in text
    assert "你能做什么" in text
    assert "不要自称「意图分析」" in text
    assert "不要把产品说成「选题简报/搜什么词」" in text


def test_prompt_old_meta_rule_removed():
    """旧的一行式能力规则必须被**替换**掉（否则模型仍走旧路径）。"""
    text = _prompt()
    old_rule = "问「你能做什么/你是谁/怎么用」：一两句说清"
    assert old_rule not in text, "旧的一行式能力规则仍在 Prompt 里"


def test_prompt_does_not_serialize_capability_query_as_task_goal():
    """能力咨询不能被写成 task_goal。"""
    text = _prompt()
    assert "绝不能**把「了解助手能力」写成 task_goal" in text


if __name__ == "__main__":
    test_capability_query_covers_common_phrasings()
    test_capability_query_is_case_and_space_insensitive()
    test_capability_query_does_not_swallow_real_topic_requests()
    test_capability_query_requires_short_query()
    test_empty_query_is_not_capability()
    test_meta_intent_still_covers_identity_questions()
    test_compose_intent_query_unchanged_for_capability_plus_topic()
    test_prompt_has_capability_branch()
    test_prompt_lists_all_five_capabilities()
    test_prompt_has_test_entry_examples()
    test_prompt_declares_capability_boundaries()
    test_prompt_forbids_fixed_topic_closing()
    test_prompt_forbids_fabricating_capabilities()
    test_prompt_capability_query_must_not_gather()
    test_prompt_keeps_existing_guardrails()
    test_prompt_old_meta_rule_removed()
    test_prompt_does_not_serialize_capability_query_as_task_goal()
    print("all capability query tests passed")
