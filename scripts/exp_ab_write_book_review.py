"""一次性实验脚本（第二轮）：历史著作深度书评 A/B 对照。

与第一轮的唯一差别：**换用适配档案方法的选题** —— 一本具体历史著作的观点型深度书评，
而非「人物辨认」阅读技巧题。目的是检验巳柊档案的四段式（书籍定位→核心论点提炼→
问题意识展开→延伸/评价）能否真正落地。

不修改任何生产代码 / API / Prompt 模板。

输入：
  data/raw/module_b_simulated/datasets/simds_history_creator_001.json  （sim 语料：ruc猫猫 的《长城与明代朝政》书评）
  data/raw/_exp_creator_ref/profile.json                                （巳柊参考档案）
输出：
  data/raw/_exp_creator_ref2/ab_result.json / prompt_A.txt / prompt_B.txt
"""

from __future__ import annotations

import json
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from app.models.expression_strategy import ExpressionStrategy
from app.models.schemas import ContentGenerateRequest
from app.services.content_service import generate_contents, render_prompt
from app.services.direct_expression_strategy import format_strategy_constraint_block
from app.services.writing_intent import (
    format_task_context,
    merge_writing_context_blocks,
)

BASE = pathlib.Path("data/raw/_exp_creator_ref2")
SIM_DATASET = pathlib.Path(
    "data/raw/module_b_simulated/datasets/simds_history_creator_001.json"
)
PROFILE_FILE = pathlib.Path("data/raw/_exp_creator_ref/profile.json")

TOPIC = "《长城与明代朝政》：一本讲明代对蒙决策的书，值不值得读"

