/**
 * 新研究报告（`report_layer.json`）渲染
 *
 * ## 定位
 * 纯展示：输入是 `GET /research-sessions/{id}/research-report` 返回的视图 DTO，
 * 输出是 HTML 字符串。**不做判断、不做统计、不拼业务结论。**
 *
 * ## ⚠️ 三条不变量
 * 1. `source_refs`（分析条目来源）与 `evidence_refs`（原始证据坐标）分开呈现。
 * 2. 正文只在**空行**处分段（服务端已切好 `paragraphs`）—— 本文件不再切分。
 * 3. 章节标题、主题标题**逐字照用**，只加层级与序号。
 *
 * ⚠️ 本文件不 import 任何旧报告渲染模块（旧机制已退出）。
 */
import { esc } from './evidence_view_models.js';

/** 数据底数里的字段 → 中文标签（只显示存在的）。 */
const CORPUS_LABEL = { notes: '篇笔记', comments: '条评论' };

/** 采集过程字段 → 中文标签（折叠区）。 */
const COLLECTION_LABEL = {
  recalled: '召回',
  accepted_notes: '采集入选（篇）',
  dropped_notes: '低于准入门槛而排除（篇）',
  dropped_comments: '随之排除（条评论）',
};

/**
 * 章节序号。
 *
 * ⚠️ 用罗马数字，不用汉字或阿拉伯数字：与中文标题同字号并列时，罗马数字
 *   能作为「章节编号」独立出来，且渲染函数统一生成，下一份报告同样生效。
 */
function ordinal(index) {
  const n = Number(index);
  if (!Number.isFinite(n) || n < 1) return String(index);
  const table = [
    [1000, 'M'], [900, 'CM'], [500, 'D'], [400, 'CD'],
    [100, 'C'], [90, 'XC'], [50, 'L'], [40, 'XL'],
    [10, 'X'], [9, 'IX'], [5, 'V'], [4, 'IV'], [1, 'I'],
  ];
  let value = Math.floor(n);
  let out = '';
  for (const [amount, symbol] of table) {
    while (value >= amount) { out += symbol; value -= amount; }
  }
  return out;
}

function kv(label, value, className) {
  if (!value) return '';
  return '<div class="insight-kv' + (className ? ' ' + className : '') + '"><b>' +
    esc(label) + '</b><span>' + esc(value) + '</span></div>';
}

/**
 * 头版：报告主题、一句话结论、语料底数。
 *
 * ⚠️ 只放「读之前需要知道的」：主题是整页唯一的 h1；结论先于任何元信息；
 * 主数字是「实际进入分析」的语料，采集过程数字不在这里（见附录）。
 */
export function buildOverview(ov, beforeCorpus) {
  if (!ov) return '';
  const corpus = ov.corpus || {};
  const chips = [];
  for (const key of Object.keys(CORPUS_LABEL)) {
    if (corpus[key] !== undefined && corpus[key] !== null) {
      chips.push('<span class="insight-chip">' + esc(corpus[key]) + ' ' +
        esc(CORPUS_LABEL[key]) + '</span>');
    }
  }
  if (ov.run_status_label) {
    const bad = ov.run_status === 'partial' || ov.run_status === 'failed' ||
      ov.run_status === 'interrupted';
    chips.push('<span class="insight-chip' + (bad ? ' limit' : '') + '">本次任务：' +
      esc(ov.run_status_label) + '</span>');
  }

  let html = '<header class="insight-report-header" id="report-overview">';
  // 主题是整份报告的标题（F8/F21），不是一行元信息
  if (ov.subject) {
    html += '<h1 class="insight-report-subject">' + esc(ov.subject) + '</h1>';
  }
  // 结论紧随标题之后，先于目标 / 采集过程等元信息（F5）
  html += beforeCorpus || '';
  if (chips.length) {
    html += '<div class="insight-corpus-line">' + chips.join('') +
      '<span class="insight-corpus-note">为实际进入分析的语料</span></div>';
  }
  html += '</header>';
  return html;
}

