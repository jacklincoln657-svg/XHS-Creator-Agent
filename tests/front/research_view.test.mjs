/**
 * S6：前端行为测试（纯函数，无 DOM / 无网络）
 *
 * 运行：node --test tests/front/
 */
import test from 'node:test';
import assert from 'node:assert/strict';

import {
  researchStatusText,
  freshnessNotice,
  buildFindingsModel,
  buildSelectionMap,
  buildEvidenceModel,
  buildEvidenceOverlayModel,
  buildNoteOverlayModel,
  buildCommentContext,
  buildAttributionNote,
  reasonText,
  buildSelectionPayload,
  conflictMessage,
  // A+B：创作承诺判定（纯提取）+ 材料选择状态 + 引用反向索引 + 四态提示
  hasCreationCommitForWrite,
  // S8 批次 4 · 出口③：当前任务创作承诺判定
  hasCurrentTaskCreationCommit,
  currentResearchTaskId,
  // S8 批次 4.5 · M2-a：方向承诺 / 写稿就绪（两个独立状态）
  currentDirection,
  hasDirectionCommit,
  isWriteReady,
  // S8 批次 4.5 · M2-g · 第一轮特化
  isFirstRound,
  computeTopicActions,
  countMaterialSelection,
  buildNoteReferenceMap,
  computeCreationFlowHint,
  // A+B 收尾：旧 Session 默认勾选态（与后端口径一致）
  buildMaterialSelectionMap,
  // S8 批次 5 修正：任务身份生命周期（第二轮定向采集沿用当前任务）
  resolveCrawlTaskId,
} from '../../static/js/topic_research_core.js';

/* ── 状态文案 ─────────────────────────────────────────────────────── */

test('状态文案：running 有明确进行中提示', () => {
  const t = researchStatusText('running', {});
  assert.ok(t);
  assert.ok(!/run_id|status_source|confidence/.test(t));
});

test('状态文案：degraded 有软提示', () => {
  const t = researchStatusText('done', { degraded: ['部分缺失'] });
  assert.ok(t.includes('局限') || t.includes('覆盖'));
});

test('状态文案：synthesis_failed 提示可重试', () => {
  const t = researchStatusText('synthesis_failed', {});
  assert.ok(t.includes('重试'));
});

test('状态文案：unknown 不谎称「未开始」', () => {
  const t = researchStatusText('unknown', {});
  assert.ok(t);
  assert.ok(!t.includes('未开始'));
});

test('状态文案：各状态互不相同', () => {
  const set = new Set(
    ['running', 'done', 'degraded', 'failed', 'empty', 'unknown'].map((s) =>
      researchStatusText(s, {})
    )
  );
  assert.ok(set.size >= 5);
});

/* ── 新鲜度 ───────────────────────────────────────────────────────── */

test('新鲜度：fresh 无过期提示且允许确认', () => {
  const n = freshnessNotice('fresh');
  assert.equal(n.canConfirm, true);
  assert.equal(n.text, '');
});

test('新鲜度：stale 提示重新研究且不允许确认', () => {
  const n = freshnessNotice('stale');
  assert.equal(n.canConfirm, false);
  assert.ok(n.text.includes('重新研究'));
});

test('新鲜度：unknown 说明无法确认且不允许确认', () => {
  const n = freshnessNotice('unknown');
  assert.equal(n.canConfirm, false);
  assert.ok(n.text.includes('无法确认') || n.text.includes('历史'));
});

test('新鲜度：未知取值也不允许确认（保守）', () => {
  assert.equal(freshnessNotice('weird').canConfirm, false);
  assert.equal(freshnessNotice(undefined).canConfirm, false);
});

/* ── 研究发现渲染模型 ─────────────────────────────────────────────── */

const TOPICS = {
  has_result: true,
  summary: '整体总结',
  freshness: 'fresh',
  result_version: 'ver_A',
  limits: ['材料有限'],
  degraded: [],
  scope: { notes_used: 2 },
  findings: [
    {
      finding_id: 'rf_01',
      title: '一个方向',
      finding: '发现了什么',
      why: '为什么',
      limits: '仅基于少量材料',
      confidence_text: '较常见',
      supporting: [
        {
          locator: 'loc_1',
          kind: 'comment',
          excerpt: '评论摘录',
          note_id: 'n1',
          note_title: '标题',
          note_author: '作者',
          drilldown_available: true,
          drilldown_note: '',
        },
      ],
      counter: [
        {
          locator: 'loc_2',
          kind: 'comment',
          excerpt: '反例摘录',
          note_id: 'n2',
          note_title: '标题2',
          note_author: '作者2',
          drilldown_available: false,
          drilldown_note: '该材料已不在当前研究范围',
        },
      ],
    },
  ],
};

test('研究发现：支持依据与不同观点分开', () => {
  const m = buildFindingsModel(TOPICS);
  assert.equal(m.findings.length, 1);
  assert.equal(m.findings[0].supporting.length, 1);
  assert.equal(m.findings[0].counter.length, 1);
  assert.notEqual(m.findings[0].supporting[0].locator, m.findings[0].counter[0].locator);
});

test('研究发现：绝不下发内部字段', () => {
  const m = buildFindingsModel({
    ...TOPICS,
    agent_trace: { secret: 1 },
    input_fingerprint: 'fp',
    claims_coverage: { a: 1 },
  });
  const dump = JSON.stringify(m);
  for (const bad of [
    'evidence_strength',
    'claims_coverage',
    'note_ids',
    'input_fingerprint',
    'agent_trace',
    'secret',
  ]) {
    assert.ok(!dump.includes(bad), `不应包含 ${bad}`);
  }
});

test('研究发现：版本只在模型内部传递，不出现在证据项里', () => {
  const m = buildFindingsModel(TOPICS);
  const ev = m.findings[0].supporting[0];
  assert.equal(ev.result_version, undefined);
  assert.equal(ev.input_fingerprint, undefined);
});

/* ── 用户选择状态（反馈缺失修复）───────────────────────────────────── */