# ── 内容材料块：按生产 build_content_material_block 的输出格式构造 ──
# 条目全部来自 ruc猫猫《推荐给明史爱好者》原文（可核验），不引入外部新事实。
CONTENT_MATERIAL = """【内容材料（第三方笔记，未核实不得当作官方事实）】
以下是采集笔记正文里提取到的内容材料，不是官方事实，未经核实不得当作定论。用法（材料可借鉴、经历不能继承；与是否允许虚构无关）：[内容]/[观点]可消化借鉴；[第三方亲历]可作现象/做法/感受依据，禁止继承为「我试了/我做成了」；[推测]不得当定论。创作者亲历只认独立的「创作者提供的真实经历」块。成文时把信息消化进叙述；不要写「材料/笔记/第三方」等来源标签或免责声明式前缀。
  - [内容] 这本书是日本学者城地孝所著、马云超翻译的《长城与明代朝政》，属于江苏人民出版社「海外中国研究丛书」，是作者2009年博士论文的修订版。 原文「📖：《长城与明代朝政》 ✍️：【日】城地孝 著，马云超 译 🏠：江苏人民出版社·海外中国研究丛书」 原文「作为作者2009年博士论文的修订版」
  - [内容] 书名中的「长城」代指明朝对蒙关系；作者聚焦嘉靖后期到隆庆年间对蒙关系的决策过程，具体包括「收复河套之议」「嘉靖马市」「隆庆和议」。 原文「书名中的"长城" 代指明朝对蒙关系，作者聚焦嘉靖后期到隆庆年间对蒙关系的决策过程，比如"收复河套之议"、"嘉靖马市"、"隆庆和议"」
  - [内容] 作者对皇帝、内阁、六部、科道、前线官员等人对蒙决策的态度做了详细梳理分析，呈现政治发展过程，尤其是内阁的强化。 原文「对皇帝、内阁、六部、科道、前线官员等人的态度进行详细梳理分析，呈现政治发展过程，尤其是内阁的强化」
  - [内容] 书的分析框架不是「保守—改革」二元对立，而是观察对蒙决策过程中内阁中人对「内阁观」的认知差异，作者认为徐阶、李春芳到高拱、张居正对自身定位的认知存在差异，分歧与斗争是必然的。 原文「比如暂时脱离《暮日耀光》基于"保守—改革"二元对立框架的讨论，作者选择观察对蒙决策过程中，内阁中人的"内阁观"，徐阶、高拱、张居正等人觉得内阁应该承担什么角色」 原文「从徐阶、李春芳到高拱、张居正，他们对自身定位的认知存在差异，分歧、斗争是必然的」
  - [内容] 作者发现明朝决策过程中存在一种潜移默化的原则：需要达成众人意见一致的「佥同」状态，只要有异议就不能作出决定；违背这一原则的嘉靖在「大礼议」中的执拗操作，被评价为「逆天」。 原文「会发现在明朝有一种潜移默化的原则，在决策过程中，需要达成众人意见一致，即"佥同"状态，只要有异议，就不能作出决定」 原文「违背了上述原则的嘉靖在"大礼议"中的执拗操作，称为逆天一点不为过」
  - [观点] 作者认为这一「佥同」原则对理解「大礼议」和明末党争都有启发性；晚明内斗中，东林派一面批判「专」、想实现「天下之公」，一面又不得不依靠「专」的强化去消灭反对声音、通过决策，这可能是明朝乃至皇权时代面对的共同矛盾。 原文「这一点，对于理解"大礼议"、明末党争，是很有启发性的」 原文「而晚明内斗中，东林派一面批判"专"，想实现"天下之公"，一面又不得不依靠"专"的强化去消灭反对声音、通过决策。这可能是明朝乃至皇权时代面对的共同矛盾」
  - [观点] 作者认为这本书作为2009年博士论文的修订版，今天读仍觉「新」，在于脱离「保守—改革」二元对立框架、避免善恶二元论的人物评价框架，走实证讨论、具体分析；书中能看到近年日本学界关于该话题的相关成果，对国内读者比较新鲜。 原文「今天我们读这本书依旧会觉得"新"，就在于脱离"保守—改革"二元对立框架，避免善恶二元论的人物评价框架，走实证讨论，具体分析」 原文「书中能看到近年来日本学界关于这个话题的相关成果，对国内读者来说挺新鲜的」
  - [内容] 这本书的可读性较好：文字平实，涉及的关键事件与人物会做介绍；正文引用史料不算多且都有进一步解释，不用硬啃，更多原文附在注释中。 原文「文字很平实，涉及的关键事件、人物会做介绍」 原文「正文引用史料不算多，都有进一步解释，不用硬啃，更多原文附在注释中，属于比较好读的学术作品」
  - [观点] 这位作者对此书的总体评价是「没抱多大期待，结果大事很妙，终章甚至读出了醍醐灌顶的感觉」。 原文「没抱多大期待，结果大事很妙，终章甚至读出了醍醐灌顶的感觉」
  - [第三方亲历] 作者自述在读之前对这本书期待不高，读完后认为超出预期。 原文「没抱多大期待，结果大事很妙」

【受众洞察（评论区）】
（本次素材未提供评论区受众信号，请勿编造读者反馈、评论观点或共识。）
"""


