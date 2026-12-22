/* Stage 5 · 5.3 首页轻量待办提示（前端聚合已有只读 API）
 *
 * 四类待办**保持独立**，不混成含义模糊的「待处理」：
 *   candidate          → 待审核经验（YAML 账号，需已绑定才能取到）
 *   provisional        → 需复核经验（YAML 账号，需已绑定才能取到）
 *   Stage 3 in_progress→ 待评估实验（Module B 数据）
 *   未确认的导入 orphan → 待处理导入（Module B 数据）
 *
 * 硬约束（评审已确认）：
 * 1. **读取失败 ≠ 数量为 0** → 该项显示「暂不可获取」。
 * 2. **Module B 的待办不得归属到当前 YAML 创作账号名下**。
 *    → 经验类按账号取；实验类与导入类按数据自身身份取，**不带账号名**。
 * 3. **不新增后端端点**，全部用已有只读接口。
 * 4. **仅在确有事项时显示**；无事项时首页不出现空的待办模块。
 * 5. **轻量提示**，不做成待办仪表盘 —— 每类一行 + 一个入口链接。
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

  function getAccountId() {
    try {
      if (global.AccountContext && global.AccountContext.getAccountId) {
        return global.AccountContext.getAccountId() || '';
      }
    } catch (e) { /* ignore */ }
    try {
      return localStorage.getItem('xhs_current_account_id') || '';
    } catch (e) {
      return '';
    }
  }

  /** 读取失败时返回 {error:'...'}，绝不返回 0 冒充成功。 */
  function fetchJson(url) {
    return fetch(url)
      .then(function (r) {
        if (!r.ok) throw new Error('HTTP ' + r.status);
        return r.json();
      })
      .then(function (j) { return { data: j }; })
      .catch(function (e) {
        return { error: (e && e.message) || String(e) };
      });
  }

  /**
   * 待审核经验（candidate）—— 属 YAML 账号。
   * 账号未绑定时**不是 0**，而是「未绑定」→ 无可审核项，视为 0 项但需区分说明。
   */
  function countCandidates(accountId) {
    if (!accountId) {
      return Promise.resolve({ count: 0, note: '未选择账号' });
    }
    return fetchJson('/api/creator-memory/entries?status=candidate&limit=500&account_id='
      + encodeURIComponent(accountId))
      .then(function (res) {
        if (res.error) return { error: res.error };
        if (!res.data.bound) return { count: 0, note: '账号未绑定' };
        return { count: res.data.count || 0 };
      });
  }

  /** 需复核经验（provisional）—— 属 YAML 账号。 */
  function countProvisional(accountId) {
    if (!accountId) {
      return Promise.resolve({ count: 0, note: '未选择账号' });
    }
    return fetchJson('/api/creator-memory/entries?status=provisional&limit=500&account_id='
      + encodeURIComponent(accountId))
      .then(function (res) {
        if (res.error) return { error: res.error };
        if (!res.data.bound) return { count: 0, note: '账号未绑定' };
        return { count: res.data.count || 0 };
      });
  }

  /**
   * 待评估实验（Stage 3 in_progress）—— 属 Module B 数据。
   * **不带账号归属**：这是数据集层面的实验记录，与某个 YAML 创作账号无关。
   */
  function countPendingExperiments() {
    return fetchJson('/api/module-b-experiments?limit=500')
      .then(function (res) {
        if (res.error) return { error: res.error };
        const rows = res.data.experiments || [];
        return { count: rows.filter(function (e) { return e.status === 'in_progress'; }).length };
      });
  }

  /**
   * 待处理导入（未确认归属的 orphan）—— 属 Module B 数据。
   * 用列表接口的 orphan_count 字段（单次请求，不逐个拉详情）。
   *
   * 同时返回首个有 orphan 的 dataset_id：处理界面在「个人用」页，
   * 跳转必须带上数据集参数，否则用户到了页面还要自己找是哪一条。
   */
  function countImportOrphans() {
    return fetchJson('/api/own-account/datasets?limit=200')
      .then(function (res) {
        if (res.error) return { error: res.error };
        var rows = res.data.datasets || [];
        var sum = 0;
        var firstId = '';
        for (var i = 0; i < rows.length; i++) {
          var c = rows[i].orphan_count || 0;
          sum += c;
          if (c > 0 && !firstId) firstId = rows[i].dataset_id || '';
        }
        return { count: sum, datasetId: firstId };
      });
  }

  /**
   * 聚合四类待办。每一类**独立**：一类失败不影响其他类。
   */
  function aggregate() {
    var accountId = getAccountId();
    return Promise.all([
      countCandidates(accountId),
      countProvisional(accountId),
      countPendingExperiments(),
      countImportOrphans(),
    ]).then(function (r) {
      return {
        accountId: accountId,
        candidate: r[0],       // 待审核经验
        provisional: r[1],     // 需复核经验
        inProgress: r[2],      // 待评估实验
        orphan: r[3],          // 待处理导入
      };
    });
  }

  /**
   * 渲染首页待办条。
   * @param {HTMLElement} host
   * @param {object} agg aggregate() 的结果
   */
  function render(host, agg) {
    if (!host) return;
    var items = [
      { key: 'candidate', label: '待审核经验', res: agg.candidate, href: '/static/creator_memory.html?status=candidate' },
      { key: 'provisional', label: '需复核经验', res: agg.provisional, href: '/static/creator_memory.html?status=provisional' },
      { key: 'inProgress', label: '待评估实验', res: agg.inProgress, href: '/static/module_b_experiment.html' },
      { key: 'orphan', label: '待处理导入', res: agg.orphan,
        href: (agg.orphan && agg.orphan.datasetId)
          ? '/static/own_account.html?dataset_id=' + encodeURIComponent(agg.orphan.datasetId) + '#import'
          : '/static/own_account.html#import' },
    ];

    var anyPending = false;
    var anyError = false;
    var rows = items.map(function (it) {
      var res = it.res || {};
      var numHtml, noteHtml = '';
      if (res.error) {
        // 读取失败 → 「暂不可获取」，绝不显示 0
        anyError = true;
        numHtml = '<span class="todo-na">暂不可获取</span>';
      } else {
        var n = res.count || 0;
        if (n > 0) anyPending = true;
        numHtml = '<span class="todo-n' + (n ? '' : ' zero') + '">' + n + '</span>';
        if (res.note) {
          noteHtml = ' <span class="hint" style="margin:0">（' + esc(res.note) + '）</span>';
        }
      }
      var go = '';
      if (!res.error && (res.count || 0) > 0) {
        go = ' <a class="todo-go" href="' + esc(it.href) + '">去处理 ›</a>';
      }
      return '<div class="todo-row">'
        + '<span class="todo-label">' + esc(it.label) + '</span>'
        + numHtml + noteHtml + go
        + '</div>';
    });

    // 无事项 → 首页不出现空的待办模块
    // 但若存在读取失败 → 必须显示「暂不可获取」，不得静默隐藏（否则用户以为没有待办）
    if (!anyPending && !anyError) {
      host.innerHTML = '';
      return;
    }
    host.innerHTML = rows.join('');
  }

  /**
   * 载入并渲染。失败时显示「暂不可获取」而不是静默隐藏。
   */
  function load(hostId) {
    var host = typeof hostId === 'string' ? document.getElementById(hostId) : hostId;
    if (!host) return Promise.resolve(null);
    return aggregate().then(function (agg) {
      render(host, agg);
      return agg;
    });
  }

  global.TodoBar = {
    aggregate: aggregate,
    render: render,
    load: load,
    esc: esc,
  };
})(window);