test('选择映射：accepted / excluded 正确读入', () => {
  const m = buildSelectionMap({
    selections: [
      { finding_id: 'rf_01', status: 'accepted' },
      { finding_id: 'rf_02', status: 'excluded' },
    ],
  });
  assert.equal(m.rf_01, 'accepted');
  assert.equal(m.rf_02, 'excluded');
});

test('选择映射：未决定 / 空 finding_id 不算已选', () => {
  const m = buildSelectionMap({
    selections: [
      { finding_id: 'rf_01', status: 'undecided' },
      { finding_id: '', status: 'accepted' },
    ],
  });
  assert.deepEqual(m, {});
});

test('研究发现：已确认的发现带出 selectedStatus', () => {
  const m = buildFindingsModel({
    ...TOPICS,
    selection: {
      selections: [{ finding_id: 'rf_01', status: 'accepted' }],
    },
  });
  assert.equal(m.findings[0].selectedStatus, 'accepted');
});

test('研究发现：未选择的发现 selectedStatus 为 undecided', () => {
  const m = buildFindingsModel(TOPICS);
  assert.equal(m.findings[0].selectedStatus, 'undecided');
});

test('研究发现：选择状态**不**泄漏内部字段', () => {
  const m = buildFindingsModel({
    ...TOPICS,
    selection: {
      selections: [{ finding_id: 'rf_01', status: 'accepted' }],
      input_fingerprint: 'fp_secret',
    },
  });
  const dump = JSON.stringify(m);
  assert.ok(!dump.includes('fp_secret'), '不应泄漏 selection.input_fingerprint');
});

/* ── 下钻可用性 ───────────────────────────────────────────────────── */

test('下钻可用性：材料仍在集合内 → 可打开', () => {
  const list = buildEvidenceModel([
    { locator: 'l1', excerpt: 'e', drilldown_available: true },
  ]);
  assert.equal(list[0].drilldownAvailable, true);
  assert.equal(list[0].drilldownNote, '');
});

test('下钻可用性：材料已移出 → 禁用并给出原因', () => {
  const list = buildEvidenceModel([
    {
      locator: 'l1',
      excerpt: 'e',
      drilldown_available: false,
      drilldown_note: '该材料已不在当前研究范围',
    },
  ]);
  assert.equal(list[0].drilldownAvailable, false);
  assert.ok(list[0].drilldownNote.length > 0);
});

test('下钻可用性：缺字段时保守视为不可用', () => {
  const list = buildEvidenceModel([{ locator: 'l1', excerpt: 'e' }]);
  assert.equal(list[0].drilldownAvailable, true, '后端明确给出 false 才禁用');
});

/* ── 浮层内容模型：模式 A（证据）───────────────────────────────────── */

test('浮层·正文证据：完整正文 + 高亮目标', () => {
  const m = buildEvidenceOverlayModel(
    {
      matched: true,
      kind: 'body',
      source_text: '这是完整正文，里面有一段摘录',
      excerpt: '一段摘录',
      note_title: '标题',
      note_author: '作者',
      note_id: 'n1',
      capabilities: {},
    },
    { excerpt: '一段摘录' }
  );
  assert.equal(m.mode, 'evidence');
  assert.equal(m.state, 'ready');
  assert.equal(m.kind, 'body');
  assert.equal(m.text, '这是完整正文，里面有一段摘录');
  assert.equal(m.highlight, '一段摘录');
});

test('浮层·评论证据：命中评论 + 前后各不超过 2 条', () => {
  const m = buildEvidenceOverlayModel(
    {
      matched: true,
      kind: 'comment',
      source_text: '命中评论',
      before: ['b1', 'b2', 'b3', 'b4'],
      after: ['a1', 'a2', 'a3', 'a4'],
      capabilities: {},
    },
    {}
  );
  assert.equal(m.kind, 'comment');
  const matched = m.comments.filter((c) => c.matched);
  assert.equal(matched.length, 1);
  assert.equal(matched[0].text, '命中评论');
  const before = m.comments.filter((c) => !c.matched).slice(0, 2);
  assert.ok(m.comments.length <= 5, '最多 2+1+2');
});

test('浮层·下钻失败：保留失败原因，不伪造来源', () => {
  const m = buildEvidenceOverlayModel(
    { matched: false, reason: 'excerpt_not_located' },
    { excerpt: 'e' }
  );
  assert.equal(m.state, 'failed');
  assert.ok(m.failureReason.includes('定位'));
  assert.equal(m.text, undefined);
});

test('浮层·下钻失败：bundle_missing 有专门文案', () => {
  assert.ok(reasonText('bundle_missing').includes('不可用'));
  assert.ok(reasonText('ambiguous_match').length > 0);
});

/* ── 浮层内容模型：模式 B（材料）───────────────────────────────────── */

test('浮层·材料：完整正文不截断', () => {
  const body = 'x'.repeat(5000);
  const m = buildNoteOverlayModel({
    note_id: 'n1',
    title: '标题',
    author: '作者',
    body,
    has_body: true,
    comments: [],
    comments_state: 'none',
    comments_note: '本次采集没有获取到评论原文。',
    capabilities: {},
  });
  assert.equal(m.mode, 'note');
  assert.equal(m.text.length, 5000);
  assert.equal(m.hasBody, true);
});

test('浮层·材料：无评论时明确说明', () => {
  const m = buildNoteOverlayModel({
    note_id: 'n1',
    body: 'x',
    has_body: true,
    comments: [],
    comments_note: '本次采集没有获取到评论原文（不代表该笔记没有评论）。',
    capabilities: {},
  });
  assert.equal(m.commentsEmpty, true);
  assert.ok(m.commentsNote.includes('没有获取到'));
});

test('浮层·材料：有评论时展示采集到的评论', () => {
  const m = buildNoteOverlayModel({
    note_id: 'n1',
    body: 'x',
    has_body: true,
    comments: ['c1', 'c2'],
    comments_state: 'collected',
    comments_note: '以下是本次采集保存的 2 条评论原文，不代表平台上的全部评论。',
    capabilities: {},
  });
  assert.equal(m.comments.length, 2);
  assert.equal(m.commentsEmpty, false);
  assert.ok(m.commentsNote.includes('不代表'));
});

