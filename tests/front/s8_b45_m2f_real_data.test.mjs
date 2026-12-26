/**
 * S8 批次 4.5 · M2-f：**真实数据**回归夹具（自包含）。
 *
 * ⚠️ 为什么单独一个文件：M2-f 的分组口径必须用**真实 S1 的 26 篇材料**验证过
 *    —— 人工标注 15 篇相关 / 9 篇泛池 ⇒ 准确率 100%。
 *    ⚠️ 这份夹具**自包含**（不依赖 data/debug 下的临时 json）⇒ 可长期回归。
 *
 * ⚠️ 标注依据（人工）：
 *   · 泛池（9 篇）= 摸底第一轮「Steam 冷门神作」搜回来的**别的游戏**笔记
 *   · 相关（15 篇）= 唯一点名小小梦魇2 的那篇合集 + 定向采集回来的 14 篇
 */

import test from 'node:test';
import assert from 'node:assert/strict';

import { groupMaterialsByTopic } from '../../static/js/topic_research_core.js';

// ── S1 真实材料（26 篇；run① 10 篇 + run② 8 篇 + run③ 8 篇）──────────
const ITEMS = [
  // ── run①：摸底第一轮（泛关键词「Steam 冷门神作」）────────────────
  { title: '🌍像旅游一样的游戏🗺️Steam清单已码好🏝️', content: '刺客信条、荒野大镖客2…' },
  { title: 'Steam新作！👻画风超唯美的日系RPG恐游', content: '日系RPG生存恐怖' },
  { title: 'Steam新游推荐🌆沙盒建造➕温馨治愈🏮', content: '沙盒建造' },
  { title: '我的独立游戏《紫灯》Steam商店页公布了！', content: '独立游戏自荐' },
  { title: '中式恐怖游戏|《阴沟》正式上线 Steam！', content: '中式恐怖' },
  { title: '💖Steam｜女生宝藏游戏合集', content: '🌑小小梦魇 2 暗黑童话向冒险，氛围感拉满，剧情很有深度。' },
  { title: '快乐清单！30款Steam10元以内宝藏游戏推荐', content: '10元以内' },
  { title: 'Steam新游 | 美术封神！双宇宙侦探解谜', content: '双宇宙侦探解谜' },
  { title: '【Steam独游】虫吃掉语言，死者找回名字', content: '文字解谜' },
  { title: 'Steam新品节｜46款宝藏新游试玩清单大整理', content: '新品节清单' },
  // ── run②：定向采集（小小梦魇2）─────────────────────────────────
  { title: '摸摸小小梦魇小六私设', content: '同人' },
  { title: '六儿啊心里有啥事跟哥说道说道呗', content: '#小小梦魇' },
  { title: '小小梦魇全家福', content: '同人' },
  { title: '小小梦魇3部曲都玩完了（无剧透）', content: '通关' },
  { title: 'Little nightmares 2', content: '英文标题' },
  { title: '后劲太大！小小梦魇2 玩完直接emo', content: '结局后劲' },
  { title: '技术探究 | 小小梦魇的幽闭光影法则', content: '光影技术' },
  { title: '小小梦魇2海报设计', content: '海报' },
  // ── run③：定向采集（小小梦魇2）─────────────────────────────────
  { title: '摸摸小小梦魇小六私设', content: '同人' },
  { title: '《最后的晚餐》—"你们当中有人背叛了我"', content: '这张图的灵魂在于小六必须占犹大的位置#小小梦魇 #小小梦魇2 #小小梦魇3 #生灵重塑' },
  { title: '小小梦魇', content: '游戏' },
  { title: '小小梦魇2海报设计', content: '海报' },
  { title: '小小梦魇 | 比游戏情节更可怕的，是人心', content: '心理惊悚' },
  { title: '小小梦魇x闪魂联动强强联手🔥', content: '联动' },
  { title: '《小小梦魇3》第二个追加章节海岸已上线', content: 'DLC' },
  { title: '《小小梦魇2》里的怪物，我都见过', content: '怪物图鉴' },
];

// ⚠️ 人工标注：**相关**的 15 篇（唯一点名的那篇合集 + 定向采集 14 篇）
// ⚠️ `content` 用**真实正文**（两篇同人文靠正文里的「#小小梦魇」标签判定相关）
const RELATED = new Set([
  '💖Steam｜女生宝藏游戏合集',
  '摸摸小小梦魇小六私设',
  '六儿啊心里有啥事跟哥说道说道呗',
  '小小梦魇全家福',
  '小小梦魇3部曲都玩完了（无剧透）',
  'Little nightmares 2',
  '后劲太大！小小梦魇2 玩完直接emo',
  '技术探究 | 小小梦魇的幽闭光影法则',
  '小小梦魇2海报设计',
  '《最后的晚餐》—"你们当中有人背叛了我"',
  '小小梦魇',
  '小小梦魇 | 比游戏情节更可怕的，是人心',
  '小小梦魇x闪魂联动强强联手🔥',
  '《小小梦魇3》第二个追加章节海岸已上线',
  '《小小梦魇2》里的怪物，我都见过',
]);

const SESSION = {
  research_brief: { subject: '《小小梦魇2》' },
  intent_pack: { confirmed_title: '暗黑童话氛围向的冷门优质解谜' },
  user_goal_raw: '走查：《小小梦魇2》暗黑童话氛围向的冷门优质解谜',
};

const CRAWL_KEYWORDS = [
  'Steam 冷门神作', 'Steam 被低估的游戏', 'Steam 小众宝藏游戏推荐',
  'Steam 冷门但好玩的游戏', 'Steam 隐藏神作 安利', 'Steam 低知名度 高口碑 游戏',
  '小小梦魇2 氛围 美术', '小小梦魇2 解谜 关卡设计', '小小梦魇2 玩家评价 口碑',
  'Little Nightmares 2 暗黑童话', '小小梦魇2 独立游戏 推荐', '小小梦魇2 剧情 解析',
];

test('M2-f 真实数据：26 篇分组准确率 100%', () => {
  const g = groupMaterialsByTopic(ITEMS, SESSION, CRAWL_KEYWORDS);
  const onTitles = new Set(g.onTopic.map((x) => x.title));
  const offTitles = new Set(g.offTopic.map((x) => x.title));

  const errors = [];
  ITEMS.forEach((it) => {
    const inOn = onTitles.has(it.title);
    const rel = RELATED.has(it.title);
    if (inOn !== rel) errors.push(`${inOn ? '误判相关' : '误判泛池'}：${it.title}`);
  });
  assert.deepEqual(errors, [], `分组错误：\n${errors.join('\n')}`);
  assert.equal(g.onTopic.length + g.offTopic.length, ITEMS.length);
});

test('M2-f 真实数据：英文标题的笔记判为相关（不误判泛池）', () => {
  const g = groupMaterialsByTopic(ITEMS, SESSION, CRAWL_KEYWORDS);
  assert.ok(
    g.onTopic.some((x) => x.title === 'Little nightmares 2'),
    '英文标题的笔记必须判为相关',
  );
});

test('M2-f 真实数据：Steam 泛池笔记判为泛池', () => {
  const g = groupMaterialsByTopic(ITEMS, SESSION, CRAWL_KEYWORDS);
  const offTitles = g.offTopic.map((x) => x.title);
  assert.ok(offTitles.some((x) => x.includes('日系RPG恐游')));
  assert.ok(offTitles.some((x) => x.includes('双宇宙侦探解谜')));
});
