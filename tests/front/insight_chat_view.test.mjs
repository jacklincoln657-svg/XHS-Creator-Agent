/**
 * 模块 C · P4：洞察聊天工作空间 · 前端逻辑测试（纯函数，无 DOM / 无网络）
 *
 * 运行：node --test tests/front/
 */
import test from 'node:test';
import assert from 'node:assert/strict';

import {
  buildInsightScopeBody,
  insightApi,
  INSIGHT_RESEARCH_PATH,
  INSIGHT_STAGE_LABEL,
  humanInsightProgress,
} from '../../static/js/insight_chat_core.js';

import {
  buildEvidenceOverlayModel,
  buildNoteOverlayModel,
  buildCommentContext,
  buildAttributionNote,
  reasonText,
  freshnessNotice,
  esc,
} from '../../static/js/evidence_view_models.js';

/* ── 洞察采集范围请求体（⭐ 必须清空创作字段）───────────────────── */

test('范围请求体：research_path 恒为 insight', () => {
  const body = buildInsightScopeBody('想了解独居青年的困扰', {});
  assert.equal(body.research_path, INSIGHT_RESEARCH_PATH);
  assert.equal(body.research_path, 'insight');
});

test('范围请求体：⭐ 显式清空账号与创作参考档案', () => {
  const body = buildInsightScopeBody('x', {});
  assert.equal(body.account_id, null);
  assert.equal(body.creator_reference_profile_id, null);
  assert.equal(body.creator_reference_version, null);
});

test('范围请求体：⭐ CreatorMemory 三件套一律关闭', () => {
  const body = buildInsightScopeBody('x', {});
  assert.equal(body.use_creator_memory, false);
  assert.equal(body.selected_memory_ids, null);
  assert.equal(body.current_direction_ids, null);
});

test('范围请求体：⭐ 不含任何创作专属字段', () => {
  const body = buildInsightScopeBody('x', {});
  for (const bad of [
    'creator_experience',
    'allow_fictional_experience',
    'intent_pack',
    'selected_opportunity',
    'material_selection',
    'research_findings_selection',
  ]) {
    assert.equal(body[bad], undefined, `范围请求体不应含创作字段：${bad}`);
  }
});

test('范围请求体：user_query 去空白', () => {
  assert.equal(buildInsightScopeBody('  看看隔音  ', {}).user_query, '看看隔音');
  assert.equal(buildInsightScopeBody('', {}).user_query, '');
});

test('范围请求体：target_count 可覆盖，非法值回落默认', () => {
  assert.equal(buildInsightScopeBody('x', {}, { targetCount: 30 }).target_count, 30);
  assert.equal(buildInsightScopeBody('x', {}, { targetCount: -1 }).target_count, 20);
  assert.equal(buildInsightScopeBody('x', {}, { targetCount: 'abc' }).target_count, 20);
});

/* ── 洞察 API（⛔ 不得含创作端点）──────────────────────────────── */

test('洞察 API：只暴露洞察需要的端点', () => {
  const keys = Object.keys(insightApi).sort();
  // ⚠️ **P4 更新**：P1 的清单已过时。P4 修复真实链路时新增了三个
  //    **洞察专属**端点（都是洞察路径必需的，且都不属于创作语义）：
  //    · `patchSession`  —— A3：brief 必须落盘到服务端（否则报告出不来）
  //    · `appendMessage`  —— A8：首条用户消息必须真实落盘（否则刷新即丢）
  //    · `insightHistory` —— A9：洞察专属历史列表（创作会话不会混进来）
  assert.deepEqual(keys, [
    'appendMessage',
    'createPreview',
    'createRun',
    'createSession',
    'getResearchReport',
    'getRun',
    'getSession',
    'insightChat',
    'insightHistory',
    'patchSession',
    'runInsightResearch',
    'syncRunMaterials',
  ]);
});

test('洞察 API：⛔ 不含创作专属端点', () => {
  for (const bad of [
    'createHandoff', 'resolveHandoff', 'saveMaterialSelection',
    'runResearchTopics', 'updateIntentPack', 'selectDirection',
  ]) {
    assert.equal(insightApi[bad], undefined, `洞察 API 出现了创作端点：${bad}`);
  }
});

/* ── 阶段文案（洞察自有）───────────────────────────────────────── */

test('洞察阶段文案：自有映射，不复用创作 STAGE_LABEL', () => {
  assert.equal(INSIGHT_STAGE_LABEL.created, '已创建');
  assert.equal(INSIGHT_STAGE_LABEL.evidence_ready, '洞察报告已生成');
  assert.equal(INSIGHT_STAGE_LABEL.brief_ready, '研究问题已明确');
});

/* ── 采集进度文案 ──────────────────────────────────────────────── */

test('采集进度：运行中提示正在检索', () => {
  assert.ok(humanInsightProgress({ status: 'running' }).includes('检索'));
});