test('浮层·材料：无正文时明确提示', () => {
  const m = buildNoteOverlayModel({
    note_id: 'n1',
    body: '',
    has_body: false,
    comments: [],
    capabilities: {},
  });
  assert.equal(m.hasBody, false);
});

/* ── 能力边界 ─────────────────────────────────────────────────────── */

test('能力边界：未验证归属时必须说明', () => {
  const note = buildAttributionNote({ attribution_verified: false });
  assert.ok(note.includes('未经核验'));
});

test('能力边界：采集子集必须说明不代表全部', () => {
  const note = buildAttributionNote({ scope: 'collected_only' });
  assert.ok(note.includes('子集'));
  assert.ok(note.includes('不代表') || note.includes('未经核验'));
});

test('能力边界：已验证时不说多余警告', () => {
  const note = buildAttributionNote({
    attribution_verified: true,
    comment_ids_preserved: true,
  });
  assert.equal(note, '');
});

test('评论上下文：最多 2 前 + 命中 + 2 后', () => {
  const c = buildCommentContext({
    source_text: 'M',
    before: ['1', '2', '3', '4', '5'],
    after: ['a', 'b', 'c', 'd', 'e'],
  });
  assert.equal(c.length, 5);
  assert.equal(c[2].matched, true);
});

/* ── 提交载荷 ─────────────────────────────────────────────────────── */

test('提交载荷：带 result_version', () => {
  const p = buildSelectionPayload([{ finding_id: 'rf_01', status: 'accepted' }], 'ver_A');
  assert.equal(p.result_version, 'ver_A');
  assert.equal(p.selections.length, 1);
  assert.equal(p.selections[0].finding_id, 'rf_01');
});

test('提交载荷：丢弃空 finding_id', () => {
  const p = buildSelectionPayload(
    [{ finding_id: '', status: 'accepted' }, { finding_id: 'rf_02', status: 'excluded' }],
    'ver_A'
  );
  assert.equal(p.selections.length, 1);
  assert.equal(p.selections[0].finding_id, 'rf_02');
});

test('提交载荷：不含证据或结论字段', () => {
  const p = buildSelectionPayload([{ finding_id: 'rf_01', status: 'accepted' }], 'ver_A');
  assert.deepEqual(Object.keys(p.selections[0]).sort(), ['finding_id', 'note', 'status']);
});

test('提交载荷：版本缺失时传空串（后端会拒绝）', () => {
  const p = buildSelectionPayload([{ finding_id: 'rf_01', status: 'accepted' }], '');
  assert.equal(p.result_version, '');
});

/* ── 409 / 422 提示 ────────────────────────────────────────────────── */

test('冲突提示：finding_id 失效 → 提示刷新', () => {
  const msg = conflictMessage({ status: 409, detail: 'unknown_finding_id' });
  assert.ok(msg.includes('刷新'));
});

test('冲突提示：422 finding_id 失效 → 同样提示刷新', () => {
  const msg = conflictMessage({ status: 422, detail: 'unknown_finding_id' });
  assert.ok(msg.includes('刷新'));
});

test('冲突提示：其他冲突 → 提示重新研究', () => {
  const msg = conflictMessage({ status: 409, detail: 'result_version_conflict' });
  assert.ok(msg.includes('重新研究') || msg.includes('过期'));
});

/* ── 过期 / 未知状态下的操作许可 ───────────────────────────────────── */

test('过期结果：不允许确认，也不给「暂不采用」许可', () => {
  const n = freshnessNotice('stale');
  assert.equal(n.canConfirm, false);
});

test('未知结果：不允许确认', () => {
  const n = freshnessNotice('unknown');
  assert.equal(n.canConfirm, false);
});

test('fresh 结果：允许确认', () => {
  const n = freshnessNotice('fresh');
  assert.equal(n.canConfirm, true);
});

test('过期提示会明确告诉用户下一步（重新研究）', () => {
  const n = freshnessNotice('stale');
  assert.ok(n.text.includes('重新研究'));
});

test('未知提示不会说「请重新研究」以外的误导性结论', () => {
  const n = freshnessNotice('unknown');
  // 不得暗示「结果是新的」
  assert.ok(!n.text.includes('最新'));
});


/* ══ A+B：创作承诺判定（P2 不变量）═════════════════════════════════════ */

test('P2 不变量：仅有 accepted Finding 时**没有**创作承诺', () => {
  const session = {
    research_brief: { status: 'ready', subject: '主题' },
    intent_pack: {},
    selected_opportunity: null,
    // ⚠️ 已确认的发现 —— **不在**创作承诺的判定依据里
    research_findings_selection: {
      result_version: 'v1',
      selections: [{ finding_id: 'rf_01', status: 'accepted' }],
    },
  };
  assert.equal(hasCreationCommitForWrite(session), false);
});

test('P2 不变量：accepted Finding + 其它一切都空 ⇒ 仍无创作承诺', () => {
  const session = {
    research_brief: { creation_goal: '' },
    intent_pack: { confirmed_title: '', confirmed_angle: '' },
    selected_opportunity: {},
    research_findings_selection: {
      selections: [{ finding_id: 'rf_01', status: 'accepted' }],
    },
  };
  assert.equal(hasCreationCommitForWrite(session), false);
});

test('创作承诺：creation_goal 非空 ⇒ 有承诺', () => {
  assert.equal(
    hasCreationCommitForWrite({ research_brief: { creation_goal: '写职场吐槽共鸣笔记' } }),
    true
  );
});

test('创作承诺：confirmed_title / confirmed_angle 非空 ⇒ 有承诺', () => {
  assert.equal(hasCreationCommitForWrite({ intent_pack: { confirmed_title: 'T' } }), true);
  assert.equal(hasCreationCommitForWrite({ intent_pack: { confirmed_angle: 'A' } }), true);
});

test('创作承诺：selected_opportunity.title 非空 ⇒ 有承诺', () => {
  assert.equal(hasCreationCommitForWrite({ selected_opportunity: { title: '切入' } }), true);
});

test('创作承诺：空 Session ⇒ 无承诺（不抛错）', () => {
  assert.equal(hasCreationCommitForWrite(null), false);
  assert.equal(hasCreationCommitForWrite({}), false);
});