def build_reference_block(profile: dict) -> str:
    """参考档案创作指导块（方法层，不含原文/具体书目/独特表达）。"""
    ts = profile.get("tone_and_style") or {}
    np_ = profile.get("narrative_patterns") or {}
    ac = profile.get("anti_copy") or {}

    def lst(v) -> str:
        if isinstance(v, list):
            return "\n".join(f"    - {x}" for x in v if str(x).strip())
        return f"    - {v}" if str(v or "").strip() else ""

    lines = [
        "【参考档案创作指导（辅助参考，非强制约束）】",
        "以下是从一位**同类领域外部创作者**（历史/文学/读书书评方向）的公开作品提炼出的创作方法论。",
        "它只提供**方法层面**的参考：如何组织论证、如何控制语气、如何展开论述。",
        "",
        "⚠️ 使用边界（务必遵守）：",
        "  1. 本块**不得覆盖**上方账号定位、写稿要求、已确认选题与表达策略块；那些优先级更高。",
        "  2. 只能借鉴**写法与组织方法**，不得模仿该创作者的具体选题、书目、结论、措辞或口头表达。",
        "  3. 不得把该创作者的身份、经历、立场写进本篇正文。",
        "  4. 若本块与上方账号定位或写作要求冲突，一律以上方为准。",
        "",
        "▸ 语气与表达特点（参考）",
    ]
    for key, label in (
        ("tone", "语气"),
        ("density", "信息密度"),
        ("emotional_pace", "情绪节奏"),
    ):
        if str(ts.get(key) or "").strip():
            lines.append(f"  - {label}：{ts[key]}")
    if ts.get("traits"):
        lines.append("  - 可辨识的表达特点：")
        lines.append(lst(ts["traits"]))
    if ts.get("taboos"):
        lines.append("  - 该创作者规避的写法：")
        lines.append(lst(ts["taboos"]))

    lines.append("")
    lines.append("▸ 叙事组织方法（参考）")
    for key, label in (
        ("organization", "常见结构"),
        ("argument_flow", "论证推进"),
        ("information_order", "信息顺序"),
    ):
        v = str(np_.get(key) or "").strip()
        if v:
            v = v[len(label) + 1:].strip() if v.startswith(label + "：") else v
            lines.append(f"  - {label}：{v}")
    if np_.get("reusable_structures"):
        lines.append("  - 可复用的结构模板：")
        lines.append(lst(np_["reusable_structures"]))

    lines.append("")
    lines.append("▸ 反仿写约束（必须遵守）")
    lines.append("  - 可借鉴：")
    lines.append(lst(ac.get("may_reuse") or []))
    lines.append("  - 不可照搬：")
    lines.append(lst(ac.get("must_not_copy") or []))

    return "\n".join(lines)


def build_strategy() -> ExpressionStrategy:
    """复用与生产同源的表达策略决策（LLM 一次，A/B 共用同一份结果）。

    ⚠️ 这是本实验唯一的 LLM 调用之一（除两次写稿外）。
    策略对 A/B 完全一致，不构成变量。
    """
    from app.services.direct_expression_strategy import decide_expression_strategy

    decision = decide_expression_strategy(
        topic=TOPIC,
        reason=(
            "这本书试图解释的是明朝嘉靖后期到隆庆年间对蒙决策如何形成；"
            "作者的核心观点是决策依赖「佥同」原则与内阁对自身定位的认知。"
        ),
        task_goal=(
            "围绕《长城与明代朝政》产出一篇观点型深度读书分享："
            "讲清这本书试图解释什么问题、作者提出什么核心观点、如何论证、"
            "让读者获得什么新理解、以及这一解释的局限。"
        ),
        content_angle=(
            "不只复述内容，而是拆解作者的解释框架："
            "避开「保守—改革」二元对立，从内阁观与「佥同」原则切入。"
        ),
        tone="由表达策略与任务决定",
        audience="想入门明史、关注政治史解释框架的中文读者",
        research_subject="《长城与明代朝政》（【日】城地孝 著）",
        creator_experience="",
        audience_insights=CONTENT_MATERIAL,
        opportunity_summary=(
            "已有明史推荐多为书单罗列或通俗讲史；这篇拆解释框架本身。"
        ),
        evidence_scope="",
        allow_fictional_experience=False,
        creation_goal=(
            "为明史入门读者交付一篇讲清《长城与明代朝政》核心论点与论证的深度书评。"
        ),
        inferred_execution_goal="",
    )
    print("strategy:", decision.strategy.genre, "|", decision.strategy.stance,
          "| fp:", decision.strategy.first_person_policy, "| status:", decision.status)
    return decision.strategy