/** 报告引入：放在主题标题与结论之间，只交代研究什么、从哪些方面展开。 */
export function buildOpening(text) {
  if (!text) return '';
  return '<p class="insight-report-opening">' + esc(text) + '</p>';
}

/** 给创作者的建议：研究发现之后的表达方向，来自已呈现的发现。 */
export function buildCreatorAdvice(items) {
  const list = (items || []).filter((x) => String(x || '').trim());
  if (!list.length) return '';
  let html = '<section class="insight-report-card insight-advice" id="report-advice" aria-label="给创作者的建议">';
  html += '<div class="insight-report-head"><div class="insight-report-title">给创作者的建议</div></div>';
  html += '<ul class="insight-advice-list">';
  for (const item of list) {
    const text = String(item);
    // 「方向短语：说明」→ 方向短语加粗，其余保持正文
    const m = text.match(/^([^：:]{2,24})[：:]\s*(.+)$/);
    html += '<li>' + (m
      ? '<b class="insight-advice-lead">' + esc(m[1]) + '：</b>' +
        '<span class="insight-advice-text">' + esc(m[2]) + '</span>'
      : '<span class="insight-advice-text">' + esc(text) + '</span>') + '</li>';
  }
  html += '</ul></section>';
  return html;
}

/** 一句话结论。 */
export function buildSummary(summary) {
  if (!summary) return '';
  return '<div class="insight-report-summary" id="report-summary">' +
    '<span class="insight-summary-label">一句话结论</span>' + esc(summary) + '</div>';
}

/** 来源材料：外层 a/b/c，组内显示各自前缀（A/X/P/N/B/C）与已保存的分析内容。 */
export function buildSourceGroups(groups) {
  if (!(groups || []).length) return '';
  let html = '<div class="insight-source-groups">';
  for (const g of groups) {
    html += '<div class="insight-source-group">';
    html += '<div class="insight-source-group-title">' + esc(g.label) + '</div>';
    for (const it of (g.items || [])) {
      html += '<div class="insight-source-item">';
      html += '<div class="insight-source-item-head"><b>' + esc(it.ref) + '</b>' +
        (it.kind_label ? ' · ' + esc(it.kind_label) : '') +
        (it.label ? '：' + esc(it.label) : '') + '</div>';
      for (const f of (it.fields || [])) {
        html += '<div class="insight-source-field">' +
          (f.label ? '<span class="insight-source-field-label">' + esc(f.label) + '</span>' : '') +
          '<span>' + esc(f.text) + '</span></div>';
      }
      html += '</div>';
    }
    html += '</div>';
  }
  html += '</div>';
  return html;
}

