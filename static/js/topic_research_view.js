/**
 * S6：浮层式资料查看 + 抽屉交互
 *
 * ## 职责
 * - **浮层**：查看单条证据详情 / 完整笔记正文 + 已采集评论（**一套组件，两种模式**）
 * - **抽屉**：只保留材料索引、研究范围与局限，**默认收起**
 *
 * ## 交互契约
 * - 三种关闭：关闭按钮 / Esc / 点击遮罩
 * - 打开时锁定背景滚动，关闭后恢复
 * - 关闭后焦点**回到触发元素**，对话滚动位置保持不变
 *
 * ⚠️ **P4 · 方案 B**：内容模型已搬移到 `evidence_view_models.js`
 *    （洞察工作空间共用）⇒ 此处改为**直接 import 共享模块**，
 *    **不再** import `topic_research_core.js` ⇒ 本模块**不含创作业务依赖**。
 */
import {
  buildEvidenceOverlayModel,
  buildNoteOverlayModel,
  esc,
  freshnessNotice,
} from './evidence_view_models.js';

const OVERLAY_MAX_WIDTH = 860;
const VIEWPORT_RATIO = 0.92;

/* ── 浮层组件 ─────────────────────────────────────────────────────── */

export function createOverlay(opts) {
  const o = opts || {};
  const root = o.root;
  const panel = o.panel;
  const bodyEl = o.body;
  const titleEl = o.title;
  const metaEl = o.meta;
  const closeBtn = o.closeBtn;
  const backdrop = o.backdrop;

  let lastFocus = null;
  let open = false;
  let scrollLocked = false;

  function lockScroll() {
    if (scrollLocked) return;
    scrollLocked = true;
    const prev = document.body.style.overflow;
    document.body.style.overflow = 'hidden';
    document.body.dataset.__s6PrevOverflow = prev || '';
  }

  function unlockScroll() {
    if (!scrollLocked) return;
    scrollLocked = false;
    document.body.style.overflow = document.body.dataset.__s6PrevOverflow || '';
    delete document.body.dataset.__s6PrevOverflow;
  }

  function render(model) {
    if (!model) return;
    if (titleEl) titleEl.textContent = model.title || '未命名材料';
    if (metaEl) metaEl.innerHTML = renderMeta(model);
    if (bodyEl) bodyEl.innerHTML = renderBody(model);
  }

  function renderMeta(model) {
    const bits = [];
    if (model.author) bits.push(esc(model.author));
    const m = model.metrics || {};
    const labels = { likes: '赞', collects: '收藏', comments: '评论' };
    for (const key of ['likes', 'collects', 'comments']) {
      if (m[key] !== undefined && m[key] !== null && m[key] !== '') {
        bits.push(esc(labels[key]) + ' ' + esc(m[key]));
      }
    }
    let html = bits.join(' · ');
    if (model.url) {
      html += (html ? ' · ' : '') +
        '<a href="' + esc(model.url) + '" target="_blank" rel="noopener">查看来源 ↗</a>';
    }
    return html;
  }

  function renderBody(model) {
    if (model.state === 'failed') {
      return '<div class="s6-overlay-fail">' +
        '<p>' + esc(model.failureReason || '无法读取原文。') + '</p>' +
        '</div>';
    }
    let html = '';

    if (model.mode === 'evidence' && model.kind === 'body') {
      html += '<article class="s6-overlay-text">' + highlightText(model.text, model.highlight) + '</article>';
    } else if (model.mode === 'note') {
      if (model.hasBody) {
        html += '<article class="s6-overlay-text">' + esc(model.text) + '</article>';
      } else {
        html += '<div class="s6-overlay-empty">这篇材料没有采集到正文内容。</div>';
      }
    }

    if (model.comments && model.comments.length) {
      html += '<section class="s6-overlay-comments">' +
        '<h4>' + esc(model.commentsHeading || '评论') + '</h4>';
      for (const c of model.comments) {
        html += '<div class="s6-comment' + (c.matched ? ' is-matched' : '') + '">' +
          esc(c.text) + '</div>';
      }
      html += '</section>';
    } else if (model.mode === 'note' && model.commentsEmpty) {
      html += '<section class="s6-overlay-comments"><h4>评论</h4>' +
        '<div class="s6-overlay-empty">' +
        esc(model.commentsNote || '本次采集没有获取到评论原文。') +
        '</div></section>';
    } else if (model.mode === 'evidence' && model.kind === 'comment' && model.state === 'ready') {
      html += '<section class="s6-overlay-comments"><h4>评论</h4>' +
        '<div class="s6-overlay-empty">没有可展示的评论上下文。</div></section>';
    }

    if (model.boundaryNote) {
      html += '<p class="s6-overlay-boundary">' + esc(model.boundaryNote) + '</p>';
    }
    return html;
  }

  /** 正文 + 摘录高亮（转义后再插入标记） */
  function highlightText(text, needle) {
    const t = String(text || '');
    const n = String(needle || '').trim();
    if (!n) return esc(t);
    const idx = t.indexOf(n);
    if (idx < 0) return esc(t);
    return esc(t.slice(0, idx)) +
      '<mark class="s6-mark">' + esc(n) + '</mark>' +
      esc(t.slice(idx + n.length));
  }

  function show(model, trigger) {
    if (!root) return;
    lastFocus = trigger || document.activeElement;
    render(model);
    root.hidden = false;
    root.classList.add('is-open');
    open = true;
    lockScroll();
    if (closeBtn) closeBtn.focus();
  }

  function hide() {
    if (!open) return;
    open = false;
    if (root) {
      root.hidden = true;
      root.classList.remove('is-open');
    }
    unlockScroll();
    // 焦点回到触发元素
    if (lastFocus && typeof lastFocus.focus === 'function') {
      try { lastFocus.focus({ preventScroll: true }); } catch (_) { /* ignore */ }
    }
    lastFocus = null;
  }

  function onKeydown(e) {
    if (!open) return;
    if (e.key === 'Escape') {
      e.preventDefault();
      hide();
    }
  }

  if (root) {
    root.setAttribute('role', 'dialog');
    root.setAttribute('aria-modal', 'true');
  }
  if (closeBtn) closeBtn.addEventListener('click', hide);
  if (backdrop) backdrop.addEventListener('click', hide);
  document.addEventListener('keydown', onKeydown);

  return {
    show,
    hide,
    isOpen: () => open,
    render,
    destroy() {
      document.removeEventListener('keydown', onKeydown);
    },
  };
}