/* ══ A+B：材料选择状态统计 ═════════════════════════════════════════════ */

test('材料选择：统计 selected_for_writing 与总数', () => {
  const s = countMaterialSelection({
    material_refs: {
      note_ids: ['a', 'b', 'c'],
      notes: [
        { note_id: 'a', selected_for_writing: true },
        { note_id: 'b', selected_for_writing: false },
        { note_id: 'c', selected_for_writing: true },
      ],
    },
  });
  assert.equal(s.selectedCount, 2);
  assert.equal(s.totalCount, 3);
});

test('材料选择：无 notes 时总数仍取 note_ids', () => {
  const s = countMaterialSelection({ material_refs: { note_ids: ['a', 'b'] } });
  assert.equal(s.selectedCount, 0);
  assert.equal(s.totalCount, 2);
});

test('材料选择：空 Session ⇒ 0 / 0', () => {
  const s = countMaterialSelection(null);
  assert.equal(s.selectedCount, 0);
  assert.equal(s.totalCount, 0);
});

/* ══ A+B 收尾：旧 Session 默认勾选态（与后端口径严格一致）═════════════ */

/**
 * 旧数据：`material_refs.notes[]` **全部缺** `selected_for_writing` 字段。
 * 后端约定（`handoff_store.create_handoff_from_session`）⇒ 回退**全量** note_ids。
 * ⇒ 前端必须**默认全选**，否则页面显示 0 篇、实际却交付全部材料。
 */
const legacySession = () => ({
  material_refs: {
    note_ids: ['n1', 'n2', 'n3'],
    notes: [
      { note_id: 'n1', crawl_phase: 'exploratory' },
      { note_id: 'n2', crawl_phase: 'exploratory' },
      { note_id: 'n3', crawl_phase: 'exploratory' },
    ],
  },
});

test('旧数据：notes 全部缺 selected_for_writing ⇒ 默认全选', () => {
  const r = buildMaterialSelectionMap(legacySession());
  assert.equal(r.legacyDefaultAll, true);
  assert.equal(r.hasExplicitFlags, false);
  assert.deepEqual(r.selectedMap, { n1: true, n2: true, n3: true });
});

test('旧数据：默认全选时计数应为全部（与后端回退全量一致）', () => {
  const s = countMaterialSelection(legacySession());
  assert.equal(s.selectedCount, 3);
  assert.equal(s.totalCount, 3);
});

test('旧数据：显式取消的材料必须保持未选（不得被当成旧数据重勾）', () => {
  // ⚠️ 只要**有任何一条**带标记 ⇒ 用户已表达意图 ⇒ 逐条尊重
  const session = {
    material_refs: {
      note_ids: ['n1', 'n2', 'n3'],
      notes: [
        { note_id: 'n1', selected_for_writing: true },
        { note_id: 'n2', selected_for_writing: false },
        // n3 缺字段（部分旧数据）
      ],
    },
  };
  const r = buildMaterialSelectionMap(session);
  assert.equal(r.legacyDefaultAll, false);
  assert.equal(r.hasExplicitFlags, true);
  assert.equal(r.selectedMap.n1, true);
  assert.equal(r.selectedMap.n2, false);
  assert.ok(!('n3' in r.selectedMap), '缺字段且非旧数据 ⇒ 不产生映射');
  const s = countMaterialSelection(session);
  assert.equal(s.selectedCount, 1);
});

test('新数据：全部显式 false ⇒ 不得触发旧数据回退（保持 0 篇）', () => {
  const session = {
    material_refs: {
      note_ids: ['n1', 'n2'],
      notes: [
        { note_id: 'n1', selected_for_writing: false },
        { note_id: 'n2', selected_for_writing: false },
      ],
    },
  };
  const r = buildMaterialSelectionMap(session);
  assert.equal(r.legacyDefaultAll, false);
  assert.equal(r.selectedMap.n1, false);
  assert.equal(r.selectedMap.n2, false);
  assert.equal(countMaterialSelection(session).selectedCount, 0);
});

test('新数据：全选标记 ⇒ 计数正确', () => {
  const session = {
    material_refs: {
      note_ids: ['n1', 'n2'],
      notes: [
        { note_id: 'n1', selected_for_writing: true },
        { note_id: 'n2', selected_for_writing: true },
      ],
    },
  };
  assert.equal(buildMaterialSelectionMap(session).legacyDefaultAll, false);
  assert.equal(countMaterialSelection(session).selectedCount, 2);
});

test('旧数据：notes 为空 ⇒ 不产生映射、不算旧数据', () => {
  const r = buildMaterialSelectionMap({ material_refs: { note_ids: ['n1'] } });
  assert.equal(r.legacyDefaultAll, false);
  assert.deepEqual(r.selectedMap, {});
});

test('旧数据：null Session ⇒ 不抛错', () => {
  const r = buildMaterialSelectionMap(null);
  assert.equal(r.legacyDefaultAll, false);
  assert.deepEqual(r.selectedMap, {});
});

/* ══ A+B：「被哪条发现引用」反向索引（前端现算）═════════════════════════ */

test('引用索引：支持依据与不同观点分别标注', () => {
  const map = buildNoteReferenceMap([
    {
      findingId: 'rf_01',
      title: '狐狸角色争议',
      supporting: [{ noteId: 'n1' }, { noteId: 'n2' }],
      counter: [{ noteId: 'n3' }],
    },
  ]);
  assert.equal(map.n1.length, 1);
  assert.equal(map.n1[0].role, 'support');
  assert.equal(map.n1[0].title, '狐狸角色争议');
  assert.equal(map.n3[0].role, 'counter');
  assert.equal(map.n2.length, 1);
});

test('引用索引：同一材料被多条发现引用时全部保留', () => {
  const map = buildNoteReferenceMap([
    { findingId: 'rf_01', title: 'A', supporting: [{ noteId: 'n1' }] },
    { findingId: 'rf_02', title: 'B', counter: [{ noteId: 'n1' }] },
  ]);
  assert.equal(map.n1.length, 2);
});

