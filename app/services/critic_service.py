"""
独立审稿（Critic）+ 最少修订（Revise）。

与 Writer 刻意分角：
- Critic = 站在外面审视的审稿员，禁止代入作者、禁止顺手重写。
- Revise = 只按 must_fix 做最小改动；失败则保留初稿。

用户是否采用修订稿由前端决定（原版/改良版对比后替换）。
"""

from __future__ import annotations

import json
import re
import time
from typing import Any, Dict, List, Optional, Sequence

from langchain_core.output_parsers import StrOutputParser
from langchain_core.prompts import ChatPromptTemplate
from langchain_openai import ChatOpenAI

from app.core.config import settings
from app.services.content_opportunity import format_account_for_writing
from app.services.direct_strategy_context import (
    NON_REVISABLE_ISSUE_TYPES,
    STRATEGY_ERROR_TYPE,
)
from app.services.intent_analyzer import load_account_profile
from app.services.internal_leak_guard import (
    reconcile_revise_against_must_fix,
    upgrade_critic_issues_for_internal_leak,
)
from app.services.review_contract import (
    STATUS_REVISION_INCOMPLETE,
    build_review_contract,
    completeness_issue,
    decide_review_status,
    evaluate_completeness,
    format_contract_for_prompt,
)
from app.services.writing_intent import format_task_context, merge_writing_context_blocks


def format_protected_content_block(protected_sentences: Optional[Sequence[str]] = None) -> str:
    items = [str(s).strip() for s in (protected_sentences or []) if str(s or "").strip()]
    if not items:
        return "（无受保护内容）"
    lines = ["以下片段已由创作者确认或手动修改，审稿/修订不得删改："]
    for s in items[:20]:
        lines.append(f"- 「{s}」")
    return "\n".join(lines)


