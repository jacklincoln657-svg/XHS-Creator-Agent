/**
 * 研究报告渲染层：行为基线测试（纯函数，无 DOM / 无网络）
 *
 * 定位：这是改版前后**能力对照**的护栏。
 * 只覆盖最容易在排版调整中被破坏的行为，不追求覆盖率。
 *
 * 运行：node --test tests/front/
 */
import test from 'node:test';
import assert from 'node:assert/strict';

import {
  buildAppendix,
  buildCreatorAdvice,
  buildMethods,
  buildOpening,
  buildOverview,
  buildReportLayerView,
  buildSections,
  buildSourceGroups,
  buildSummary,
  buildTheme,
  buildToc,
  buildUnavailable,
} from '../../static/js/insight_report_layer_view.js';

function theme(over = {}) {
  return Object.assign(
    {
      title: '主题甲',
      paragraphs: ['第一段。', '第二段。'],
      source_groups: [],
      evidence_count: 0,
      evidence_available: false,
      evidence_reason: '',
      evidence_items: [],
    },
    over
  );
}

/* ── 正文与层级 ─────────────────────────────────────────────── */

test('主题：标题与每段正文都渲染，且不合并段落', () => {
  const html = buildTheme(theme());
  assert.match(html, /主题甲/);
  assert.match(html, /第一段。/);
  assert.match(html, /第二段。/);
  // 两段必须是两个独立节点，不能被拼成一段
  assert.equal((html.match(/insight-finding-text/g) || []).length, 2);
});

test('章节：序号用罗马数字，标题逐字照用', () => {
  const html = buildSections([{ index: 1, title: '求职与生存底线', themes: [theme()] }]);
  assert.match(html, /insight-section-num[^>]*>I\.<\/span>/);
  assert.match(html, /求职与生存底线/);
  const html2 = buildSections([{ index: 12, title: '章十二', themes: [theme()] }]);
  assert.match(html2, /insight-section-num[^>]*>XII\.<\/span>/);
});