def main() -> int:
    dry_run = "--dry-run" in sys.argv
    BASE.mkdir(parents=True, exist_ok=True)
    profile = json.loads(PROFILE_FILE.read_text(encoding="utf-8"))

    # 校验素材来源（确保用的是 sim 语料里的《长城与明代朝政》）
    sim = json.loads(SIM_DATASET.read_text(encoding="utf-8"))
    titles = [w.get("title") for w in (sim.get("works") or [])]
    src = [t for t in titles if t and "明史爱好者" in t]
    print("素材来源作品:", src)

    strategy = build_strategy()

    intent_block = format_task_context(
        research_subject="《长城与明代朝政》（【日】城地孝 著，马云超 译）",
        task_goal=(
            "围绕《长城与明代朝政》产出一篇观点型深度读书分享："
            "这本书试图解释什么历史现象、作者提出什么核心观点、通过什么论证、"
            "让读者获得什么新理解、这个解释有什么局限。"
        ),
        content_angle=(
            "拆解作者的解释框架本身，而不是复述书的内容："
            "避开「保守—改革」二元对立，从内阁观与「佥同」原则切入。"
        ),
        creation_goal=(
            "为明史入门读者交付一篇讲清《长城与明代朝政》核心论点与论证的深度书评。"
        ),
        research_request="",
        writing_constraints=(
            "不编造书籍版本、出版信息、作者观点或未在素材中出现的细节；"
            "不得把少数第三方笔记的判断写成学术定论；"
            "区分作品事实 / 作者观点 / 第三方评价；"
            "不得把第三方笔记的经历改写成创作者亲历（allow_fictional_experience=false）。"
        ),
        inferred_execution_goal="",
    )

    strategy_block = format_strategy_constraint_block(
        strategy,
        has_creator_experience=False,
        allow_fictional_experience=False,
    )
    base_task_context = merge_writing_context_blocks(intent_block, strategy_block)

    ref_block = build_reference_block(profile)
    ctx_a = base_task_context
    ctx_b = merge_writing_context_blocks(base_task_context, ref_block)

    common = dict(
        topic=TOPIC,
        reason=(
            "这本书试图解释的是明朝嘉靖后期到隆庆年间对蒙决策如何形成；"
            "作者的核心观点是决策依赖「佥同」原则与内阁对自身定位的认知。"
        ),
        audience="想入门明史、关注政治史解释框架的中文读者",
        tone="由表达策略与任务决定",
        count=1,
        audience_insights=CONTENT_MATERIAL,
    )
    req_a = ContentGenerateRequest(task_context=ctx_a, **common)
    req_b = ContentGenerateRequest(task_context=ctx_b, **common)

    pa = render_prompt(req_a)
    pb = render_prompt(req_b)
    (BASE / "prompt_A.txt").write_text(pa, encoding="utf-8")
    (BASE / "prompt_B.txt").write_text(pb, encoding="utf-8")
    print("prompt_A chars:", len(pa), "| prompt_B chars:", len(pb))
    if dry_run:
        print("--- DRY RUN ---")
        return 0

    print("=== A 组（无参考档案） ===")
    res_a = generate_contents(req_a)
    print("=== B 组（含参考档案） ===")
    res_b = generate_contents(req_b)

    def dump(res):
        c = res.contents[0] if res.contents else None
        if not c:
            return {}
        return {
            "title": c.title,
            "body": c.body,
            "hashtags": list(c.hashtags or []),
            "cta": c.cta,
            "image_suggestion": c.image_suggestion,
            "content_type": c.content_type,
        }

    out = {
        "topic": TOPIC,
        "source_note": src,
        "profile_id": profile.get("profile_id"),
        "prompt_chars_A": len(pa),
        "prompt_chars_B": len(pb),
        "strategy": strategy.model_dump(mode="json"),
        "A": dump(res_a),
        "B": dump(res_b),
    }
    (BASE / "ab_result.json").write_text(
        json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8"
    )
    print("SAVED ->", BASE / "ab_result.json")
    return 0


if __name__ == "__main__":
    sys.exit(main())
