/**
 * 证据浮层 · 共享纯函数（模块 C · P4 · 方案 B）
 *
 * ## 为什么抽这个模块
 *
 * 「证据下钻浮层的内容模型」是**两条研究路径共用的通用能力**：
 * 它只描述「一段摘录 + 命中位置 + 上下文 + 归属边界」长什么样，
 * **不含任何创作业务语义**（方向、选材、写稿、交接一律无关）。
 *
 * ⇒ 洞察工作空间直接复用它，**不复制第二套**，也**不必**因此加载
 *   创作页面的业务模块（`topic_research_core.js` 内含方向/选材/交接等 40+ 导出）。
 *
 * ## 边界（硬约束）
 *
 * ⚠️ 本模块**只放纯函数**：
 * - 无 `document.` / `window.` / `localStorage` 访问
 * - 无网络请求
 * - 无创作专属字段（`confirmed_title` / `selected_opportunity` / …）
 *
 * ⇒ 洞察页面 import 本模块 ⇒ **结构上**不可能触达创作业务逻辑。
 */

/* ── 转义 ─────────────────────────────────────────────────────────── */

/**
 * HTML 转义（防注入）。
 *
 * ⚠️ **逐字照搬**创作页原实现（`String(s || '')`）——
 *    换成 `String(s == null ? '' : s)` 会让 `esc(0)` / `esc(false)` 的结果改变
 *    （原为 `''`，新为 `'0'` / `'false'`）⇒ 创作页面行为改变 ⇒ 不可。
 */
export function esc(s) {
  return String(s || '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');
}

/* ── 归属边界说明 ─────────────────────────────────────────────────── */

/**
 * 能力边界说明（不得省略，也不得夸大）。
 *
 * ⚠️ **不得**省略：采集层未保留评论 ID 时，归属未经核验 —— 这是诚实性底线。
 */
export function buildAttributionNote(caps) {
  const c = caps || {};
  if (c.attribution_verified === true && c.comment_ids_preserved === true) {
    return '';
  }
  if (c.scope === 'collected_only') {
    return '评论为本次采集到的子集；采集时未保留评论 ID，归属未经核验。';
  }
  return '采集时未保留评论 ID，评论归属未经核验。';
}

/* ── 评论上下文 ───────────────────────────────────────────────────── */

/** 评论上下文（命中 + 前后各 ≤2） */
export function buildCommentContext(drilldown) {
  const d = drilldown || {};
  const before = Array.isArray(d.before) ? d.before : [];
  const after = Array.isArray(d.after) ? d.after : [];
  const out = [];
  let i = 0;
  for (; i < before.length && i < 2; i++) {
    out.push({ text: String(before[i] || ''), matched: false });
  }
  out.push({ text: String(d.source_text || ''), matched: true });
  for (let j = 0; j < after.length && j < 2; j++) {
    out.push({ text: String(after[j] || ''), matched: false });
  }
  return out;
}

/* ── 失败原因文案 ─────────────────────────────────────────────────── */

/** 下钻失败原因 → 用户可读文案 */
export function reasonText(reason) {
  const r = String(reason || '');
  if (r === 'bundle_missing') return '这篇材料的原始内容已不可用。';
  if (r === 'excerpt_not_located') return '无法在这篇材料中定位到这段内容。';
  if (r === 'ambiguous_match') return '这段内容出现了多次，无法确定是哪一条。';
  if (r === 'not_in_research') return '该材料已不在当前研究范围。';
  return '无法读取原文。';
}

/* ── 新鲜度提示 ───────────────────────────────────────────────────── */

/** 新鲜度 → 用户可读提示 + 是否允许确认 */
export function freshnessNotice(freshness) {
  const f = String(freshness || '').toLowerCase();
  if (f === 'fresh') {
    return { level: 'ok', text: '', canConfirm: true };
  }
  if (f === 'stale') {
    return {
      level: 'warn',
      text: '这份结果基于较早的材料，可能已经过时了。重新研究后再确认。',
      canConfirm: false,
    };
  }
  if (f === 'unknown') {
    return {
      level: 'warn',
      text: '这是历史研究结果，无法确认是否仍对应当前研究范围，仅供参考。',
      canConfirm: false,
    };
  }
  return {
    level: 'warn',
    text: '暂时无法确认这份结果是否仍然有效。',
    canConfirm: false,
  };
}

/* ── 浮层内容模型 ─────────────────────────────────────────────────── */

/** 证据 → 浮层内容模型（模式 A：从研究发现点进来） */
export function buildEvidenceOverlayModel(drilldown, evidence) {
  const d = drilldown || {};
  const ev = evidence || {};
  const matched = !!d.matched;
  const body = {
    mode: 'evidence',
    state: matched ? 'ready' : 'failed',
    title: String(d.note_title || ev.noteTitle || ''),
    author: String(d.note_author || ev.noteAuthor || ''),
    url: d.note_url || '',
    metrics: d.note_metrics || {},
    excerpt: String(d.excerpt || ev.excerpt || ''),
    kind: String(d.kind || ev.kind || 'comment'),
    noteId: String(d.note_id || ev.noteId || ''),
    failureReason: matched ? '' : String(d.reason || '无法定位到原文'),
    commentsHeading: '',
    comments: [],
    boundaryNote: '',
  };

  if (!matched) {
    body.failureReason = reasonText(d.reason);
    return body;
  }

  if (body.kind === 'body') {
    // 正文证据：完整正文 + 突出摘录
    body.text = String(d.source_text || '');
    body.highlight = String(d.excerpt || ev.excerpt || '');
    body.commentsHeading = '';
  } else {
    // 评论证据：命中评论 + 前后各不超过 2 条上下文
    body.commentsHeading = '评论';
    body.comments = buildCommentContext(d);
    body.highlight = String(d.source_text || '');
  }

  const caps = d.capabilities || {};
  body.boundaryNote = buildAttributionNote(caps);
  return body;
}

/** 材料 → 浮层内容模型（模式 B：从材料索引点进来） */
export function buildNoteOverlayModel(detail) {
  const d = detail || {};
  const hasBody = !!d.has_body;
  const comments = Array.isArray(d.comments) ? d.comments : [];
  const body = {
    mode: 'note',
    state: 'ready',
    title: String(d.title || ''),
    author: String(d.author || ''),
    url: d.url || '',
    metrics: d.metrics || {},
    noteId: String(d.note_id || ''),
    text: String(d.body || ''),
    hasBody: hasBody,
    highlight: '',
    excerpt: '',
    commentsHeading: '评论',
    comments: [],
    commentsEmpty: comments.length === 0,
    commentsNote: String(d.comments_note || ''),
    failureReason: '',
    boundaryNote: '',
  };
  for (let i = 0; i < comments.length; i++) {
    body.comments.push({ text: String(comments[i] || ''), matched: false });
  }
  body.boundaryNote = buildAttributionNote(d.capabilities || {});
  return body;
}
