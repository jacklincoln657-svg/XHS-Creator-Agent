/**
 * S8 批次 4.5 · M2-f：材料按「与当前方向相关度」分组。
 *
 * ⚠️ 问题：摸底阶段关键词是**泛**的 ⇒ 第一轮采回一批与最终方向无关的
 *    泛池材料；混在一起显示 ⇒ 用户以为"22 篇都相关"，而方向卡说"仅 1 篇"
 *    ⇒ **观感矛盾**。
 *
 * ⚠️ 口径：**硬关键词命中**（作品名），不做模糊匹配。
 *    ⚠️ 模糊口径会被"解谜/氛围"这类泛词污染，反而分不开。
 *
 * ⚠️ **只改呈现，不改采集** ⇒ 泛池材料仍保留、可点开、可勾选。
 */

import test from 'node:test';
import assert from 'node:assert/strict';

import {
  extractWorkKeys,
  collectDirectionKeys,
  isMaterialOnTopic,
  groupMaterialsByTopic,
} from '../../static/js/topic_research_core.js';

// ── ① 作品名提取 ───────────────────────────────────────────────────

test('extractWorkKeys 从书名号取作品名', () => {
  const k = extractWorkKeys('《小小梦魇2》');
  assert.ok(k.includes('小小梦魇2'));
  // ⚠️ 必须同时给出「去掉数字」的基干（匹配《小小梦魇3》这类）
  assert.ok(k.includes('小小梦魇'));
});

test('extractWorkKeys 去掉数字与常见后缀', () => {
  const k = extractWorkKeys('《小小梦魇2》评测');
  assert.ok(k.includes('小小梦魇'));
});

test('extractWorkKeys 取英文作品名', () => {
  const k = extractWorkKeys('Little Nightmares 2 评测');
  assert.ok(k.some((x) => /little nightmares/i.test(x)));
});

test('extractWorkKeys 过滤英文虚词', () => {
  const k = extractWorkKeys('Steam game review is good');
  assert.equal(k.length, 0);
});

test('extractWorkKeys 空输入返回空', () => {
  assert.deepEqual(extractWorkKeys(''), []);
  assert.deepEqual(extractWorkKeys('   '), []);
});

// ── ② 方向关键词收集 ───────────────────────────────────────────────

test('collectDirectionKeys 来自 brief.subject / title / goal', () => {
  const keys = collectDirectionKeys({
    research_brief: {
      subject: '《小小梦魇2》',
      task_goal: '研究《小小梦魇2》在暗黑童话氛围向的解谜设计亮点',
    },
    intent_pack: { confirmed_title: '暗黑童话氛围向的冷门优质解谜' },
    user_goal_raw: '走查：《小小梦魇2》暗黑童话氛围向的冷门优质解谜',
  });
  assert.ok(keys.includes('小小梦魇'));
  assert.ok(keys.includes('小小梦魇2'));
});

test('collectDirectionKeys 无 session 返回空', () => {
  assert.deepEqual(collectDirectionKeys(null), []);
  assert.deepEqual(collectDirectionKeys({}), []);
});

// ── ③ 单篇判定 ─────────────────────────────────────────────────────

test('isMaterialOnTopic 标题命中即相关', () => {
  assert.equal(isMaterialOnTopic({ title: '后劲太大！小小梦魇2 玩完直接emo' }, ['小小梦魇']), true);
});

test('isMaterialOnTopic 正文命中即相关', () => {
  assert.equal(isMaterialOnTopic({ title: '合集', content: '里面有小小梦魇2' }, ['小小梦魇']), true);
});

test('isMaterialOnTopic 不命中即无关', () => {
  assert.equal(isMaterialOnTopic({ title: 'Steam新作！画风超唯美的日系RPG恐游' }, ['小小梦魇']), false);
});

test('isMaterialOnTopic 无关键词 ⇒ 不分组（全部相关）', () => {
  assert.equal(isMaterialOnTopic({ title: '任意' }, []), true);
});

test('isMaterialOnTopic 无标题无正文 ⇒ 不判定', () => {
  assert.equal(isMaterialOnTopic({}, ['小小梦魇']), true);
});

// ── ④ 分组 ─────────────────────────────────────────────────────────

const SESSION = {
  research_brief: { subject: '《小小梦魇2》' },
  intent_pack: { confirmed_title: '暗黑童话氛围向的冷门优质解谜' },
  user_goal_raw: '《小小梦魇2》',
};

test('groupMaterialsByTopic 把无关的挑出去', () => {
  const g = groupMaterialsByTopic(
    [
      { title: '💖Steam｜女生宝藏游戏合集', content: '含小小梦魇2' },
      { title: 'Steam新作！画风超唯美的日系RPG恐游' },
      { title: '后劲太大！小小梦魇2 玩完直接emo' },
    ],
    SESSION,
  );
  assert.equal(g.onTopic.length, 2);
  assert.equal(g.offTopic.length, 1);
  assert.ok(g.offTopic[0].title.includes('日系RPG'));
});

test('groupMaterialsByTopic 无关键词 ⇒ 全在 onTopic', () => {
  const g = groupMaterialsByTopic([{ title: 'x' }], {});
  assert.equal(g.onTopic.length, 1);
  assert.equal(g.offTopic.length, 0);
});

test('groupMaterialsByTopic 空材料返回空', () => {
  const g = groupMaterialsByTopic([], SESSION);
  assert.equal(g.onTopic.length, 0);
  assert.equal(g.offTopic.length, 0);
});

test('groupMaterialsByTopic 不修改原数组', () => {
  const src = [{ title: 'a' }, { title: 'b' }];
  const copy = src.slice();
  groupMaterialsByTopic(src, SESSION);
  assert.deepEqual(src, copy);
});

// ── ⑤ 采集关键词（覆盖中英文别名）───────────────────────────────

test('collectDirectionKeys 从采集关键词取作品名（中英文别名）', () => {
  const keys = collectDirectionKeys(
    { research_brief: { subject: '《小小梦魇2》' } },
    ['Little Nightmares 2 暗黑童话', '小小梦魇2 解谜 关卡设计'],
  );
  // ⚠️ 英文别名必须提取到（否则英文标题的笔记会被误判成泛池）
  assert.ok(keys.some((k) => /little nightmares/i.test(k)));
  assert.ok(keys.includes('小小梦魇'));
});

test('collectDirectionKeys 采集关键词**不整句**入表（泛词污染）', () => {
  const keys = collectDirectionKeys(
    { research_brief: { subject: '《小小梦魇2》' } },
    ['Steam 冷门神作', 'Steam 被低估的游戏'],
  );
  // ⚠️ "Steam 冷门神作" 整句入表 ⇒ "Steam" 命中所有 Steam 笔记 ⇒ 泛池全被误判
  assert.equal(keys.indexOf('Steam 冷门神作'), -1);
  assert.equal(keys.indexOf('Steam'), -1);
});

test('groupMaterialsByTopic 用采集关键词把英文标题判为相关', () => {
  const g = groupMaterialsByTopic(
    [
      { title: 'Little nightmares 2' },
      { title: 'Steam新作！画风超唯美的日系RPG恐游' },
    ],
    { research_brief: { subject: '《小小梦魇2》' } },
    ['Little Nightmares 2 暗黑童话'],
  );
  assert.equal(g.onTopic.length, 1);
  assert.equal(g.offTopic.length, 1);
  assert.ok(/Little nightmares/.test(g.onTopic[0].title));
});