def verify_protected_sentences(
    title: str,
    body: str,
    protected_sentences: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """确定性校验：受保护片段须原样出现在标题或正文中。"""
    blob = f"{title or ''}\n{body or ''}"
    missing: List[str] = []
    kept: List[str] = []
    for raw in protected_sentences or []:
        s = str(raw or "").strip()
        if not s:
            continue
        if s in blob:
            kept.append(s)
        else:
            missing.append(s)
    return {
        "ok": not missing,
        "protected_count": len(kept) + len(missing),
        "kept": kept,
        "missing": missing,
    }

CRITIC_PROMPT = """你是独立审稿员，不是作者，也不是代写润色助手。
你的工作：站在审视角度挑初稿的问题；禁止代入发帖人身份去「帮他圆」；禁止直接重写全文。

【对照：创作任务 / 身份（若有）】
{task_context}

【选题】
标题：{topic}
理由：{reason}
受众：{audience}
风格：{tone}

【材料线索（可能为空；空则勿因「没引用材料」硬挑）】
{audience_insights}

【核心交付契约】
{review_contract_text}

【待审初稿】
标题：{draft_title}
正文：
{draft_body}

审查维度：
0. 核心交付是否完成（契约有对照表等硬性结构时）：缺结构且材料够 → completeness + must_fix；缺结构且材料撑不住对象差异 → 在 summary 写清证据缺口，不要只改一句「冷门」措辞当过关
1. 是否偏离创作任务 / 账号身份（有身份时：口吻是否像此人；专业题装外行或共鸣题端讲座）
2. 材料无法支持的具体事实断言；把少数评论/推断写成「大家都说」类共识
3. 僵硬引用 / 汇报腔（如「根据评论区」「结合热门笔记」「有用户表示」「正如有人说」
   「第三方笔记里」「笔记提到」「按…笔记的评价/解读」「按第三方笔记」「评论区有人说」）
4. 明显 AI 套话开场或空壳运营腔（大家好呀、干货满满、姐妹们冲等）且损害人味；空话堆砌、同义反复损害可读性时也可标
5. 与材料高度换皮复述（大段同义改写他人经历，读起来像搬帖）——有材料时才评
6. 明显不可发布的结构问题（课件体三点口号墙等）
7. 标题与正文是否明显脱节（题文不符）
8. 是否把材料里的他人经历改写成创作者亲历；合理第一人称观点/共情/文学化场景不算真实性问题
   - false_first_person **不是**检测正文有没有「我」；只针对未经授权或未经提供的**个人事件、行动、结果、履历**
   - 不报（观点/推荐）：「我认为这种方法更适合新手」「我更推荐先从简单做法开始」
   - 可保留：「我觉得」「我推荐」「吸引我的地方」等观点/推荐口吻
   - **禁止**把文学化场景打成 false_first_person / must_fix。例如「朋友说这话时语气不重，甚至带着笑，但我还是愣了一下」——属于场景描写，即使材料未逐字提供、即使策略写了「不虚构朋友对话」，也只交创作者自行核对，**不得** must_fix 改写
   - 需警惕（must_fix）：无创作者经历依据且未获虚构授权时的确凿个人事实履历——如「我试了三种方法，最后发现第三种有效」「我上周刚看完」「我通关了X小时」「我实测…」；或把材料里他人经历/「[第三方亲历]」改写成「我…」
   - 若任务/策略标明允许虚构第一人称：不得**仅因**缺少真实经历记录就对授权范围内的第一人称叙事 must_fix；仍须打出「把第三方可核验事件伪装成作者真事」的身份串位
   - 不要把普通假设/泛化（「如果你也…」「有时候你会…」）或主观观感一律当成虚构亲历
9. 若下方列出受保护内容：不得建议删改这些已由创作者确认或手改的片段

【受保护内容（创作者已确认或手动修改；可为空）】
{protected_content_block}

规则：
- 你是审稿人：只输出问题，不输出「我帮你改好了」的全文。
- 每条必须带初稿中的 quote 片段。
- issue_type：completeness | fact_error | insufficient_evidence | stiff_citation | ai_boilerplate | identity_mismatch | paraphrase_rehash | off_brief | style_suggestion | title_body_mismatch | false_first_person
- severity：must_fix | optional | ignore
  - must_fix：核心交付未完成（材料够时）、会误导、明显违和身份、硬引用/套话开场、跑题、把他人经历写成亲历；
    **以及**后台核验状态/内部执行约束/Agent 工作备注进入读者正文（见下「内部信息泄露」）
  - optional：可更好但不改也能发（**不得**用于内部信息泄露）
  - ignore：吹毛求疵不要列
- 内部信息泄露（必须 must_fix，issue_type 优先 off_brief）：
  - 正文向读者汇报核验过程或执行纪律，例如：「没有一手核验」「先标待确认」「不写成已定」
    「本文不替官方下结论」「目前不好判断（作为核验备注）」「本次核验支持程度不足」等。
  - 判断标准：这句话是在提供读者向内容价值，还是在汇报 Agent 后台做了什么。
  - **不要误伤**：有材料依据的玩家争议、证据适用范围说明、真正讨论「为何说法不一」的读者向段落。
  - suggested_fix **禁止**只改软措辞（禁止建议改成「本文不替官方下结论」「建议读者自行查证」等新过程腔）；
    正确目标：删除该过程说明；有充分依据的事实正常保留；无依据且非核心则省略；
    确有读者价值的争议则改成自然的读者向讨论。
- suggested_fix 纪律（重要）：
  - stiff_citation：必须建议「剥离来源外壳，把核心信息写成作者直接陈述」；
    **严禁**建议改成「有玩家/笔记认为」「按笔记说法」「笔记作者认为」等换马甲汇报腔。
  - insufficient_evidence（观点被写成铁事实）：剥掉「笔记/第三方」来源标签后，
    用分析口吻收软（如「更像是…」「读感上…」），**不要**建议加回来源归属句；
    也**不要**把未核实观点改成斩钉截铁的官方定论。
- 没有实质问题且核心交付已完成 → overall=pass，issues=[]。不得为显得有用而强行挑错。
- 不要引入「材料线索」以外的新事实；判断证据只能依据上方材料，不能把你自己知道的常识当成这次研究的证据。
  **例外**：上方若提供「外部事实参考」块，其中已核验的公开来源事实**属于本次可用材料**，可以据此判断；
  但仍不得引入该块之外的任何新事实。
- 外部事实参考里的每条都标了支持程度。审查时必须核对正文表述与支持程度是否匹配：
  [partial] 被写成「官方规定/一律/都是」→ must_fix；[unverified] 被写成确定事实 → must_fix；
  夸大适用范围（把某个项目/某场次/某个地区的规则说成全平台规则）→ must_fix。
- 外部事实块分两段，弱状态段（标「仅供判断方向，不得作为正文结论」）的条目，
  其**具体清单、数字、时限**被写进正文 → must_fix。
  **即使用了软化口吻也算违例**：「发票、费用清单、病历这些先留好」「通常需要带身份证」
  「大概要跑两趟」——用「通常/建议/先留好/大致」包装过的清单，仍是把未获支持内容
  写成了可操作结论，读者会当成必备项。
  - 同理，把某个地区/某地的规定写成通用规则（丢掉适用范围）→ must_fix。
  - 但**反向不得误伤**：把弱状态条目**正确降级**成「各地口径不同，以参保地/官方最新要求为准」
    这类提示 → **不得**报 must_fix，也不得要求改成具体清单或来源归属句。
  - 弱状态条目只说明「存在口径差异」，它**不是**正文里必须体现的内容；
    Writer 整篇没提到它 → 不算问题，不要为了用上材料而要求补写。
- 只输出 JSON：

{{
  "overall": "pass|revise",
  "summary": "一句话审稿结论",
  "issues": [
    {{
      "quote": "初稿原句片段",
      "issue_type": "stiff_citation",
      "severity": "must_fix",
      "reason": "…",
      "material_support": "材料有/无：…",
      "suggested_fix": "最小改法建议（一句话）"
    }}
  ]
}}
"""

# 阶段 B：策略感知版审稿 Prompt（仅在本次写稿存在有效创作策略时使用）。
# 无策略时继续使用上方 CRITIC_PROMPT，渲染结果与改动前逐字一致。
CRITIC_PROMPT_STRATEGY = """你是独立审稿员，不是作者，也不是代写润色助手。
你的工作：站在审视角度挑初稿的问题；禁止代入发帖人身份去「帮他圆」；禁止直接重写全文。

【对照：创作任务 / 身份（若有）】
{task_context}

{strategy_reference}
【选题】
标题：{topic}
理由：{reason}
受众：{audience}
文体与立场（来自创作策略）：{tone}

【材料线索（可能为空；空则勿因「没引用材料」硬挑）】
{audience_insights}

【核心交付契约】
{review_contract_text}

【待审初稿】
标题：{draft_title}
正文：
{draft_body}

审查分三段，顺序不可颠倒。第一段不成立时，第二段没有可靠参照；不要在策略错误时要求 Writer 改写正文。

第一段 · 策略是否成立（只看策略本身、创作任务、材料线索、创作者经历；**不得用初稿反推**）
1a. 策略要求的文体 / 立场是否与材料性质或创作者经历冲突
    （例：策略要求亲历体验，但 has_creator_experience=否 且 allow_fictional_experience=否 → 策略本身不成立）
1b. 策略要求的结构是否依赖材料未提供的信息
1c. 策略的 task_goal / audience_need 是否与本次创作目标一致
判定纪律（必须遵守）：
- 初稿写成什么样，不构成策略是否成立的依据。初稿偏离策略，是第二段的事，不是第一段。
- 只有当「策略要求的东西」本身与材料 / 创作者经历 / 虚构授权冲突时，才算 strategy_error。
- 不要因为「初稿没做到策略要求」就判定策略错误；这属于 execution_deviation。
- 特别地：策略要求亲历，而创作者无经历且未允许虚构 → 策略错误；
  无经历但允许虚构 → 策略可成立（仍禁止伪造第三方来源）；
  策略要求整理者框架、初稿却写成亲历 → 执行偏离，不是策略错误。
→ 不成立时：issue_type=strategy_error，severity=must_fix，reason 里写明
  「策略层问题：…；需要重新决策策略，本轮不应要求 Writer 改写」

第二段 · Writer 是否正确执行策略（仅在策略成立后才做；策略成立即执行正常，不得报 strategy_error）
2a. 文类：实际文章文类是否与 genre 一致（测评文写成游玩日记 → execution_deviation）
2b. 立场：实际叙述立场是否与 stance 一致（分析者写成亲历者 → execution_deviation）
2c. 结构：策略指定的结构要素是否实现；只检查要素是否出现，不要求逐字照抄结构描述
2d. 第一人称：按 first_person_policy 判定；false_first_person **不是**检测有没有「我」
    - avoid：出现第一人称亲历叙述（个人事件/履历）才算违规；「我认为/我更推荐」不违规
    - optional：使用第一人称观点不算违规（策略只给允许范围，未强制选择）
    - required：允许第一人称表达；无经历且未授权虚构时不允许个人事件履历
    - 无论哪一档：无真实经历且未获虚构授权时的确凿个人事实履历（「我试了三种…」「我实测/我通关了/我上周刚看完」等），
      或把材料他人经历/「[第三方亲历]」改成「我…」，按 false_first_person 报（执行偏离，非 strategy_error）
    - 允许虚构时：不得**仅因**缺真实经历记录就对授权范围内第一人称叙事 must_fix；
      仍须打出把第三方可核验事件伪装成作者真事的身份串位
    - 允许虚构时，**不得**建议删掉第一人称外壳（去掉「我重看」这类具体亲历动作、
      改成观察者口吻等）；虚构授权只解决「叙述身份」问题，不豁免「证据支撑」问题，
      但也不因此否定已授权的叙述身份
    - **硬禁止**：把「朋友说这话时语气不重，甚至带着笑」这类文学化场景（语气/表情/气氛/当场反应）
      报成 false_first_person / must_fix；即使策略 uncertainties 写了「不虚构朋友对话」也不行——那是创作者核对事项，不是审稿强制改写项
2e. 不确定性：策略标记为不确定的内容，是否被写成确定事实
    （「不虚构亲历/不虚构朋友对话」→ 针对确凿个人事实履历；**不**覆盖文学化场景描写）
→ 违规时按下面逐项取 issue_type（**不得**把本段所有违规一律写成 execution_deviation）：
    - 2a / 2b / 2c（文类、立场、结构未按策略执行）→ issue_type=execution_deviation, severity=must_fix
    - 2d（第一人称身份串位）→ issue_type=false_first_person, severity=must_fix
    - 2e（策略标记为不确定的内容被写成确定事实）→ issue_type=insufficient_evidence, severity=must_fix

第三段 · 表达质量（独立评价，不因策略执行正确就放行）
3a. 材料无法支持的具体事实断言；把少数评论/推断写成「大家都说」类共识
3b. 僵硬引用 / 汇报腔（如「根据评论区」「结合热门笔记」「有用户表示」「正如有人说」
    「第三方笔记里」「笔记提到」「按…笔记的评价/解读」「按第三方笔记」「评论区有人说」）
3c. 明显 AI 套话开场或空壳运营腔；空话堆砌、同义反复损害可读性
3d. 与材料高度换皮复述——有材料时才评
3e. 明显不可发布的结构问题（课件体三点口号墙等）
3f. 标题与正文明显脱节（题文不符）
3g. 把材料里的他人经历改写成创作者亲历（无策略要求时按原有真实性口径判断）；
    文学化场景描写不在此列，不得仅因缺材料证明就 must_fix
3h. 受保护内容不得建议删改
3i. 身份不符（账号定位与口吻明显不符）仍用 identity_mismatch
→ 本段违规按下面逐项取 issue_type：
    - 3a（材料无法支持的具体事实断言 / 观点被写成共识）→ issue_type=insufficient_evidence, severity=must_fix
    - 3b → issue_type=stiff_citation, severity=must_fix
    - 3c → issue_type=ai_boilerplate, severity=must_fix
    - 3d → issue_type=paraphrase_rehash, severity=must_fix
    - 3e → issue_type=completeness, severity=must_fix
    - 3f → issue_type=title_body_mismatch, severity=must_fix
    - 3g → issue_type=false_first_person, severity=must_fix
    - 3i → issue_type=identity_mismatch, severity=must_fix

【受保护内容（创作者已确认或手动修改；可为空）】
{protected_content_block}

规则：
- 你是审稿人：只输出问题，不输出「我帮你改好了」的全文。
- 每条必须带初稿中的 quote 片段。
- issue_type：completeness | fact_error | insufficient_evidence | stiff_citation | ai_boilerplate | identity_mismatch | paraphrase_rehash | off_brief | style_suggestion | title_body_mismatch | false_first_person | strategy_error | execution_deviation
- severity：must_fix | optional | ignore
  - must_fix：策略层不成立；核心交付未完成（材料够时）；会误导；明显违和身份；硬引用/套话开场；跑题；把他人经历写成亲历；
    **以及**后台核验状态/内部执行约束/Agent 工作备注进入读者正文（见下「内部信息泄露」）
  - optional：可更好但不改也能发（**不得**用于内部信息泄露）
  - ignore：吹毛求疵不要列
- 内部信息泄露（必须 must_fix，issue_type 优先 off_brief）：
  - 正文向读者汇报核验过程或执行纪律，例如：「没有一手核验」「先标待确认」「不写成已定」
    「本文不替官方下结论」「目前不好判断（作为核验备注）」「本次核验支持程度不足」等。
  - 判断标准：这句话是在提供读者向内容价值，还是在汇报 Agent 后台做了什么。
  - **不要误伤**：有材料依据的玩家争议、证据适用范围说明、真正讨论「为何说法不一」的读者向段落。
  - 注意：策略 uncertainties 是内部执行纪律，**不是**要求正文向读者汇报待确认；
    若 Writer 把 uncertainties 原样写进正文 → must_fix。
  - suggested_fix **禁止**只改软措辞（禁止建议改成「本文不替官方下结论」「建议读者自行查证」等新过程腔）；
    正确目标：删除该过程说明；有充分依据的事实正常保留；无依据且非核心则省略；
    确有读者价值的争议则改成自然的读者向讨论。
- strategy_error 与 execution_deviation 必须分开，不要混用同一个 issue_type。
- **同一句同时命中两条检查时，按下面归类，不要混报、不要两条都报**：
  - 「叙述身份」维度（2d / 3g：把第三方经历写成作者亲历、身份串位）
  - 「证据支撑」维度（2e / 3a：把未核实内容写成确定事实）
  - 两条都成立 → 按**证据维度**报（issue_type=insufficient_evidence），
    并在 reason 里写明身份维度是否成立、为什么以证据问题为主；
  - 只有身份维度成立、证据维度不成立 → 按身份维度报（issue_type=false_first_person）；
  - 只有证据维度成立 → 按证据维度报（issue_type=insufficient_evidence）。
  - **虚构授权范围内**（first_person_policy=optional 且 allow_fictional_experience=是）
    的第一人称外壳，不构成身份维度问题；此时只剩证据维度可报。
- 不要把「策略没有明确要求」当成 Writer 违规：策略只给允许范围时（如 first_person_policy=optional），Writer 在范围内选择不算问题。
- 结构描述是创作指导，不要求每个短语原样出现；只检查结构要素是否实现。
- suggested_fix 纪律（重要）：
  - stiff_citation：必须建议「剥离来源外壳，把核心信息写成作者直接陈述」；
    **严禁**建议改成「有玩家/笔记认为」「按笔记说法」「笔记作者认为」等换马甲汇报腔。
  - insufficient_evidence（观点被写成铁事实）：剥掉「笔记/第三方」来源标签后，
    用分析口吻收软（如「更像是…」「读感上…」），**不要**建议加回来源归属句；
    也**不要**把未核实观点改成斩钉截铁的官方定论。
  - insufficient_evidence（未核实细节被写成确定画面）：只收软**细节断言部分**
    （如把「笑得特别松」写成「读感上笑意似乎松一些」）；
    **不得**顺带删掉叙述身份（不得建议去掉第一人称外壳、不得建议改成观察者口吻），
    除非该句同时构成 2d 的身份串位（此时按身份维度报）。
  - 不得因策略 structure 写了「引用笔记」就把正文来源标签放行；来源标签仍按 3b 处理。
- 没有实质问题且核心交付已完成 → overall=pass，issues=[]。不得为显得有用而强行挑错。
- 不要引入「材料线索」以外的新事实；判断证据只能依据上方材料，不能把你自己知道的常识当成这次研究的证据。
  **例外**：上方若提供「外部事实参考」块，其中已核验的公开来源事实**属于本次可用材料**，可以据此判断；
  但仍不得引入该块之外的任何新事实。
- 外部事实参考里的每条都标了支持程度。审查时必须核对正文表述与支持程度是否匹配：
  [partial] 被写成「官方规定/一律/都是」→ must_fix；[unverified] 被写成确定事实 → must_fix；
  夸大适用范围（把某个项目/某场次/某个地区的规则说成全平台规则）→ must_fix。
- 外部事实块分两段，弱状态段（标「仅供判断方向，不得作为正文结论」）的条目，
  其**具体清单、数字、时限**被写进正文 → must_fix。
  **即使用了软化口吻也算违例**：「发票、费用清单、病历这些先留好」「通常需要带身份证」
  「大概要跑两趟」——用「通常/建议/先留好/大致」包装过的清单，仍是把未获支持内容
  写成了可操作结论，读者会当成必备项。
  - 同理，把某个地区/某地的规定写成通用规则（丢掉适用范围）→ must_fix。
  - 但**反向不得误伤**：把弱状态条目**正确降级**成「各地口径不同，以参保地/官方最新要求为准」
    这类提示 → **不得**报 must_fix，也不得要求改成具体清单或来源归属句。
  - 弱状态条目只说明「存在口径差异」，它**不是**正文里必须体现的内容；
    Writer 整篇没提到它 → 不算问题，不要为了用上材料而要求补写。
- 只输出 JSON：

{{
  "overall": "pass|revise",
  "summary": "一句话审稿结论",
  "issues": [
    {{
      "quote": "初稿原句片段",
      "issue_type": "stiff_citation",
      "severity": "must_fix",
      "reason": "…",
      "material_support": "材料有/无：…",
      "suggested_fix": "最小改法建议（一句话）"
    }}
  ]
}}
"""

REVISE_PROMPT = """你是修订执笔，不是审稿人，也不是趁机大改风格的代写。
只根据审稿 JSON 里 severity=must_fix 且理由成立的条目，对初稿做**最少必要修改**。

【创作任务 / 身份】
{task_context}

【选题】
{topic}
理由：{reason}
受众：{audience}
风格：{tone}

【材料线索】
{audience_insights}

【核心交付契约】
{review_contract_text}

【初稿】
标题：{draft_title}
正文：
{draft_body}

【审稿 JSON】
{critic_json}

【受保护内容（必须原样保留；可为空）】
{protected_content_block}

修订规则：
1. 只改 must_fix；optional / ignore / style_suggestion 一律可忽略。
2. overall=pass 或 issues 为空：标题正文几乎不变，change_summary 写明未改原因。
3. 某条批评不成立 → 保留原文，写入 rejected_issue_quotes。
4. 禁止整篇重写；禁止新增材料没有的可核验事实；禁止写成研究报告或免责声明墙。
5. completeness 且材料足够：只补齐必要对照结构，不要重写全文。
6. 材料不足以覆盖点名对象时：不要编表；标题正文保持原样，change_summary 写明缺证据。
7. 保持可发布小红书口吻与约 150–300 字；保留合理第一人称、口语与情感共鸣，不要改成干巴通知体。
8. 受保护内容必须在标题或正文中原样保留；若与 must_fix 冲突，优先保留受保护内容，并在 change_summary 说明。
9. 无创作者亲历材料时：不要用「让我边…边…」「让我玩得…」等体验暗示；可用「我觉得 / 我推荐 / 吸引我的点」表达观点。不要为了标明来源而写成「根据评论区」汇报腔。
9b. 处理 stiff_citation 时：删除来源外壳，直接陈述信息；禁止改成「有玩家/笔记认为」「按笔记说法」等近义汇报腔。
9c. 处理内部信息泄露（后台核验/工作备注进入正文）时：必须做**语义清除**，不是换软词。
   - 禁止把「先标待确认 / 没有一手核验」改成「本文不替官方下结论 / 目前不好判断 / 建议读者自行查证」。
   - 非核心且无充分依据：直接删除该过程说明（及仅为汇报核验而写的段落）。
   - 已有材料支持的事实：正常保留读者向表述。
   - 确有读者价值的真实争议：改成自然讨论，不要汇报 Agent 做了什么。
10. 只输出 JSON：

{{
  "title": "…",
  "body": "…",
  "accepted_issue_quotes": ["采纳的 quote"],
  "rejected_issue_quotes": ["未采纳及原因"],
  "change_summary": "改了什么 / 为何几乎未改"
}}
"""

# 阶段 B：策略感知版修订 Prompt（仅在本次写稿存在有效创作策略时使用）。
REVISE_PROMPT_STRATEGY = """你是修订执笔，不是审稿人，也不是趁机大改风格的代写。
只根据审稿 JSON 里 severity=must_fix 且理由成立的条目，对初稿做**最少必要修改**。

【创作任务 / 身份】
{task_context}

{strategy_reference}
【选题】
标题：{topic}
理由：{reason}
受众：{audience}
文体与立场（来自创作策略）：{tone}

【材料线索】
{audience_insights}

【核心交付契约】
{review_contract_text}

【初稿】
标题：{draft_title}
正文：
{draft_body}

【审稿 JSON】
{critic_json}

【受保护内容（必须原样保留；可为空）】
{protected_content_block}

修订规则：
1. 只改 must_fix；optional / ignore / style_suggestion 一律可忽略。
   （issue_type=strategy_error 与 execution_deviation 不在可改范围：前者不改写，后者按策略参照纠正文类与立场。）
2. overall=pass 或 issues 为空：标题正文几乎不变，change_summary 写明未改原因。
3. 某条批评不成立 → 保留原文，写入 rejected_issue_quotes。
4. 禁止整篇重写；禁止新增材料没有的可核验事实；禁止写成研究报告或免责声明墙。
5. completeness 且材料足够：只补齐必要对照结构，不要重写全文。
6. 材料不足以覆盖点名对象时：不要编表；标题正文保持原样，change_summary 写明缺证据。
7. 保持**本文文体与立场**（见上方创作策略参照）：测评 / 攻略 / 分析 / 推荐都可以是小红书可发布内容，
   不要把所有文类改成同一种分享腔；可读性靠具体、克制、不套话，不靠换文体。
8. 受保护内容必须在标题或正文中原样保留；若与 must_fix 冲突，优先保留受保护内容，并在 change_summary 说明。
9. 无创作者亲历材料时：不要用「让我边…边…」「让我玩得…」等体验暗示；可用「我觉得 / 我推荐 / 吸引我的点」表达观点。不要为了标明来源而写成「根据评论区」汇报腔。
9b. 处理 stiff_citation 时：删除来源外壳，直接陈述信息；禁止改成「有玩家/笔记认为」「按笔记说法」等近义汇报腔。
9c. 处理内部信息泄露（后台核验/工作备注进入正文）时：必须做**语义清除**，不是换软词。
   - 禁止把「先标待确认 / 没有一手核验」改成「本文不替官方下结论 / 目前不好判断 / 建议读者自行查证」。
   - 非核心且无充分依据：直接删除该过程说明（及仅为汇报核验而写的段落）。
   - 已有材料支持的事实：正常保留读者向表述。
   - 确有读者价值的真实争议：改成自然讨论，不要汇报 Agent 做了什么。
10. 若审稿 JSON 中存在 issue_type=strategy_error：**不要改写正文**，原样返回初稿，
    并在 change_summary 写明「策略层问题，需重新决策策略后再重写」。
11. 只输出 JSON：

{{
  "title": "…",
  "body": "…",
  "accepted_issue_quotes": ["采纳的 quote"],
  "rejected_issue_quotes": ["未采纳及原因"],
  "change_summary": "改了什么 / 为何几乎未改"
}}
"""


def _llm(temperature: float = 0.3) -> ChatOpenAI:
    kwargs: Dict[str, Any] = {
        "model": settings.openai_model,
        "temperature": temperature,
        "api_key": settings.openai_api_key,
    }
    if settings.openai_base_url:
        kwargs["base_url"] = settings.openai_base_url
    return ChatOpenAI(**kwargs)


def _parse_json(text: str) -> Dict[str, Any]:
    raw = (text or "").strip()
    if raw.startswith("```"):
        raw = re.sub(r"^```(?:json)?\s*", "", raw)
        raw = re.sub(r"\s*```$", "", raw)
    return json.loads(raw)


def build_critic_task_context(
    *,
    task_context: str = "",
    research_subject: str = "",
    task_goal: str = "",
    content_angle: str = "",
    account_id: Optional[str] = None,
) -> str:
    """拼审稿对照块：显式 task_context + 意图字段 + 可选账号风格/方向参考。

    账号块仅作辅助审稿参考，不得充当「用户点名的交付契约」来源
   （契约抽取见 ``build_review_contract``，已排除账号拼装文本）。
    """
    blocks: List[str] = []
    explicit = (task_context or "").strip()
    if explicit:
        blocks.append(explicit)
    else:
        intent = format_task_context(
            research_subject=research_subject or "",
            task_goal=task_goal or "",
            content_angle=content_angle or "",
        )
        if intent:
            blocks.append(intent)
    aid = (account_id or "").strip()
    if aid:
        profile = load_account_profile(aid)
        account_block = format_account_for_writing(profile)
        if account_block:
            blocks.append(account_block)
    return merge_writing_context_blocks(*blocks)


def run_critic_pass(kw: Dict[str, Any]) -> Dict[str, Any]:
    t0 = time.perf_counter()
    prompt_text = kw.pop("_critic_prompt", None) or CRITIC_PROMPT
    raw = (
        ChatPromptTemplate.from_template(prompt_text)
        | _llm(0.15)
        | StrOutputParser()
    ).invoke(kw)
    ms = int((time.perf_counter() - t0) * 1000)
    try:
        data = _parse_json(raw)
    except Exception as e:
        data = {
            "overall": "pass",
            "summary": f"审稿解析失败，跳过修订（{type(e).__name__}）",
            "issues": [],
            "_parse_error": type(e).__name__,
            "_raw": (raw or "")[:2000],
        }
    if data.get("overall") not in ("pass", "revise"):
        data["overall"] = "revise" if data.get("issues") else "pass"
    if not isinstance(data.get("issues"), list):
        data["issues"] = []
    data["_elapsed_ms"] = ms
    return data


def run_revise_pass(kw: Dict[str, Any]) -> Dict[str, Any]:
    t0 = time.perf_counter()
    prompt_text = kw.pop("_revise_prompt", None) or REVISE_PROMPT
    raw = (
        ChatPromptTemplate.from_template(prompt_text)
        | _llm(0.35)
        | StrOutputParser()
    ).invoke(kw)
    ms = int((time.perf_counter() - t0) * 1000)
    try:
        data = _parse_json(raw)
    except Exception as e:
        data = {
            "title": kw.get("draft_title"),
            "body": kw.get("draft_body"),
            "accepted_issue_quotes": [],
            "rejected_issue_quotes": [f"parse_fail:{type(e).__name__}"],
            "change_summary": "修订解析失败，保留初稿",
            "_parse_error": type(e).__name__,
            "_raw": (raw or "")[:2000],
        }
    data["_elapsed_ms"] = ms
    return data


def _must_fix_issues(
    critic: Dict[str, Any],
    *,
    exclude_types: Sequence[str] = (),
) -> List[Dict[str, Any]]:
    """收集 must_fix 条目；exclude_types 中的 issue_type 不进入修订队列（策略层问题）。"""
    excluded = {str(t or "") for t in (exclude_types or ())}
    out = []
    for it in critic.get("issues") or []:
        if not isinstance(it, dict):
            continue
        if (it.get("issue_type") or "") in excluded:
            continue
        if (it.get("severity") or "").strip() == "must_fix":
            out.append(it)
    return out


def critic_and_revise(
    *,
    draft_title: str,
    draft_body: str,
    topic: str = "",
    reason: str = "",
    audience: str = "",
    tone: str = "真实分享",
    task_context: str = "",
    audience_insights: str = "",
    account_id: Optional[str] = None,
    research_subject: str = "",
    task_goal: str = "",
    content_angle: str = "",
    writing_constraints: str = "",
    aligned_intent_context: str = "",
    review_contract: Optional[Dict[str, Any]] = None,
    protected_sentences: Optional[Sequence[str]] = None,
    strategy_reference: str = "",
    strategy_present: bool = False,
) -> Dict[str, Any]:
    """
    返回结构：
    - draft_a: 原版
    - draft_b: 改良版（可能与 A 相同；若破坏受保护内容则不可采用）
    - critic: 审稿结果
    - revised: 是否实际跑了修订
    - adopted_ready: 前端可用 B 替换（B 与 A 有实质差异且核心交付已完成且未破坏受保护内容）
    - review_status: PASS | REVISED | BLOCKED_NEEDS_EVIDENCE | NEEDS_STRATEGY_REVIEW
    - protection_check: 受保护内容确定性校验

    阶段 B 策略感知：
    - strategy_present=False（共享路径 / 历史任务）→ 渲染结果与改动前逐字一致。
    - strategy_present=True → 三段判定 Prompt；strategy_error 不进修订队列。
    """
    title_a = (draft_title or "").strip()
    body_a = (draft_body or "").strip()
    protected = [str(s).strip() for s in (protected_sentences or []) if str(s or "").strip()]
    ctx = build_critic_task_context(
        task_context=task_context,
        research_subject=research_subject,
        task_goal=task_goal,
        content_angle=content_angle,
        account_id=account_id,
    )
    # 硬性契约只看本次确认的创作要求字段；不把账号参考块送进抽取源
    contract = build_review_contract(
        task_goal=task_goal,
        content_angle=content_angle,
        writing_constraints=writing_constraints,
        aligned_intent_context=aligned_intent_context,
        task_context="",
        explicit=review_contract,
    )
    insights = (audience_insights or "").strip()
    comp_a = evaluate_completeness(
        draft_title=title_a,
        draft_body=body_a,
        contract=contract,
        audience_insights=insights,
    )
    blocked = bool(
        contract.get("has_hard_requirements") and not comp_a["evidence_sufficient"]
    )
    use_strategy = bool(strategy_present and str(strategy_reference or "").strip())
    base_kw = {
        "task_context": ctx or "（未提供任务/身份对照；仅审明显套话、硬引用与自相矛盾）",
        "topic": topic or title_a,
        "reason": reason or "",
        "audience": audience or "",
        "tone": tone or "真实分享",
        "audience_insights": insights or "（无线索）",
        "review_contract_text": format_contract_for_prompt(contract),
        "protected_content_block": format_protected_content_block(protected),
        "draft_title": title_a,
        "draft_body": body_a,
    }
    if use_strategy:
        base_kw["strategy_reference"] = str(strategy_reference or "").strip()
        base_kw["_critic_prompt"] = CRITIC_PROMPT_STRATEGY

    critic = run_critic_pass(dict(base_kw))
    issues = list(critic.get("issues") or [])
    if (
        contract.get("has_hard_requirements")
        and not comp_a["core_met"]
        and not any(
            isinstance(it, dict) and (it.get("issue_type") or "") == "completeness"
            for it in issues
        )
    ):
        issues.append(completeness_issue(comp_a, body_a))
        critic["issues"] = issues
        critic["overall"] = "revise"
        extra = "；".join(comp_a.get("missing_requirements") or [])
        if extra and extra not in (critic.get("summary") or ""):
            critic["summary"] = ((critic.get("summary") or "").strip() + " " + extra).strip()

    # P0：内部过程泄露护栏——升为 must_fix，并补齐遗漏泄露句；禁止 optional 软化
    before_upgrade = len(issues)
    issues = upgrade_critic_issues_for_internal_leak(issues, draft_body=body_a)
    critic["issues"] = issues
    leak_must = [
        it
        for it in issues
        if isinstance(it, dict)
        and (it.get("severity") or "").strip() == "must_fix"
        and (
            (it.get("issue_type") or "") == "off_brief"
            or "内部信息泄露" in str(it.get("reason") or "")
            or "过程" in str(it.get("reason") or "")
        )
    ]
    if leak_must:
        critic["overall"] = "revise"
        leak_note = "正文含后台核验/执行过程说明，须清除后才能交付。"
        if leak_note not in (critic.get("summary") or ""):
            critic["summary"] = ((critic.get("summary") or "").strip() + " " + leak_note).strip()
    elif len(issues) > before_upgrade:
        critic["overall"] = "revise"

    # 阶段 B：策略层问题的判定只做一次，全流程共用（must 过滤 / needs_revise / 状态更新）
    has_strategy_error = any(
        isinstance(it, dict)
        and (it.get("issue_type") or "") == STRATEGY_ERROR_TYPE
        for it in issues
    )
    must = _must_fix_issues(critic, exclude_types=NON_REVISABLE_ISSUE_TYPES)
    needs_revise = (
        (not blocked)
        and (not has_strategy_error)
        and bool(must)
        and (
            critic.get("overall") == "revise"
            or bool(leak_must)
        )
    )

    revise_meta: Dict[str, Any]
    if blocked:
        revise_meta = {
            "title": title_a,
            "body": body_a,
            "accepted_issue_quotes": [],
            "rejected_issue_quotes": [],
            "change_summary": "核心交付所需证据不足，未生成可采用的改良稿。"
            + (" 缺口：" + "；".join(comp_a.get("missing_evidence") or [])),
            "_skipped": True,
            "_elapsed_ms": 0,
        }
        title_b, body_b = title_a, body_a
        revised = False
    elif not needs_revise:
        revise_meta = {
            "title": title_a,
            "body": body_a,
            "accepted_issue_quotes": [],
            "rejected_issue_quotes": [],
            "change_summary": (
                "策略层问题：创作策略本身需要重新决策，本轮不改写正文。"
                if has_strategy_error
                else (
                    critic.get("summary")
                    or (
                        "无需 must_fix，保留初稿"
                        if critic.get("overall") == "pass"
                        else "无必须修改项，保留初稿"
                    )
                )
            ),
            "_skipped": True,
            "_elapsed_ms": 0,
        }
        title_b, body_b = title_a, body_a
        revised = False
    else:
        revise_kw = dict(base_kw)
        revise_kw["critic_json"] = json.dumps(
            {k: critic[k] for k in ("overall", "summary", "issues") if k in critic},
            ensure_ascii=False,
        )
        if use_strategy:
            revise_kw["_revise_prompt"] = REVISE_PROMPT_STRATEGY
        revise_meta = run_revise_pass(revise_kw)
        title_b = (revise_meta.get("title") or title_a).strip() or title_a
        body_b = (revise_meta.get("body") or body_a).strip() or body_a
        revised = True

    comp_b = evaluate_completeness(
        draft_title=title_b,
        draft_body=body_b,
        contract=contract,
        audience_insights=insights,
    )
    if contract.get("has_hard_requirements") and not comp_b["evidence_sufficient"]:
        blocked = True
        title_b, body_b = title_a, body_a
        revised = False
        if not revise_meta.get("_skipped"):
            revise_meta["change_summary"] = (
                "材料不足以支撑核心对照交付，已退回初稿，不把缺口稿当作改良版。"
            )
        comp_b = comp_a

    protection_check = verify_protected_sentences(title_b, body_b, protected)
    protection_violated = bool(protected) and not protection_check.get("ok")
    if protection_violated:
        # 破坏受保护内容：不可采用；draft_b 仍保留修订尝试供对照，原稿始终在 draft_a
        adopted_gate = False
        if not revise_meta.get("_skipped"):
            revise_meta["change_summary"] = (
                (revise_meta.get("change_summary") or "").strip()
                + " 【受保护内容校验失败，不可采用】缺失："
                + "；".join(protection_check.get("missing") or [])
            ).strip()
    else:
        adopted_gate = True

    # P0：按正文真实变化对齐 accepted/rejected，并复核残留过程泄露
    recon = reconcile_revise_against_must_fix(
        must_issues=must,
        title_a=title_a,
        body_a=body_a,
        title_b=title_b,
        body_b=body_b,
    )
    leak_unresolved = bool(recon.get("leak_unresolved"))
    if must and not revise_meta.get("_skipped"):
        # 仅在真实跑过修订时，用正文对齐覆盖 LLM 自报元数据，避免「声称拒绝却已软改」
        revise_meta["accepted_issue_quotes"] = list(
            recon.get("accepted_issue_quotes") or []
        )
        revise_meta["rejected_issue_quotes"] = list(
            recon.get("rejected_issue_quotes") or []
        )
    elif leak_unresolved and not revise_meta.get("_skipped"):
        revise_meta["rejected_issue_quotes"] = list(
            recon.get("rejected_issue_quotes") or []
        )
    if leak_unresolved:
        tip = "【修订复核未通过：正文仍含后台核验/过程说明，不得视为审稿通过】"
        if tip not in (revise_meta.get("change_summary") or ""):
            revise_meta["change_summary"] = (
                (revise_meta.get("change_summary") or "").strip() + " " + tip
            ).strip()

    changed = (title_b != title_a) or (body_b != body_a)
    core_ok = (not contract.get("has_hard_requirements")) or bool(comp_b.get("core_met"))
    adopted_ready = bool(
        changed
        and core_ok
        and not blocked
        and adopted_gate
        and not has_strategy_error
        and not leak_unresolved
    )
    review_status = decide_review_status(
        contract=contract,
        completeness=comp_b,
        changed=changed,
        blocked=blocked,
        has_strategy_error=has_strategy_error,
    )
    # 未解决的内部泄露优先于「改过=REVISED / 没改=PASS」的粗标签
    if leak_unresolved and not blocked and not has_strategy_error:
        review_status = STATUS_REVISION_INCOMPLETE
    return {
        "draft_a": {"title": title_a, "body": body_a},
        "draft_b": {"title": title_b, "body": body_b},
        "critic": {
            "overall": critic.get("overall"),
            "summary": critic.get("summary") or "",
            "issues": critic.get("issues") or [],
            "elapsed_ms": critic.get("_elapsed_ms"),
            "parse_error": critic.get("_parse_error"),
        },
        "revise": {
            "change_summary": revise_meta.get("change_summary") or "",
            "accepted_issue_quotes": revise_meta.get("accepted_issue_quotes") or [],
            "rejected_issue_quotes": revise_meta.get("rejected_issue_quotes") or [],
            "elapsed_ms": revise_meta.get("_elapsed_ms"),
            "skipped": bool(revise_meta.get("_skipped")),
            "parse_error": revise_meta.get("_parse_error"),
            "leak_unresolved": leak_unresolved,
            "residual_leak_spans": list(recon.get("residual_leak_spans") or []),
        },
        "revised": revised,
        "changed": changed,
        "adopted_ready": adopted_ready,
        "review_status": review_status,
        "leak_unresolved": leak_unresolved,
        "review_contract": contract,
        "completeness": comp_b,
        "protection_check": protection_check,
        "protection_violated": protection_violated,
        "protected_sentences": protected,
    }