/** 单个主题。 */
export function buildTheme(theme) {
  let html = '<div class="insight-finding">';
  // 主题是真正的标题层级：屏幕阅读器可以按主题跳转（F1）
  html += '<h3 class="insight-finding-title">' + esc(theme.title) + '</h3>';
  for (const p of (theme.paragraphs || [])) {
    html += '<div class="insight-finding-text">' + esc(p) + '</div>';
  }

  const meta = [];
  if (theme.evidence_count > 0) {
    meta.push(
      theme.evidence_available
        ? '<span class="insight-chip">证据 ' + esc(theme.evidence_count) + ' 条</span>'
        : '<span class="insight-chip" title="' + esc(theme.evidence_reason || '') + '">证据 ' +
          esc(theme.evidence_count) + ' 条（暂不可下钻）</span>'
    );
  }
  const groups = theme.source_groups || [];
  if (groups.length) {
    const n = groups.reduce((acc, g) => acc + ((g.items || []).length), 0);
    meta.push('<span class="insight-chip">来源材料 ' + esc(n) + ' 条</span>');
  }
  if (meta.length) html += '<div class="insight-meta-row">' + meta.join('') + '</div>';

  // 研究依据：与正文分开，默认收起，避免打断阅读。
  const evItems = theme.evidence_items || [];
  if (evItems.length || groups.length) {
    html += '<div class="insight-basis">';
    if (evItems.length) {
      html += '<details class="insight-details"><summary>原始评论证据（' +
        esc(evItems.length) + '）</summary><div class="insight-ev-list">';
      for (const ev of evItems) {
        html += '<div class="insight-ev-item">';
        const title = esc(ev.note_title || ev.note_id);
        // 只有 http(s) 地址才变成链接；缺失或异常值仍按纯文本显示。
        const safeUrl = /^https?:\/\//i.test(ev.note_url || '') ? ev.note_url : '';
        html += '<div class="insight-ev-head">' + (safeUrl
          ? '<a href="' + esc(safeUrl) + '" target="_blank" rel="noopener noreferrer">' +
            title + ' ↗</a>'
          : '<b>' + title + '</b>') + '</div>';
        html += ev.available
          ? '<div class="insight-ev-text">' + esc(ev.text) + '</div>'
          : '<div class="insight-ev-text insight-ev-missing">' + esc(ev.locator) + '（原文已不可用）</div>';
        html += '</div>';
      }
      html += '</div></details>';
    }
    if (groups.length) {
      html += '<details class="insight-details"><summary>相关研究材料</summary>' +
        buildSourceGroups(groups) + '</details>';
    }
    html += '</div>';
  }
  html += '</div>';
  return html;
}

/** 研究发现（章节 → 主题）。章节是并列的研究部分，各自成区。 */
export function buildSections(sections) {
  if (!(sections || []).length) return '';
  let html = '<div class="insight-findings" id="report-findings">';
  html += '<div class="insight-findings-head"><div class="insight-report-title">研究发现</div>';
  html += '<div class="insight-report-meta"><span class="insight-chip">' +
    esc(String(sections.length)) + ' 章 · ' +
    esc(String(sections.reduce((n, s) => n + ((s.themes || []).length), 0))) +
    ' 个主题</span></div></div>';
  // 背景说明：固定文案，解释这一部分对读者的用处（不随报告变化，不用 LLM）。
  html += '<p class="insight-findings-intro">这部分帮助你理解目标读者正在经历什么、卡在什么处境，' +
    '以及他们真正面临的困难与需求。通过这些发现，你可以找到值得深入表达的选题，' +
    '理解不同读者的处境与视角，也能避免用简单的道理去解释复杂的问题，' +
    '或把只对部分人有效的经验当成普遍答案。</p>';
  for (const s of sections) {
    html += '<section class="insight-section" id="section-' + esc(s.index) + '">';
    // 章首页式标题区：序号与标题分开，便于大号序号排版
    html += '<h2 class="insight-section-h2">' +
      '<span class="insight-section-num" aria-hidden="true">' + esc(ordinal(s.index)) + '.</span>' +
      '<span class="insight-section-name">' + esc(s.title) + '</span></h2>';
    // 章节导语：为什么这些主题在这一章。缺失时不占位。
    if (s.lead) {
      html += '<p class="insight-section-lead">' + esc(s.lead) + '</p>';
    }
    for (const t of (s.themes || [])) html += buildTheme(t);
    html += '</section>';
  }
  html += '</div>';
  return html;
}

/**
 * 阅读目录：单一全文导航，当前所在章节由高亮表达。
 *
 * ⚠️ 纯导航：不新增任何研究内容，也不改变阅读顺序。
 */