/* ── 抽屉（默认收起）──────────────────────────────────────────────── */

export function createDrawer(opts) {
  const o = opts || {};
  const drawer = o.drawer;
  const toggle = o.toggle;
  const label = o.label;
  const count = o.count;

  function setCount(n) {
    const num = Number(n || 0);
    if (label) label.textContent = '材料（' + num + '）';
    if (count) count.textContent = String(num);
    syncAria();
  }

  // aria-expanded 始终反映**当前真实状态**，不随计数刷新而错乱
  function syncAria() {
    if (toggle) toggle.setAttribute('aria-expanded', isOpen() ? 'true' : 'false');
  }

  function open() {
    if (!drawer) return;
    drawer.classList.add('is-open');
    drawer.setAttribute('aria-hidden', 'false');
    syncAria();
  }

  function close() {
    if (!drawer) return;
    drawer.classList.remove('is-open');
    drawer.setAttribute('aria-hidden', 'true');
    syncAria();
  }

  function toggleIt() {
    if (!drawer) return;
    if (drawer.classList.contains('is-open')) close();
    else open();
  }

  function isOpen() {
    return !!(drawer && drawer.classList.contains('is-open'));
  }

  // 默认收起（**必须**显式调用 —— 上面不再自动绑定点击）
  // ⚠️ close() 内部已调用 syncAria() → aria-expanded 由**唯一**同步点维护，
  //    初始化 / 打开 / 关闭走同一条路径，不会出现状态漂移。
  close();
  // ⚠️ **不**自动绑定 toggle 点击 —— 由页面统一管理，
  //    这样「用户偏好持久化」和「开关」是同一处逻辑，不会互相打架。

  return { open, close, toggle: toggleIt, isOpen, setCount };
}

/* ── 便捷入口 ─────────────────────────────────────────────────────── */

/**
 * 打开证据浮层（模式 A）。
 * @param {object} overlay  createOverlay 的返回值
 * @param {object} drilldown 下钻响应
 * @param {object} evidence 证据渲染模型
 * @param {HTMLElement} trigger 触发元素
 */
export function openEvidenceOverlay(overlay, drilldown, evidence, trigger) {
  const model = buildEvidenceOverlayModel(drilldown, evidence);
  overlay.show(model, trigger);
  return model;
}

/**
 * 打开材料浮层（模式 B）。
 * @param {object} overlay
 * @param {object} detail 材料详情响应
 * @param {HTMLElement} trigger
 */
export function openNoteOverlay(overlay, detail, trigger) {
  const model = buildNoteOverlayModel(detail);
  overlay.show(model, trigger);
  return model;
}

/** 新鲜度提示（供页面渲染） */
export { freshnessNotice };

/** 浮层尺寸常量（供样式与测试共用） */
export const OVERLAY_SIZE = { maxWidth: OVERLAY_MAX_WIDTH, viewportRatio: VIEWPORT_RATIO };