test('采集进度：运行中带已找到条数', () => {
  const s = humanInsightProgress({ status: 'running', progress: { recalled: 12 } });
  assert.ok(s.includes('12'));
});

test('采集进度：完成提示条数', () => {
  assert.ok(humanInsightProgress({ status: 'done', count: 8 }).includes('8'));
});

test('采集进度：失败提示可重试', () => {
  assert.ok(humanInsightProgress({ status: 'failed' }).length > 0);
});

test('采集进度：未知状态兜底不抛异常', () => {
  assert.ok(humanInsightProgress(null).length > 0);
  assert.ok(humanInsightProgress({}).length > 0);
});

/* ══ 共享纯函数（方案 B）══════════════════════════════════════════
   ⚠️ 这些函数**创作页与洞察页共用** ⇒ 行为必须稳定。
   ═══════════════════════════════════════════════════════════════ */

test('esc：HTML 特殊字符被转义', () => {
  assert.equal(esc('<b>&"</b>'), '&lt;b&gt;&amp;&quot;&lt;/b&gt;');
});

test('esc：空值与假值 ⇒ 空串（与创作页原实现一致）', () => {
  assert.equal(esc(null), '');
  assert.equal(esc(undefined), '');
  assert.equal(esc(0), '');
  assert.equal(esc(false), '');
});

test('证据浮层：未命中 ⇒ 失败态 + 可读原因', () => {
  const m = buildEvidenceOverlayModel({ matched: false, reason: 'bundle_missing' }, {});
  assert.equal(m.state, 'failed');
  assert.ok(m.failureReason.includes('材料'));
});

test('证据浮层：正文证据 ⇒ 完整正文 + 摘录高亮', () => {
  const m = buildEvidenceOverlayModel(
    { matched: true, kind: 'body', source_text: '今天天气很好', excerpt: '天气很好' },
    {}
  );
  assert.equal(m.state, 'ready');
  assert.equal(m.text, '今天天气很好');
  assert.equal(m.highlight, '天气很好');
  assert.equal(m.comments.length, 0);
});

test('证据浮层：评论证据 ⇒ 命中 + 上下文', () => {
  const m = buildEvidenceOverlayModel(
    {
      matched: true,
      kind: 'comment',
      source_text: '命中的那条',
      before: ['前1', '前2', '前3'],
      after: ['后1', '后2', '后3'],
    },
    {}
  );
  // 命中 + 前后各 ≤2
  assert.equal(m.comments.length, 5);
  assert.equal(m.comments[0].matched, false);
  assert.equal(m.comments[2].matched, true);
  assert.equal(m.comments[2].text, '命中的那条');
});

test('证据浮层：归属未核验 ⇒ 必须给出边界说明', () => {
  const m = buildEvidenceOverlayModel(
    { matched: true, kind: 'comment', source_text: 'x', capabilities: { attribution_verified: false } },
    {}
  );
  assert.ok(m.boundaryNote.length > 0);
});

test('证据浮层：归属已核验 ⇒ 不加边界说明', () => {
  const m = buildEvidenceOverlayModel(
    {
      matched: true, kind: 'comment', source_text: 'x',
      capabilities: { attribution_verified: true, comment_ids_preserved: true },
    },
    {}
  );
  assert.equal(m.boundaryNote, '');
});

test('评论上下文：命中恒在中间，前后各 ≤2', () => {
  const ctx = buildCommentContext({
    source_text: 'HIT', before: ['a', 'b', 'c', 'd'], after: ['e', 'f', 'g'],
  });
  assert.equal(ctx.length, 5);
  assert.equal(ctx.filter((c) => c.matched).length, 1);
});

test('材料浮层：无评论 ⇒ 标记空集合', () => {
  const m = buildNoteOverlayModel({ note_id: 'n1', title: 'T', comments: [] });
  assert.equal(m.commentsEmpty, true);
  assert.equal(m.comments.length, 0);
});

test('归属说明：collected_only 口径文案不同', () => {
  const a = buildAttributionNote({ scope: 'collected_only' });
  const b = buildAttributionNote({});
  assert.notEqual(a, b);
  assert.ok(a.includes('子集'));
});

test('下钻失败原因：已知原因可读，未知原因有兜底', () => {
  assert.ok(reasonText('ambiguous_match').length > 0);
  assert.ok(reasonText('bundle_missing').length > 0);
  assert.ok(reasonText('excerpt_not_located').length > 0);
  assert.ok(reasonText('whatever').length > 0);
});

test('新鲜度：fresh ⇒ 无提示且可确认', () => {
  const n = freshnessNotice('fresh');
  assert.equal(n.text, '');
  assert.equal(n.canConfirm, true);
});

test('新鲜度：stale / unknown ⇒ 有提示且不可确认', () => {
  assert.equal(freshnessNotice('stale').canConfirm, false);
  assert.equal(freshnessNotice('unknown').canConfirm, false);
  assert.equal(freshnessNotice(undefined).canConfirm, false);
});