export function buildToc(view) {
  const sections = (view && view.sections) || [];
  const entries = [];
  if (view && view.overview) entries.push({ id: 'report-overview', label: '头版' });
  if (view && view.summary) entries.push({ id: 'report-summary', label: '一句话结论' });
  if (sections.length) entries.push({ id: 'report-findings', label: '研究发现', children: sections });
  if (view && (view.creator_advice || []).length) entries.push({ id: 'report-advice', label: '给创作者的建议' });
  // 方法区 / 附录由同一份 overview / boundary 数据构成，按相同条件判断是否会出现
  const b = (view && view.boundary) || {};
  const ov = (view && view.overview) || {};
  const hasMethods = !!(ov.task_goal || ov.content_angle || (ov.search_keywords || []).length ||
    (b.limitations || []).length);
  const hasAppendix = !!(Object.keys(ov.collection || {}).length || (b.warnings || []).length ||
    (b.open_questions || []).length || (b.layer_states || []).length);
  if (hasMethods) entries.push({ id: 'report-methods', label: '研究方法与局限' });
  if (hasAppendix) entries.push({ id: 'report-appendix', label: '附录' });
  if (!entries.length) return '';

  let html = '<aside class="insight-toc" id="reportToc" aria-label="阅读目录">';
  // 侧栏要知道自己在导航哪份报告（F20），而不只是一个控件
  const subject = view && view.overview && view.overview.subject;
  if (subject) html += '<div class="insight-toc-subject">' + esc(subject) + '</div>';
  html += '<div class="insight-toc-title">阅读目录</div><ol>';
  for (const e of entries) {
    html += '<li><a href="#' + esc(e.id) + '">' + esc(e.label) + '</a>';
    if (e.children) {
      html += '<ol class="insight-toc-sub">';
      for (const s of e.children) {
        html += '<li><a href="#section-' + esc(s.index) + '">' +
          esc(ordinal(s.index)) + '. ' + esc(s.title) + '</a></li>';
      }
      html += '</ol>';
    }
    html += '</li>';
  }
  html += '</ol></aside>';
  return html;
}

/**
 * 研究方法与局限：读者判断可信度所需的背景，始终可见。
 *
 * ⚠️ 只放「理解结果所需」的信息：研究目标、检索方式、研究局限。
 * 采集过程明细、整理提示、待解问题、层状态属于补充材料，见 buildAppendix。
 */
export function buildMethods(ov, b) {
  const goal = ov && ov.task_goal;
  const angle = ov && ov.content_angle;
  const keywords = (ov && ov.search_keywords) || [];
  const limitations = (b && b.limitations) || [];
  if (!goal && !angle && !keywords.length && !limitations.length) return '';

  let html = '<section class="insight-report-card insight-methods" id="report-methods">';
  html += '<div class="insight-report-head"><div class="insight-report-title">研究方法与局限</div></div>';
  html += kv('研究目标', goal);
  html += kv('内容角度', angle);
  html += kv('检索词', keywords.join('、'));
  if (limitations.length) {
    html += '<h3 class="insight-section-h3">局限</h3>';
    html += '<ul class="insight-next-list">' +
      limitations.map((x) => '<li>' + esc(x) + '</li>').join('') + '</ul>';
  }
  html += '</section>';
  return html;
}

/**
 * 附录：不影响主线阅读的补充材料，视觉最弱。
 *
 * ⚠️ 默认折叠，但不隐藏：采集过程明细、整理提示、待解问题、各分析层状态。
 */
export function buildAppendix(ov, b) {
  const coll = (ov && ov.collection) || {};
  const collRows = Object.keys(COLLECTION_LABEL)
    .filter((k) => coll[k] !== undefined && coll[k] !== null)
    .map((k) => '<li>' + esc(COLLECTION_LABEL[k]) + '：' + esc(coll[k]) + '</li>');

  const warnings = (b && b.warnings) || [];
  const openQuestions = (b && b.open_questions) || [];
  const states = (b && b.layer_states) || [];
  if (!collRows.length && !warnings.length && !openQuestions.length && !states.length) return '';

  const list = (items) => '<ul class="insight-next-list">' +
    items.map((x) => '<li>' + esc(x) + '</li>').join('') + '</ul>';

  let html = '<section class="insight-appendix" id="report-appendix">';
  html += '<div class="insight-appendix-label">附录</div>';
  if (collRows.length) {
    html += '<details class="insight-details"><summary>采集过程</summary>' +
      '<ul class="insight-next-list">' + collRows.join('') + '</ul></details>';
  }
  // ⚠️ 整理提示默认折叠，但不隐藏。
  if (warnings.length || openQuestions.length) {
    html += '<details class="insight-details"><summary>整理提示与待解问题</summary>';
    if (warnings.length) html += list(warnings);
    if (openQuestions.length) html += list(openQuestions);
    html += '</details>';
  }
  if (states.length) {
    html += '<details class="insight-details"><summary>各分析层状态</summary>' +
      '<div class="insight-report-meta">' + states.map((s) => {
        const bad = s.state !== 'ok';
        return '<span class="insight-chip' + (bad ? ' limit' : '') + '">' +
          esc(s.label) + '：' + esc(s.state_label) + '</span>';
      }).join('') + '</div></details>';
  }
  html += '</section>';
  return html;
}

