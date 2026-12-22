/* Stage 5 · 5.4 内容方向（direction）共享逻辑
 *
 * 为什么需要它
 * ------------
 * CreatorMemory 的注入链路要求**方向级经验必须与当前方向相交**，
 * 而后端只在收到 `current_direction_ids` 时才可能注入方向级经验。
 * Stage 4 起前端就只「读」这个字段、从不「写」——
 * 结果是方向级经验**永远无法注入**（方向匹配形同虚设）。
 *
 * 硬约束（评审确认，不得违反）
 * --------------------------------
 * 1. **方向 id 必须来自真实分析结果**（`ContentDirection.direction_id`），
 *    **不得**把方向名称（name）当作 id 使用。
 * 2. **不得**由后端按主题推断 direction_id —— 推断会削弱方向级严格匹配。
 * 3. **方向可以为空**：没有分析上下文时，方向为空**不阻断**独立创作。
 * 4. **不改变 Stage 2 的业务逻辑**，只读取既有分析结果。
 * 5. **不扩大 CreatorMemory 的匹配范围** —— 这里只负责「把当前方向填上」。
 *
 * 数据来源（全部是已有只读接口，不新增端点）：
 *   GET /api/module-b-analysis/runs/{analysis_id}
 *     → account_synthesis.content_directions[].{direction_id, name}
 */
(function (global) {
  'use strict';

  function esc(s) {
    return String(s == null ? '' : s)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  /**
   * 从分析结果里取出真实的方向列表。
   * 只接受有 direction_id 的项 —— **没有 id 的方向不参与传递**（不得用名称顶替）。
   * @returns {Array<{direction_id:string,name:string}>}
   */
  function extractDirections(analysis) {
    if (!analysis) return [];
    var syn = analysis.account_synthesis || {};
    var dirs = syn.content_directions || [];
    var out = [];
    var seen = {};
    for (var i = 0; i < dirs.length; i++) {
      var d = dirs[i] || {};
      var id = (d.direction_id || '').trim();
      if (!id) continue;          // ← 没有真实 id 就不传，绝不用 name 顶替
      if (seen[id]) continue;
      seen[id] = true;
      out.push({ direction_id: id, name: (d.name || '').trim() || id });
    }
    return out;
  }

  /**
   * 拉取某个分析的方向列表（只读）。
   * @returns {Promise<{ok:boolean, directions:Array, analysis_id:string, error?:string}>}
   */
  function fetchDirections(analysisId) {
    var aid = (analysisId || '').trim();
    if (!aid) {
      return Promise.resolve({ ok: false, directions: [], analysis_id: '', error: '未指定分析' });
    }
    return fetch('/api/module-b-analysis/runs/' + encodeURIComponent(aid))
      .then(function (r) {
        if (!r.ok) throw new Error('HTTP ' + r.status);
        return r.json();
      })
      .then(function (j) {
        return { ok: true, directions: extractDirections(j), analysis_id: aid };
      })
      .catch(function (e) {
        return {
          ok: false, directions: [], analysis_id: aid,
          error: (e && e.message) || String(e),
        };
      });
  }

  /**
   * 从 URL 查询串里解析方向参数。
   * 接受逗号分隔的 direction id 列表（与后端 `current_direction_ids` 一致）。
   * 只保留形如 id 的非空项。
   */
  function parseDirectionIdsFromQuery(search) {
    var q = new URLSearchParams(search || '');
    var raw = q.get('current_direction_ids') || q.get('direction_ids') || '';
    return raw
      .split(',')
      .map(function (s) { return s.trim(); })
      .filter(Boolean);
  }

  function parseAnalysisIdFromQuery(search) {
    var q = new URLSearchParams(search || '');
    return (q.get('analysis_id') || '').trim();
  }

  /**
   * 把方向 id 写进 CreatorMemory 偏好（localStorage）。
   * 与 `use_creator_memory` / `selectedIds` 共用同一个 key —— 三处页面共享。
   */
  function saveDirectionIds(ids) {
    var clean = (ids || []).map(function (s) { return (s || '').trim(); }).filter(Boolean);
    var payload = {
      enabled: false,
      selectedIds: [],
      directionIds: clean,
    };
    try {
      var raw = localStorage.getItem('xhs_creator_memory_prefs');
      if (raw) {
        var prev = JSON.parse(raw);
        payload.enabled = !!prev.enabled;
        payload.selectedIds = Array.isArray(prev.selectedIds) ? prev.selectedIds : [];
      }
    } catch (e) { /* ignore */ }
    try {
      localStorage.setItem('xhs_creator_memory_prefs', JSON.stringify(payload));
    } catch (e) { /* ignore */ }
    return payload;
  }

  function readDirectionIds() {
    try {
      var raw = localStorage.getItem('xhs_creator_memory_prefs');
      if (!raw) return [];
      var obj = JSON.parse(raw);
      return Array.isArray(obj.directionIds) ? obj.directionIds.slice() : [];
    } catch (e) {
      return [];
    }
  }

  /**
   * 在页面上渲染方向选择（轻量：多选下拉 + 提示）。
   * @param {HTMLElement} host
   * @param {object} opts
   *   opts.directions  [{direction_id, name}]
   *   opts.selected    [direction_id]
   *   opts.analysisId  string
   *   opts.onChange    function(directionIds)
   *   opts.emptyHint   string  没有方向时的提示文案
   */
  function renderDirectionPicker(host, opts) {
    if (!host) return;
    opts = opts || {};
    var dirs = opts.directions || [];
    var selected = (opts.selected || []).slice();

    if (!dirs.length) {
      host.innerHTML = '<span class="hint">'
        + esc(opts.emptyHint || '没有分析上下文时方向留空 —— 不影响独立创作。')
        + '</span>';
      return;
    }

    var optsHtml = dirs.map(function (d) {
      var sel = selected.indexOf(d.direction_id) >= 0 ? ' selected' : '';
      return '<option value="' + esc(d.direction_id) + '"' + sel + '>'
        + esc(d.name) + '</option>';
    }).join('');

    host.innerHTML =
      '<select multiple size="' + Math.min(4, Math.max(2, dirs.length)) + '" '
      + 'class="dirSel" id="dirSel" style="max-width:100%;min-width:220px">'
      + optsHtml
      + '</select>'
      + '<div class="hint" style="margin:4px 0 0">'
      + '按 Ctrl / Cmd 可多选。方向 id 来自本次分析的真实方向，不做推断。'
      + '</div>';

    var sel = host.querySelector('#dirSel');
    if (sel && typeof opts.onChange === 'function') {
      sel.addEventListener('change', function () {
        var picked = Array.prototype.slice.call(sel.selectedOptions).map(function (o) { return o.value; });
        opts.onChange(picked);
      });
    }
  }

  global.DirectionPicker = {
    esc: esc,
    extractDirections: extractDirections,
    fetchDirections: fetchDirections,
    parseDirectionIdsFromQuery: parseDirectionIdsFromQuery,
    parseAnalysisIdFromQuery: parseAnalysisIdFromQuery,
    saveDirectionIds: saveDirectionIds,
    readDirectionIds: readDirectionIds,
    renderDirectionPicker: renderDirectionPicker,
  };
})(window);