test('章节：标题区带序号与章名两个节点，章节之间为并列区块', () => {
  const html = buildSections([
    { index: 1, title: '章甲', themes: [theme()] },
    { index: 2, title: '章乙', themes: [theme()] },
  ]);
  assert.equal((html.match(/class="insight-section"/g) || []).length, 2);
  assert.match(html, /id="section-1"/);
  assert.match(html, /id="section-2"/);
  assert.match(html, /insight-section-name">章乙</);
  // 不再是单一卡片容器包住所有章节
  assert.doesNotMatch(html, /insight-report-card/);
});

test('章节：空列表不渲染空壳', () => {
  assert.equal(buildSections([]), '');
  assert.equal(buildSections(null), '');
});

/* ── 证据（改版必须保住的能力）──────────────────────────────── */

test('证据：能定位时显示条数，且原文逐条可见', () => {
  const html = buildTheme(
    theme({
      evidence_count: 2,
      evidence_available: true,
      evidence_items: [
        { locator: 'n1#0', note_id: 'n1', note_title: '笔记甲', available: true, text: '评论原文一' },
        { locator: 'n1#1', note_id: 'n1', note_title: '笔记甲', available: true, text: '评论原文二' },
      ],
    })
  );
  assert.match(html, /证据 2 条/);
  assert.match(html, /笔记甲/);
  assert.match(html, /评论原文一/);
  assert.match(html, /评论原文二/);
});

test('证据：不可定位时给出原因，且不伪造原文', () => {
  const html = buildTheme(
    theme({
      evidence_count: 1,
      evidence_available: false,
      evidence_reason: '该证据坐标在本次语料中已找不到原文',
      evidence_items: [
        { locator: 'n9#7', note_id: 'n9', note_title: '', available: false, text: '' },
      ],
    })
  );
  assert.match(html, /暂不可下钻/);
  assert.match(html, /该证据坐标在本次语料中已找不到原文/);
  assert.match(html, /n9#7/);
  assert.match(html, /原文已不可用/);
});

test('证据：条数为 0 时不出现证据入口', () => {
  const html = buildTheme(theme({ evidence_count: 0 }));
  assert.doesNotMatch(html, /证据 \d+ 条/);
});

/* ── 来源材料（改版必须保住的能力）──────────────────────────── */

test('来源材料：分组标题、编号、类别与字段正文都渲染', () => {
  const html = buildSourceGroups([
    {
      key: 'a',
      label: '整体讨论',
      items: [
        {
          ref: 'A5',
          kind: 'topic',
          kind_label: '整体讨论',
          label: '钱与安全感',
          fields: [{ label: '判断', text: '经济条件是前提' }],
        },
      ],
    },
  ]);
  assert.match(html, /整体讨论/);
  assert.match(html, /A5/);
  assert.match(html, /钱与安全感/);
  assert.match(html, /经济条件是前提/);
});

test('来源材料：空分组列表不渲染', () => {
  assert.equal(buildSourceGroups([]), '');
});

/* ── 概览与边界 ───────────────────────────────────────────── */

test('概览：底数在头版，采集过程与检索词不在头版', () => {
  const html = buildOverview({
    subject: '低谷期的人',
    corpus: { notes: 11, comments: 992 },
    collection: { recalled: 159 },
    search_keywords: ['低谷'],
    content_angle: '亲历者自述',
  });
  assert.match(html, /11/);
  assert.match(html, /992/);
  assert.match(html, /低谷期的人/);
  // 采集过程与检索说明已移出主线（方法区 / 附录）
  assert.doesNotMatch(html, /159/);
  assert.doesNotMatch(html, /<details/);
});

test('概览：缺失字段不产生空行', () => {
  const html = buildOverview({ corpus: {} });
  assert.doesNotMatch(html, /研究目标/);
});

test('方法：研究目标、检索词与局限始终可见', () => {
  const html = buildMethods(
    { task_goal: '看清真实讨论', search_keywords: ['低谷'], content_angle: '自述' },
    { limitations: ['局限一'] }
  );
  assert.match(html, /研究方法与局限/);
  assert.match(html, /看清真实讨论/);
  assert.match(html, /低谷/);
  assert.match(html, /局限一/);
  assert.doesNotMatch(html, /<details/);
});

test('方法：没有可放的内容时不渲染空壳', () => {
  assert.equal(buildMethods({}, {}), '');
});

test('附录：采集明细、整理提示、待解、层状态都在折叠区', () => {
  const html = buildAppendix(
    { collection: { recalled: 159 } },
    {
      warnings: ['告警一'],
      open_questions: ['问题一'],
      layer_states: [{ key: 'a', label: '整体讨论', state: 'ok', state_label: '已完成' }],
    }
  );
  assert.match(html, /附录/);
  assert.match(html, /159/);
  assert.match(html, /告警一/);
  assert.match(html, /问题一/);
  assert.match(html, /已完成/);
  assert.match(html, /<details/);
});

test('附录：没有补充材料时不渲染', () => {
  assert.equal(buildAppendix({}, {}), '');
});

/* ── 目录栏 ───────────────────────────────────────────────── */

test('目录：单一全文导航，不含重复的当前章节区', () => {
  const html = buildToc({
    overview: { subject: '低谷期的人' },
    summary: '结论。',
    sections: [{ index: 1, title: '章甲' }, { index: 2, title: '章乙' }],
    creator_advice: ['建议'],
    boundary: { limitations: ['局限一'] },
  });
  assert.match(html, /<aside class="insight-toc"/);
  // 当前章节只由高亮表达，不在顶部重复一块
  assert.doesNotMatch(html, /tocCurrent|insight-toc-divider/);
  // 全文导航
  assert.match(html, /href="#report-overview"/);
  assert.match(html, /href="#section-1"/);
  assert.match(html, /href="#section-2"/);
  assert.match(html, /href="#report-advice"/);
  assert.match(html, /href="#report-methods"/);
});

test('目录：没有任何条目时不渲染', () => {
  assert.equal(buildToc({}), '');
  assert.equal(buildToc(null), '');
});

/* ── 整页 ─────────────────────────────────────────────────── */

test('组织层：引入与给创作者的建议都会渲染', () => {
  assert.match(buildOpening('这份报告研究低谷期的经历。'), /insight-report-opening/);
  const advice = buildCreatorAdvice(['写钱先于心态：先给具体处境。', '纯句子']);
  assert.match(advice, /给创作者的建议/);
  assert.match(advice, /insight-advice-lead/);
  assert.match(advice, /纯句子/);
  const sec = buildSections([{ index: 1, title: '章甲', lead: '本章关注启动。', themes: [theme()] }]);
  assert.match(sec, /insight-section-lead/);
  assert.match(sec, /本章关注启动。/);
});

test('组织层：缺失时不留空壳', () => {
  assert.equal(buildOpening(''), '');
  assert.equal(buildOpening(undefined), '');
  assert.equal(buildCreatorAdvice([]), '');
  assert.equal(buildCreatorAdvice(undefined), '');
  assert.equal(buildCreatorAdvice(['', '  ']), '');
  const sec = buildSections([{ index: 1, title: '章甲', themes: [theme()] }]);
  assert.doesNotMatch(sec, /insight-section-lead/);
});

test('整页：四部分按序渲染，且不丢任何一部分', () => {
  const html = buildReportLayerView({
    available: true,
    opening: '这次研究想看清低谷期的真实处境。',
    summary: '一句话结论。',
    overview: { subject: '主题', task_goal: '目标', corpus: { notes: 1 }, collection: { recalled: 3 } },
    sections: [{ index: 1, title: '章节甲', lead: '本章看启动。', themes: [theme()] }],
    creator_advice: ['写启动难点：先给具体处境。'],
    boundary: { limitations: ['局限一'], open_questions: [], warnings: [], layer_states: [] },
  });
  // 目录已移到左侧栏（在正文之前），顺序断言只在正文区域内比对
  const body = html.slice(html.indexOf('insight-report-main'));
  const order = ['这次研究想看清', '一句话结论。', '章节甲', '写启动难点', '研究方法与局限', '附录']
    .map((x) => body.indexOf(x));
  assert.ok(order.every((i) => i >= 0), '各部分都应出现');
  assert.deepEqual([...order].sort((a, b) => a - b), order,
    '顺序应为 引入 → 结论 → 正文 → 收束 → 方法 → 附录');
  // 目录必须存在且位于正文之前
  assert.ok(html.indexOf('insight-toc') >= 0, '目录应渲染');
  assert.ok(html.indexOf('insight-toc') < html.indexOf('insight-report-main'), '目录应在正文之前');
});

test('整页：不可用时给明确提示，不渲染空壳', () => {
  const html = buildReportLayerView({ available: false, reason: '本次研究还没有生成报告' });
  assert.match(html, /本次研究还没有生成报告/);
  assert.doesNotMatch(html, /insight-report-header/);
});

test('整页：摘要缺失时不影响其它部分', () => {
  const html = buildReportLayerView({
    available: true,
    overview: { subject: '主题' },
    sections: [],
    boundary: {},
  });
  assert.match(html, /主题/);
  assert.equal(buildSummary(''), '');
});