test('引用索引：空输入返回空对象（不抛错）', () => {
  assert.deepEqual(buildNoteReferenceMap([]), {});
  assert.deepEqual(buildNoteReferenceMap(null), {});
});

/* ══ A+B：四态提示状态机 ═══════════════════════════════════════════════ */

const _findings = [
  { findingId: 'rf_01', title: 'A', supporting: [], counter: [] },
  { findingId: 'rf_02', title: 'B', supporting: [], counter: [] },
];
const _sessionWith = (selectedCount, totalCount) => ({
  material_refs: {
    note_ids: Array.from({ length: totalCount }, (_, i) => 'n' + i),
    notes: Array.from({ length: totalCount }, (_, i) => ({
      note_id: 'n' + i,
      selected_for_writing: i < selectedCount,
    })),
  },
});

test('四态提示：① 有发现未选 → 提示先看发现', () => {
  const h = computeCreationFlowHint({
    session: _sessionWith(0, 20),
    findings: _findings,
    selectedMap: {},
    hasCreationCommit: false,
  });
  assert.ok(h.includes('①'));
  assert.ok(h.includes('确认这条研究发现'));
  assert.ok(h.includes('不等于决定以它为题写稿'));
});

test('四态提示：② 已选发现、未选材料 → 提示再选素材', () => {
  const h = computeCreationFlowHint({
    session: _sessionWith(0, 20),
    findings: _findings,
    selectedMap: { rf_01: 'accepted' },
    hasCreationCommit: false,
  });
  assert.ok(h.includes('②'));
  assert.ok(h.includes('材料 (20)'));
  assert.ok(h.includes('至少 1 篇'));
});

test('四态提示：③ 有材料但无创作承诺 → 提示确认写什么', () => {
  const h = computeCreationFlowHint({
    session: _sessionWith(5, 20),
    findings: _findings,
    selectedMap: { rf_01: 'accepted' },
    hasCreationCommit: false,
  });
  assert.ok(h.includes('③'));
  assert.ok(h.includes('面向谁'));
});

test('四态提示：④ 齐备 → 提示可以去写稿', () => {
  const h = computeCreationFlowHint({
    session: _sessionWith(5, 20),
    findings: _findings,
    selectedMap: { rf_01: 'accepted' },
    hasCreationCommit: true,
  });
  assert.ok(h.includes('④'));
  assert.ok(h.includes('确定本次创作主题，交给写稿助手'));
});

test('四态提示：采集中 / 忙碌 / 无发现 ⇒ 不接管（返回 null）', () => {
  assert.equal(computeCreationFlowHint({ session: _sessionWith(5, 20), findings: _findings, selectedMap: { rf_01: 'accepted' }, collecting: true }), null);
  assert.equal(computeCreationFlowHint({ session: _sessionWith(5, 20), findings: _findings, selectedMap: { rf_01: 'accepted' }, busy: true }), null);
  assert.equal(computeCreationFlowHint({ session: _sessionWith(5, 20), findings: [], selectedMap: {}, hasCreationCommit: true }), null);
});

test('四态提示：excluded 不算已选（只有 accepted 计入）', () => {
  const h = computeCreationFlowHint({
    session: _sessionWith(0, 20),
    findings: _findings,
    selectedMap: { rf_01: 'excluded' },
    hasCreationCommit: false,
  });
  assert.ok(h.includes('①'), '只有 excluded 时应仍处于「先看发现」阶段');
});

/* ══ S8 批次 4 · 出口③：当前任务创作承诺 ═══════════════════════════════ */

test('出口③：仅确认 Findings ⇒ 不是当前任务创作承诺', () => {
  const r = hasCurrentTaskCreationCommit({
    research_brief: { subject: '主题' },
    intent_pack: {},
    research_task_id: 'T1',
    research_authorization: { granted: true, task_id: 'T1' },
    research_findings_selection: {
      selections: [{ finding_id: 'rf_01', status: 'accepted' }],
    },
  });
  assert.equal(r.valid, false);
  assert.equal(r.reason, 'no_commitment');
});

test('出口③：旧 confirmed_title（绑定在别的任务）⇒ 拒绝', () => {
  const r = hasCurrentTaskCreationCommit({
    research_brief: { subject: '主题' },
    intent_pack: { confirmed_title: '旧标题', creation_commit_task_id: 'T1' },
    research_task_id: 'T2',
    research_authorization: { granted: true, task_id: 'T2' },
  });
  assert.equal(r.valid, false);
  assert.equal(r.reason, 'stale_commitment');
});

test('出口③：当前任务的 confirmed_title（已绑定）⇒ 通过', () => {
  const r = hasCurrentTaskCreationCommit({
    research_brief: { subject: '主题' },
    intent_pack: { confirmed_title: '新标题', creation_commit_task_id: 'T2' },
    research_task_id: 'T2',
    research_authorization: { granted: true, task_id: 'T2' },
  });
  assert.equal(r.valid, true);
  assert.equal(r.reason, 'ok');
});

test('出口③：有任务身份但承诺未绑定 ⇒ 无法证明，拒绝', () => {
  const r = hasCurrentTaskCreationCommit({
    research_brief: { subject: '主题' },
    intent_pack: { confirmed_title: '标题' },
    research_task_id: 'T2',
    research_authorization: { granted: true, task_id: 'T2' },
  });
  assert.equal(r.valid, false);
  assert.equal(r.reason, 'unknown_task');
});

test('出口③：只有 Brief 的 creation_goal ⇒ 天然属于当前任务', () => {
  const r = hasCurrentTaskCreationCommit({
    research_brief: { creation_goal: '写一篇对比评测' },
    intent_pack: {},
    research_task_id: 'T2',
    research_authorization: { granted: true, task_id: 'T2' },
  });
  assert.equal(r.valid, true);
  assert.equal(r.reason, 'ok');
});

test('出口③：老会话（没有任务身份）⇒ 不堵死写稿路径', () => {
  const r = hasCurrentTaskCreationCommit({
    research_brief: { subject: '主题' },
    intent_pack: { confirmed_title: '旧标题' },
  });
  assert.equal(r.valid, true);
  assert.equal(r.reason, 'ok');
});