/** 「暂无报告」提示（**不**渲染空壳）。 */
export function buildUnavailable(view) {
  const reason = (view && view.reason) || '暂无研究报告';
  return '<div class="insight-report-card"><div class="insight-overlay-empty">' +
    esc(reason) + '</div></div>';
}

/** 报告页地址（独立页面；`run` 仅用于校验归属，不提供切换）。 */
export function reportPageHref(view) {
  const sid = (view && view.session_id) || '';
  const rid = (view && view.run_id) || '';
  const q = [];
  if (sid) q.push('session=' + encodeURIComponent(sid));
  if (rid) q.push('run=' + encodeURIComponent(rid));
  return '/static/insight_report.html' + (q.length ? ('?' + q.join('&')) : '');
}

/**
 * 对话里的**报告预览入口卡**（不是完整报告）。
 *
 * ⚠️ 完整报告在独立页面：聊天流只放结论 + 语料底数 + 入口，
 * 避免把两千多字的报告塞进消息流。
 */
export function buildReportPreview(view) {
  if (!view || view.available === false) return buildUnavailable(view);
  const ov = view.overview || {};
  const corpus = ov.corpus || {};

  let html = '<div class="insight-report-preview">';
  html += '<div class="insight-report-head">';
  html += '<div class="insight-report-title">研究报告</div>';
  html += '<div class="insight-report-meta">';
  for (const key of Object.keys(CORPUS_LABEL)) {
    if (corpus[key] !== undefined && corpus[key] !== null) {
      html += '<span class="insight-chip">' + esc(corpus[key]) + ' ' +
        esc(CORPUS_LABEL[key]) + '</span>';
    }
  }
  html += '</div></div>';
  if (view.summary) {
    html += '<div class="insight-report-summary">' + esc(view.summary) + '</div>';
  }
  html += '<a class="insight-btn" href="' + esc(reportPageHref(view)) +
    '" target="_blank" rel="noopener">查看完整报告 ↗</a>';
  html += '</div>';
  return html;
}

/**
 * 整份报告。
 *
 * ⚠️ 阅读顺序：概览 → 核心判断 → 目录 → 正文 → 边界。
 * 证据与来源材料始终在主题内折叠可查，不因为排版调整而丢失。
 * @param {object} view `GET .../research-report` 的响应
 * @returns {string} HTML
 */
export function buildReportLayerView(view) {
  if (!view || view.available === false) return buildUnavailable(view);
  let html = '';
  // 目录是整高左侧栏：必须在正文之前，且包住整份报告
  html += '<div class="insight-report-shell">';
  html += buildToc(view);
  html += '<div class="insight-report-main">';
  // 阅读顺序：提问（头版）→ 回答（正文）→ 建议 → 依据与限度（方法）→ 补充（附录）
  html += buildOverview(view.overview, (buildOpening(view.opening) + buildSummary(view.summary)));
  html += buildSections(view.sections);
  html += buildCreatorAdvice(view.creator_advice);
  html += buildMethods(view.overview, view.boundary);
  html += buildAppendix(view.overview, view.boundary);
  html += '</div></div>';
  return html;
}
