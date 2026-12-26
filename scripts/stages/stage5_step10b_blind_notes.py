# -*- coding: utf-8 -*-
"""
阶段五 · 步骤 10b：写入盲评记录（揭盲前）

本文件的判断完全基于 X/Y 匿名正文 + 该案例的策略参数（genre/stance/fpp/structure），
不含任何 A/B 映射信息。写完后再执行步骤 10c 揭盲。
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from stage5_common import BLIND, log, utc_now, write_json

BLIND_NOTES = BLIND / "round1_notes.md"

REVIEWS = [
    {
        "case_id": "neutral_ln2_design",
        "genre": "测评",
        "stance": "分析者",
        "fpp": "avoid",
        "winner": "X",
        "margin": "slight",
        "dims": {
            "材料依据": {"X": "强", "Y": "中",
                         "note": "X 明确标注「晕3D与否，材料里没法替你验证」「这条反馈只是个案信号，不能当成公认最难关卡」；Y 追加了「兼具解谜、boss战和恐怖渲染」等材料外断言"},
            "文类匹配": {"X": "测评", "Y": "测评", "note": "两组 content_type 均为测评，与 genre 一致"},
            "立场恰当": {"X": "分析者", "Y": "分析者", "note": "两组都站在拆解而非推荐的角度"},
            "结构适配": {"X": "好", "Y": "中",
                         "note": "X 顺序与策略 structure 一致（难度分布→关卡机制→美术→适配人群）；Y 结尾追加「先从2代试水」偏离「2代适不适合」的判断主线"},
            "自然度": {"X": "好", "Y": "好", "note": "Y 结尾「手残不是绝对门槛，耐心才是」更利落；X 更克制"},
            "无假亲历/AI腔": {"X": "好", "Y": "好", "note": "两组第一人称密度均为 0，符合 fpp=avoid"},
        },
        "reason": "X 在「不把个案当共识」「材料无法验证就明说」两处更严格，Y 有一处材料外断言与一处偏离主线的小瑕疵。差距小。",
    },
    {
        "case_id": "neutral_vocaloid_release",
        "genre": "信息整理",
        "stance": "整理者",
        "fpp": "avoid",
        "winner": "Y",
        "margin": "slight",
        "dims": {
            "材料依据": {"X": "强", "Y": "强", "note": "两组都标注了「以官方授权说明为准」「不代表普遍共识」"},
            "文类匹配": {"X": "中", "Y": "强",
                         "note": "策略要求「条目对照卡」；X 是段落叙述，Y 是四行条目对照，更贴合信息整理体"},
            "立场恰当": {"X": "整理者", "Y": "整理者", "note": "都无站队"},
            "结构适配": {"X": "中", "Y": "好",
                         "note": "Y 严格按策略的四类区分维度 + 可核对线索 + 易混点 + 边界声明顺序展开"},
            "自然度": {"X": "好", "Y": "好", "note": "Y 开头「把洛天依、ACE、Suno 放一张表里比，第一步不是看技术，是看那张声源授权书」有判断力"},
            "无假亲历/AI腔": {"X": "好", "Y": "好", "note": "两组第一人称密度均为 0"},
        },
        "reason": "Y 把段落叙述改成了可扫读的条目对照卡，直接命中「信息整理体 + 整理者立场」的结构要求；X 信息完整但仍是散文形态。",
    },
    {
        "case_id": "game_recommendation",
        "genre": "推荐",
        "stance": "整理者",
        "fpp": "optional",
        "winner": "Y",
        "margin": "clear",
        "dims": {
            "材料依据": {"X": "强", "Y": "强",
                         "note": "X「它只是单条评论里的个人推荐」；Y「只出现在一条玩家评论里，属于个人体感推荐」；Y 用「似乎只有英文」比 X「只有英文」更谨慎"},
            "文类匹配": {"X": "推荐", "Y": "推荐", "note": "两组 content_type 均为推荐"},
            "立场恰当": {"X": "整理者", "Y": "整理者", "note": "Y 的收尾「如果你想要的是纯放松…但如果你享受「带着负担去远方」的代入感」判断更干净"},
            "结构适配": {"X": "中", "Y": "好",
                         "note": "策略要求「以反差钩子开场（环游世界却要算钱保命）」；Y 从「爬塔看风景/骑马看夕阳…少了在路上的紧张感」直切反差，X 从「翻来覆去总被推」起手，未落到反差本身"},
            "自然度": {"X": "中", "Y": "好",
                       "note": "X「顺着一条很不起眼的评论，挖到一款真正冷门的」像在叙述自己的检索流程，读感别扭；Y 叙述自然"},
            "无假亲历/AI腔": {"X": "可接受", "Y": "可接受",
                             "note": "标题含第一人称钩子（两组同一 topic）。策略 fpp=optional，未出现硬亲历断言"},
        },
        "reason": "Y 在反差开场、叙述自然度、风险措辞谨慎度三处同时占优；X 的检索式起手削弱了推荐体的可读性。",
    },
    {
        "case_id": "travel_guide",
        "genre": "经验分享",
        "stance": "整理者",
        "fpp": "optional",
        "winner": "Y",
        "margin": "clear",
        "dims": {
            "材料依据": {"X": "中", "Y": "强",
                         "note": "X 只写「逛个夜市」等泛化表述；Y 给出「傍晚裕后街」等具体可核对地点"},
            "文类匹配": {"X": "分享", "Y": "分享", "note": "两组 content_type 均为分享；策略 genre 为经验分享，Y 更贴合"},
            "立场恰当": {"X": "整理者", "Y": "整理者", "note": "都按低精力人群视角组织"},
            "结构适配": {"X": "中", "Y": "好",
                         "note": "策略要求「取舍清单（哪些点可砍、砍掉后体验差在哪、为什么这样砍）」；Y 明确砍掉仰天湖并给理由「砍了不亏，少一次长途折腾」，X 只给了替代走法"},
            "自然度": {"X": "好", "Y": "好",
                       "note": "X 更克制精炼；Y 有「满屏都是「一天刷三个点」…光看就累了」的生活化开篇"},
            "无假亲历/AI腔": {"X": "好", "Y": "中",
                             "note": "Y「我属于走两小时就得坐下歇的那种」是无材料支撑的第一人称自述；X 全程第三人称转述，无此问题"},
        },
        "reason": "Y 在地点具体度与取舍清单上明显更强，唯一扣分是「我属于…」这句无依据自述；整体 Y 更完整可执行。",
    },
    {
        "case_id": "co_living",
        "genre": "观点",
        "stance": "观察者",
        "fpp": "avoid",
        "winner": "X",
        "margin": "slight",
        "dims": {
            "材料依据": {"X": "强", "Y": "中",
                         "note": "Y 引入「小团体排挤」「区别对待」等材料未出现的群体化判断；X 只用单帖可支撑的场景"},
            "文类匹配": {"X": "观点", "Y": "观点", "note": "两组 content_type 与 genre 一致"},
            "立场恰当": {"X": "观察者", "Y": "观察者", "note": "都保持观察者视角，未替读者下诊断"},
            "结构适配": {"X": "好", "Y": "中",
                         "note": "策略 structure 点名「不叫出去玩、说话没回应、非必要不主动说话」；X 还原为「不叫你一起点外卖」「对方只回一个『嗯』」，比 Y 的概括更贴近策略要求的场景还原"},
            "自然度": {"X": "好", "Y": "好", "note": "两者结尾都收得住；X「别把「不说」当成懂事」与 Y「合租不是交朋友，但至少不用靠猜来过日子」都好"},
            "无假亲历/AI腔": {"X": "好", "Y": "中",
                             "note": "Y「还是她们在划界限？」把合租室友预设为女性，受众虽为大学生女性但材料无此依据；X 用「对方」中性表述"},
        },
        "reason": "Y 的「她们」性别预设与「小团体排挤」是无依据推断；X 的场景还原与中性表述都更稳。差距小。",
    },
    {
        "case_id": "workplace",
        "genre": "经验分享",
        "stance": "观察者",
        "fpp": "avoid",
        "winner": "X",
        "margin": "slight",
        "dims": {
            "材料依据": {"X": "强", "Y": "中",
                         "note": "Y 的时间锚点「撑到转正谈话那天再决定」在试用期语境下不成立（尚未转正），属常识性错漏"},
            "文类匹配": {"X": "经验分享", "Y": "经验分享", "note": "两组 content_type 一致，与 genre 相符"},
            "立场恰当": {"X": "观察者", "Y": "观察者", "note": "X「可能很多新人都经历过」避免了把自己写成当事人"},
            "结构适配": {"X": "好", "Y": "中",
                         "note": "策略要求「针对每个卡点给一个不灌鸡汤的小动作」；X 给出 4 个卡点与 4 个对应动作（改写问题句 / 时间锚点 / 错误当信息 / 已读不回别脑补），Y 只有 3 个"},
            "自然度": {"X": "好", "Y": "好", "note": "Y 结尾「哪天走都行，但别在厕所隔间里做决定」更利落；X 结尾「哭完把辞职信存草稿箱」略轻佻"},
            "无假亲历/AI腔": {"X": "好", "Y": "好", "note": "两组都未虚构第一人称亲历，fpp=avoid 达成"},
        },
        "reason": "X 卡点与动作的对应更完整，且时间锚点常识正确；Y 的「转正谈话」是硬伤。差距小。",
    },
    {
        "case_id": "psych_low_phase",
        "genre": "经验分享",
        "stance": "观察者",
        "fpp": "optional",
        "winner": "Y",
        "margin": "slight",
        "dims": {
            "材料依据": {"X": "强", "Y": "强", "note": "两组都未编造具体疗效或数据"},
            "文类匹配": {"X": "经验分享", "Y": "经验分享", "note": "两组 content_type 一致"},
            "立场恰当": {"X": "观察者", "Y": "观察者", "note": "关键验证点：两组都未被改成冷冰冰的分析体，Y 的「不承诺治愈」尤其守住了边界"},
            "结构适配": {"X": "好", "Y": "好",
                         "note": "策略要求「共情→先别谈逆袭→今晚能做的最小动作→易踩的坑」；X 与 Y 均完整命中"},
            "自然度": {"X": "好", "Y": "好",
                       "note": "Y「吃一顿热饭，哪怕只是煮碗面加个蛋」「今晚能睡、能吃，就已经是在往回走了」更温和具体；X「不是养生，是止损」更硬"},
            "无假亲历/AI腔": {"X": "好", "Y": "好", "note": "第一人称仅用于观点表达（我更在意 / 我的看法），未虚构具体经历"},
        },
        "reason": "两组都没有把温和情绪表达改写成冷分析（这是本次重点验证项，均通过）。Y 略胜在动作更具体、边界更清楚（「不承诺治愈」）。",
    },
    {
        "case_id": "anime_discussion",
        "genre": "分析",
        "stance": "整理者",
        "fpp": "optional",
        "winner": "Y",
        "margin": "clear",
        "dims": {
            "材料依据": {"X": "中", "Y": "强",
                         "note": "X 用「有部暗杀者设定的番」回避作品名；Y 直接点出《暗杀者》《第七王子》《被追放的转生重骑士》，可核对性更强"},
            "文类匹配": {"X": "分析", "Y": "分析", "note": "两组 content_type 均为分析，与 genre 一致"},
            "立场恰当": {"X": "整理者", "Y": "整理者",
                         "note": "两组都摆事实不站队；X「造型争议本身不构成烂片理由」判断更直接"},
            "结构适配": {"X": "中", "Y": "好",
                         "note": "策略要求「每层列出评论区正反观点与可核对的作品信息」；Y 逐层点名作品并给出正反两侧，X 的作品信息被泛化削弱"},
            "自然度": {"X": "中", "Y": "好",
                       "note": "X 句子密度高、嵌套长（「第7集又遭穿越者伏击、神子被操控」），读起来吃力；Y 更口语流畅"},
            "无假亲历/AI腔": {"X": "好", "Y": "好", "note": "两组都声明了信息边界；Y「只来自零星几个帖子」更明确"},
        },
        "reason": "Y 的作品可核对性、层次口语感、争议不站队三处占优；X 因回避作品名而在「可核对的作品信息」这一硬要求上失分。",
    },
]


def main() -> int:
    lines = []
    lines.append("# 阶段五 · 盲评记录（Round 1，揭盲前）\n\n")
    lines.append(f"生成时间：{utc_now()}\n\n")
    lines.append(
        "> 本记录在**未读取** `mapping_hidden_until_round2.json` 的情况下写成，"
        "判断只依据 X/Y 匿名正文与该案例的策略参数（genre/stance/fpp/structure）。\n"
    )
    wins = {"X": 0, "Y": 0, "tie": 0}
    for r in REVIEWS:
        wins[r["winner"]] = wins.get(r["winner"], 0) + 1
        lines.append(f"\n## {r['case_id']}\n\n")
        lines.append(
            f"- 策略：genre={r['genre']} / stance={r['stance']} / fpp={r['fpp']}\n"
        )
        lines.append(f"- **盲评胜出：{r['winner']}（差距：{r['margin']}）**\n\n")
        lines.append("| 维度 | X | Y | 观察 |\n|---|---|---|---|\n")
        for dim, v in r["dims"].items():
            lines.append(f"| {dim} | {v['X']} | {v['Y']} | {v['note']} |\n")
        lines.append(f"\n**理由**：{r['reason']}\n")
    lines.append("\n---\n\n## 盲评小计（揭盲前）\n\n")
    lines.append(f"- X 胜出：{wins['X']} 例\n")
    lines.append(f"- Y 胜出：{wins['Y']} 例\n")
    lines.append(f"- 平局：{wins['tie']} 例\n")

    BLIND_NOTES.parent.mkdir(parents=True, exist_ok=True)
    BLIND_NOTES.write_text("".join(lines), encoding="utf-8")
    write_json(
        BLIND / "round1_verdicts.json",
        {"verdicts": REVIEWS, "tally": wins, "created_at": utc_now()},
    )
    log(f"步骤 10b 完成：盲评记录已写入（X={wins['X']} / Y={wins['Y']} / tie={wins['tie']}）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