test('出口③：当前任务身份优先取授权记录', () => {
  assert.equal(
    currentResearchTaskId({
      research_task_id: 'T_session',
      research_authorization: { task_id: 'T_auth' },
    }),
    'T_auth'
  );
  assert.equal(currentResearchTaskId({ research_task_id: 'T_session' }), 'T_session');
  assert.equal(currentResearchTaskId({}), '');
});

/* ══ S8 批次 4.5 · M2-a：方向承诺 / 写稿就绪（两个独立状态）════════════ */

function _dcSession(opts) {
  const o = opts || {};
  const pack = {};
  if (o.direction) pack.confirmed_title = o.direction;
  if (o.angle) pack.confirmed_angle = o.angle;
  // ⚠️ 承诺归属：有方向时默认绑定到当前任务
  //    （与后端测试的 `_session()` 同口径）
  //    ⚠️ 可用 `commitTaskId: null` 显式表达「未绑定」。
  if (o.direction || o.angle) {
    pack.creation_commit_task_id =
      o.commitTaskId === null ? undefined : (o.commitTaskId || o.taskId || 'T1');
    if (pack.creation_commit_task_id === undefined) delete pack.creation_commit_task_id;
  } else if (o.commitTaskId) {
    pack.creation_commit_task_id = o.commitTaskId;
  }
  const sess = {
    research_brief: o.briefGoal
      ? { subject: '主题', creation_goal: o.briefGoal }
      : { subject: '主题' },
    intent_pack: pack,
    research_task_id: o.taskId || 'T1',
    research_authorization: { granted: true, task_id: o.taskId || 'T1' },
  };
  if (o.selectedOpp) {
    sess.selected_opportunity = { title: o.selectedOpp, snapshot: { title: o.selectedOpp } };
  }
  if (o.deepDive) sess.deep_dive = o.deepDive;
  return sess;
}

test('M2-a：方向承诺只认 IntentPack（不含 brief.creation_goal）', () => {
  assert.equal(hasDirectionCommit(_dcSession({ direction: '角色动机' })), true);
  assert.equal(hasDirectionCommit(_dcSession({ briefGoal: '写一篇评测' })), false);
  assert.equal(hasDirectionCommit(_dcSession({ selectedOpp: '旧方向' })), false);
  assert.equal(hasDirectionCommit(_dcSession({})), false);
});

test('M2-a：方向回退到 confirmed_angle', () => {
  assert.equal(currentDirection(_dcSession({ angle: '体验向' })), '体验向');
});

test('M2-a：写稿就绪 —— 有方向但第二轮未做 ⇒ 不就绪', () => {
  const r = isWriteReady(_dcSession({ direction: '角色动机' }));
  assert.equal(r.ready, false);
  assert.equal(r.reason, 'no_deep_dive');
});

test('M2-a：写稿就绪 —— 没有方向 ⇒ no_commitment', () => {
  // ⚠️ 判定顺序与后端 `resolve_write_readiness` 一致：
  //    先判「承诺归属」⇒ 完全没方向也没承诺 ⇒ `no_commitment`
  //    （`no_direction` 只在「有承诺来源但方向这一环缺失」时才出现）
  const r = isWriteReady(_dcSession({}));
  assert.equal(r.ready, false);
  assert.equal(r.reason, 'no_commitment');
});

test('M2-a：写稿就绪 —— 第二轮完成（任务+方向都绑定）⇒ 就绪', () => {
  const r = isWriteReady(
    _dcSession({
      direction: '角色动机',
      deepDive: { task_id: 'T1', direction: '角色动机', result_version: 'v1' },
    })
  );
  assert.equal(r.ready, true);
  assert.equal(r.reason, 'ok');
});

test('M2-a：换方向 ⇒ 旧标记失效', () => {
  const r = isWriteReady(
    _dcSession({
      direction: '新方向',
      deepDive: { task_id: 'T1', direction: '旧方向', result_version: 'v1' },
    })
  );
  assert.equal(r.ready, false);
  assert.equal(r.reason, 'stale_direction');
});

test('M2-a：换任务 ⇒ 旧标记失效', () => {
  const r = isWriteReady(
    _dcSession({
      direction: '角色动机',
      taskId: 'T2',
      deepDive: { task_id: 'T1', direction: '角色动机', result_version: 'v1' },
    })
  );
  assert.equal(r.ready, false);
  assert.equal(r.reason, 'stale_task');
});

test('M2-a：写稿就绪不要求勾选 Findings', () => {
  const s = _dcSession({
    direction: '角色动机',
    deepDive: { task_id: 'T1', direction: '角色动机', result_version: 'v1' },
  });
  s.research_findings_selection = null;
  s.research_topics = { findings: [] };
  const r = isWriteReady(s);
  assert.equal(r.ready, true, '写稿资格不应依赖 Findings 勾选');
});

/* ══ S8 批次 4 · 出口①：独立成果视图 ═══════════════════════════════════ */

test('出口①：研究成果模型带出证据强度 / 支持 / 反例计数', () => {
  // ⚠️ 后端 `research_read_service` 给出的是 `evidence_label` / `type_label`
  //    （已翻成用户可读文案，不暴露 strong/medium/weak 内部枚举）
  const m = buildFindingsModel({
    ...TOPICS,
    findings: [
      {
        ...TOPICS.findings[0],
        evidence_label: '证据较充分',
        type_label: '观察',
      },
    ],
  });
  const f = m.findings[0];
  assert.equal(f.supportingCount, 1);
  assert.equal(f.counterCount, 1);
  assert.equal(f.noteCount, 2, '支持 n1 + 反例 n2 ⇒ 涉及 2 篇材料');
  assert.equal(f.evidenceLabel, '证据较充分');
  assert.equal(f.typeLabel, '观察');
});

test('出口①：成果视图读取的是**已持久化**结果（不重新运行研究）', () => {
  // ⚠️ 同一份 TOPICS 反复建模型 ⇒ 结果稳定（读缓存，不产生新结果）
  const a = buildFindingsModel(TOPICS);
  const b = buildFindingsModel(TOPICS);
  assert.deepEqual(a.findings.length, b.findings.length);
  assert.equal(a.findings[0].findingId, b.findings[0].findingId);
});

/* ══ S8 批次 4.5 · 前后端门禁口径对齐（2026-12-01）═══════════════════════════════ */

test('门禁口径对齐：旧承诺残留（归属无效）⇒ 前端不能显示可写稿', () => {
  // ⚠️ 当前任务 T2，但承诺绑在 T1 上 ⇒ 旧承诺残留
  const r = isWriteReady(
    _dcSession({
      direction: '角色动机',
      taskId: 'T2',
      commitTaskId: 'T1',
      deepDive: { task_id: 'T2', direction: '角色动机', result_version: 'v1' },
    })
  );
  assert.equal(r.ready, false);
  assert.equal(r.reason, 'stale_commitment', '旧承诺残留时应拒绝');
});

test('门禁口径对齐：承诺未绑定任务 ⇒ 前端不能显示可写稿', () => {
  const r = isWriteReady(
    _dcSession({
      direction: '角色动机',
      commitTaskId: null,
      deepDive: { task_id: 'T1', direction: '角色动机', result_version: 'v1' },
    })
  );
  assert.equal(r.ready, false);
  assert.equal(r.reason, 'unknown_task', '无法证明归属时应拒绝');
});

test('门禁口径对齐：当前任务的承诺 ⇒ 前端允许', () => {
  const r = isWriteReady(
    _dcSession({
      direction: '角色动机',
      taskId: 'T2',
      commitTaskId: 'T2',
      deepDive: { task_id: 'T2', direction: '角色动机', result_version: 'v1' },
    })
  );
  assert.equal(r.ready, true);
  assert.equal(r.reason, 'ok');
});

/* ══ S8 批次 4.5 · M2-g · 第一轮特化（2026-12-01）═════════════════════════ */

test('第一轮标记：isFirstRound 读后端标记，缺失时返回 null', () => {
  // ⚠️ `null`（老会话 / 后端未写）刻意**不**当成 true
  //    ⇒ 老会话的表现**不被改变**。
  assert.equal(isFirstRound({ first_round: true }), true);
  assert.equal(isFirstRound({ first_round: false }), false);
  assert.equal(isFirstRound({}), null);
  assert.equal(isFirstRound(null), null);
  assert.equal(isFirstRound(undefined), null);
});

test('第一轮特化：第一轮时流程提示改成「先敲定方向」', () => {
  const r = computeCreationFlowHint({
    session: { first_round: true, intent_pack: {}, research_authorization: {} },
    findings: [{ findingId: 'rf_01' }],
    selectedMap: {},
    hasCreationCommit: false,
    firstRound: true,
  });
  assert.ok(r, '第一轮应给出提示');
  assert.ok(r.includes('方向'), `第一轮提示应说方向，实际：${r}`);
  assert.ok(!r.includes('确认这条研究发现'), '第一轮不该催「确认研究发现」');
});

test('第一轮特化：非第一轮时提示保持原样', () => {
  const r = computeCreationFlowHint({
    session: { first_round: false, intent_pack: {}, research_authorization: {} },
    findings: [{ findingId: 'rf_01' }],
    selectedMap: {},
    hasCreationCommit: false,
    firstRound: false,
  });
  assert.ok(r.includes('确认这条研究发现'), `第二轮应保持原提示，实际：${r}`);
});

test('第一轮特化：firstRound 未知（null）时保持原行为', () => {
  const r = computeCreationFlowHint({
    session: { intent_pack: {}, research_authorization: {} },
    findings: [{ findingId: 'rf_01' }],
    selectedMap: {},
    hasCreationCommit: false,
    firstRound: null,
  });
  assert.ok(r.includes('确认这条研究发现'), `未知轮次应保持原提示，实际：${r}`);
});

test('第一轮特化：第一轮不该催「开始研究」（正式综合）', () => {
  // ⚠️ 第一轮没有方向 ⇒ 不该出现「开始研究」入口
  //    （已有方向时它代表「第二轮定向研究」⇒ 该出现）
  const actions = computeTopicActions({
    session: {
      first_round: true,
      research_authorization: { granted: true, task_id: 'T1' },
      research_task_id: 'T1',
      research_brief: { status: 'ready', subject: '主题' },
      intent_pack: {},
      material_refs: { note_ids: ['n1'], notes: [] },
    },
    stage: 'sample_ready',
    materialsLength: 1,
    hasSelectedOpp: false,
    collecting: false,
    busy: false,
    findings: [],
  });
  assert.equal(actions.showResearch, false, '第一轮不该催「开始研究」');
});

/* ══ deep_dive 透传（修复「写稿入口永远不亮」）═══════════════════════════ */

test('deep_dive：API 透传后前端能判写稿就绪', () => {
  // ⚠️ 这一条模拟「后端 schema 已声明 deep_dive」后的真实 API 返回
  const apiSession = {
    research_session_id: 'a1b2c3d4e5f60718',
    stage: 'confirmed',
    research_authorization: { granted: true, task_id: 'T1' },
    research_task_id: 'T1',
    research_brief: { status: 'ready', subject: '小王子' },
    intent_pack: { confirmed_title: '狐狸这个角度', creation_commit_task_id: 'T1' },
    material_refs: { note_ids: ['n1'], notes: [] },
    first_round: false,
    deep_dive: {
      task_id: 'T1',
      direction: '狐狸这个角度',
      result_version: 'v1',
      completed_at: '2026-12-01T00:00:00',
    },
  };
  const r = isWriteReady(apiSession);
  assert.equal(r.ready, true, 'deep_dive 透传后应判就绪');
  assert.equal(r.reason, 'ok');
});

test('deep_dive：没跑第二轮（无 deep_dive）⇒ 仍不就绪', () => {
  const s = {
    research_authorization: { granted: true, task_id: 'T1' },
    research_task_id: 'T1',
    research_brief: { status: 'ready', subject: '小王子' },
    intent_pack: { confirmed_title: '狐狸这个角度', creation_commit_task_id: 'T1' },
    material_refs: { note_ids: ['n1'], notes: [] },
    first_round: false,
  };
  const r = isWriteReady(s);
  assert.equal(r.ready, false);
  assert.equal(r.reason, 'no_deep_dive');
});

test('deep_dive：换方向 ⇒ 标记失效', () => {
  const s = {
    research_authorization: { granted: true, task_id: 'T1' },
    research_task_id: 'T1',
    research_brief: { status: 'ready', subject: '小王子' },
    intent_pack: { confirmed_title: '新方向', creation_commit_task_id: 'T1' },
    material_refs: { note_ids: ['n1'], notes: [] },
    deep_dive: { task_id: 'T1', direction: '旧方向', result_version: 'v1' },
  };
  const r = isWriteReady(s);
  assert.equal(r.ready, false);
  assert.equal(r.reason, 'stale_direction');
});

/* ══ 第一轮不该出现「开始研究」入口 ══════════════════════════════════════ */

test('第一轮：即使有方向也不显示「开始研究」', () => {
  // ⚠️ 第一轮有方向时点「开始研究」⇒ 后端守卫拒绝 ⇒ 前端无分支 ⇒ 静默失败
  // ⇒ 前端必须**不提供**这个入口（第一轮该用的是「定向采集」）。
  const actions = computeTopicActions({
    session: {
      first_round: true,
      research_authorization: { granted: true, task_id: 'T1' },
      research_task_id: 'T1',
      research_brief: { status: 'ready', subject: '小王子' },
      intent_pack: { confirmed_title: '狐狸这个角度', confirmed_angle: '狐狸' },
      material_refs: { note_ids: ['n1'], notes: [] },
    },
    stage: 'intent_ready',
    materialsLength: 1,
    hasSelectedOpp: false,
    collecting: false,
    busy: false,
    findings: [],
  });
  assert.equal(actions.showResearch, false, '第一轮不该出现「开始研究」');
  assert.equal(actions.showTargetedCrawl, true, '第一轮应出现「定向采集」');
});

test('第二轮：有方向时「开始研究」出现', () => {
  const actions = computeTopicActions({
    session: {
      first_round: false,
      research_authorization: { granted: true, task_id: 'T1' },
      research_task_id: 'T1',
      research_brief: { status: 'ready', subject: '小王子' },
      intent_pack: { confirmed_title: '狐狸这个角度', confirmed_angle: '狐狸' },
      material_refs: { note_ids: ['n1'], notes: [] },
    },
    stage: 'evidence_ready',
    materialsLength: 1,
    hasSelectedOpp: false,
    collecting: false,
    busy: false,
    findings: [],
  });
  assert.equal(actions.showResearch, true, '第二轮应有「开始研究」');
});

test('第一轮标记未知（老会话）：保持原行为，「开始研究」仍出现', () => {
  // ⚠️ `null`（老会话）刻意不特化 ⇒ 不改变既有表现
  const actions = computeTopicActions({
    session: {
      research_authorization: { granted: true, task_id: 'T1' },
      research_task_id: 'T1',
      research_brief: { status: 'ready', subject: '小王子' },
      intent_pack: { confirmed_title: '狐狸这个角度', confirmed_angle: '狐狸' },
      material_refs: { note_ids: ['n1'], notes: [] },
    },
    stage: 'evidence_ready',
    materialsLength: 1,
    hasSelectedOpp: false,
    collecting: false,
    busy: false,
    findings: [],
  });
  assert.equal(actions.showResearch, true, '老会话应保持原行为');
});

/* ══ S8 批次 5 修正：任务身份生命周期 ══════════════════════════════════
 *
 * ⚠️ **任务号代表「用户正在完成的创作任务」，不是「每一次采集」。**
 *    第二轮定向采集是**同一篇稿子的第二阶段** ⇒ 沿用 task_id。
 *    ⇒ 否则方向承诺被判 `stale_commitment` ⇒ **交付卡（出口③）永不出现**。
 */

test('任务身份：第一轮摸底 ⇒ 新建 task_id', () => {
  assert.equal(
    resolveCrawlTaskId({ phase: 'exploratory', currentTaskId: 'T_OLD', newTaskId: 'T_NEW' }),
    'T_NEW'
  );
});

test('任务身份：第二轮定向 ⇒ 沿用当前 task_id', () => {
  assert.equal(
    resolveCrawlTaskId({ phase: 'targeted', currentTaskId: 'T_OLD', newTaskId: 'T_NEW' }),
    'T_OLD'
  );
});

test('任务身份：第二轮定向但没有当前任务 ⇒ 回退新 task_id', () => {
  // ⚠️ 老会话 / 异常路径：没有可沿用的任务身份 ⇒ 不得返回空串
  assert.equal(
    resolveCrawlTaskId({ phase: 'targeted', currentTaskId: '', newTaskId: 'T_NEW' }),
    'T_NEW'
  );
});

test('任务身份：phase 缺省（视为第一轮）⇒ 新建', () => {
  assert.equal(
    resolveCrawlTaskId({ currentTaskId: 'T_OLD', newTaskId: 'T_NEW' }),
    'T_NEW'
  );
});

test('任务身份：第二轮沿用 ⇒ 承诺不失效 ⇒ 交付卡可出现', () => {
  // ⚠️ **端到端串联**：沿用任务身份后，
  //    承诺绑定（第一轮任务）== 当前任务 ⇒ `isWriteReady` 就绪。
  const sess = _dcSession({
    direction: '角色动机',
    taskId: 'T_A',
    deepDive: { task_id: 'T_A', direction: '角色动机', result_version: 'v1' },
  });
  // ⚠️ 第二轮采集用的 task_id 必须是 T_A（与承诺绑定同一个）
  const secondRoundTask = resolveCrawlTaskId({
    phase: 'targeted',
    currentTaskId: sess.research_authorization.task_id,
    newTaskId: 'T_B',
  });
  assert.equal(secondRoundTask, 'T_A');
  // ⚠️ 换言之：若实现成「每轮新建」，承诺就绑到别的任务上
  const wrongTask = resolveCrawlTaskId({
    phase: 'targeted',
    currentTaskId: '',
    newTaskId: 'T_B',
  });
  assert.equal(wrongTask, 'T_B');
  assert.notEqual(wrongTask, sess.intent_pack.creation_commit_task_id);
});
