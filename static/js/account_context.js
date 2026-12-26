/* Stage 5 · 账号上下文条（共享组件）
 *
 * 设计原则（Stage 5 评审决定 + P0 收紧）
 * --------------------------
 * 1. **三类身份分列**，不合并：
 *    - YAML 创作账号：当前使用的创作参考，**可选择；默认不选**
 *    - Module B 数据：Dataset / Analysis，**仅在实际任务上下文中显示**
 *    - CreatorMemory：经验空间绑定状态，**遵守现有绑定规则**
 * 2. **未建立验证过的映射时不得合并显示**。
 * 3. **上下文条只放必要行**：当前创作账号 / 当前任务数据 / 下一步。
 * 4. **读取失败 ≠ 数量为 0**。失败时显示「暂不可获取」。
 * 5. **默认无 YAML**：不得因列表非空就自动选中第一项；无效 localStorage 清空为未选。
 */
(function (global) {
  'use strict';

  var STORAGE_KEY = 'xhs_current_account_id';
  var EVENT = 'xhs:account-context-change';

  var state = {
    accounts: [],
    accountsOk: true,
    current: '',
  };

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
      return localStorage.getItem(STORAGE_KEY) || '';
    } catch (e) {
      return '';
    }
  }

  function setAccountId(accountId) {
    var v = (accountId || '').trim();
    try {
      if (v) localStorage.setItem(STORAGE_KEY, v);
      else localStorage.removeItem(STORAGE_KEY);
    } catch (e) {
      /* localStorage 不可用时静默降级 */
    }
    state.current = v;
    global.dispatchEvent(new CustomEvent(EVENT, { detail: { accountId: v } }));
  }

  function currentAccount() {
    var id = state.current || getAccountId();
    if (!id) return null;
    for (var i = 0; i < state.accounts.length; i++) {
      if (state.accounts[i].account_id === id) return state.accounts[i];
    }
    return null;
  }

  /**
   * 载入 YAML 账号列表（只读）。
   * 失败不抛错 —— 调用方按 accountsOk=false 处理，避免把失败当空列表。
   * 已成功载入过则复用结果（避免轮询时反复请求）。
   *
   * P0：无效/缺失选择 → 保持「无 YAML」，绝不自动落到第一个账号。
   */
  var accountsPromise = null;
  function loadAccounts(force) {
    if (!force && accountsPromise) return accountsPromise;
    accountsPromise = fetch('/api/creator-memory/accounts')
      .then(function (r) {
        if (!r.ok) throw new Error('HTTP ' + r.status);
        return r.json();
      })
      .then(function (j) {
        state.accounts = (j && j.accounts) || [];
        state.accountsOk = true;
        var cur = getAccountId();
        var exists = !!(cur && state.accounts.some(function (a) {
          return a.account_id === cur;
        }));
        if (cur && !exists) {
          // 当前选择已不存在（YAML 被删/改名）→ 清空为未选，不自动顶替
          setAccountId('');
        } else {
          state.current = exists ? cur : '';
          if (!exists && cur) {
            try { localStorage.removeItem(STORAGE_KEY); } catch (e) { /* ignore */ }
          }
        }
        return state.accounts;
      })
      .catch(function () {
        state.accounts = [];
        state.accountsOk = false;
        accountsPromise = null; // 允许下次重试
        return [];
      });
    return accountsPromise;
  }

  function emptyLabel(opts) {
    return (opts && opts.emptyLabel) || '默认无 YAML';
  }

  function renderSelect(host, opts) {
    var acct = currentAccount();
    var bindingText, bindingCls;
    if (!state.accountsOk) {
      bindingText = '账号列表暂不可获取';
      bindingCls = 'mut';
    } else if (!acct) {
      bindingText = '未选择创作账号';
      bindingCls = 'mut';
    } else if (acct.bound && acct.simulated) {
      bindingText = '模拟身份（已绑定）';
      bindingCls = 'sim';
    } else if (acct.bound) {
      bindingText = 'CreatorMemory 已绑定';
      bindingCls = 'ok';
    } else {
      bindingText = 'CreatorMemory 未绑定';
      bindingCls = 'mut';
    }

    var curId = state.current || getAccountId() || '';
    var emptySel = !curId ? ' selected' : '';
    var optsHtml =
      '<option value=""' + emptySel + '>' + esc(emptyLabel(opts)) + '</option>' +
      state.accounts.map(function (a) {
        var tag = a.simulated ? '［模拟］' : '';
        var label = tag + a.account_id + (a.bound ? '（已绑定）' : '（未绑定）');
        var sel = a.account_id === curId ? ' selected' : '';
        return '<option value="' + esc(a.account_id) + '"' + sel + '>' + esc(label) + '</option>';
      }).join('');

    var taskRow = '';
    if (opts.taskLabel) {
      taskRow =
        '<div class="ac-line"><span class="ac-k">当前任务数据</span>' +
        '<span class="ac-v">' + esc(opts.taskLabel) + '</span></div>';
    }

    var nextRow = '';
    if (opts.nextAction && opts.nextAction.text) {
      nextRow =
        '<div class="ac-line"><span class="ac-k">下一步</span>' +
        '<a class="ac-next" href="' + esc(opts.nextAction.href || '#') + '">' +
        esc(opts.nextAction.text) + '</a>' +
        (opts.nextAction.hint
          ? '<span class="ac-hint">' + esc(opts.nextAction.hint) + '</span>'
          : '') +
        '</div>';
    }

    host.className = 'ac-bar';
    host.innerHTML =
      '<div class="ac-line"><span class="ac-k">创作账号</span>' +
      '<select class="ac-sel" id="acAccountSel"' +
      (state.accountsOk ? '' : ' disabled') + '>' +
      (state.accountsOk
        ? optsHtml
        : '<option value="">（暂不可获取）</option>') +
      '</select>' +
      '<span class="ac-pill ' + bindingCls + '">' + esc(bindingText) + '</span>' +
      '</div>' +
      taskRow +
      nextRow;

    var sel = host.querySelector('#acAccountSel');
    if (sel) {
      if (!state.accountsOk) sel.disabled = true;
      sel.addEventListener('change', function () {
        setAccountId(sel.value);
        if (typeof opts.onAccountChange === 'function') {
          opts.onAccountChange(sel.value);
        }
      });
    }
  }

  /** 平铺卡片选账号：默认无 YAML + 各账号一项，点击即选；列表过长时容器内滚动。 */
  function renderRail(host, opts) {
    var curId = state.current || getAccountId() || '';
    var items = [
      {
        id: '',
        label: emptyLabel(opts),
        hint: '不注入账号配置',
      },
    ].concat(state.accounts.map(function (a) {
      var tag = a.simulated ? '［模拟］' : '';
      return {
        id: a.account_id,
        label: tag + a.account_id,
        hint: a.bound
          ? (a.simulated ? '模拟 · 已绑定经验' : '已绑定经验')
          : '未绑定经验',
      };
    }));

    var listHtml = items.map(function (it) {
      var active = it.id === curId;
      return (
        '<button type="button" class="ac-rail-item' + (active ? ' is-active' : '') + '" ' +
        'data-account-id="' + esc(it.id) + '"' + (active ? ' aria-pressed="true"' : ' aria-pressed="false"') + '>' +
        '<span class="ac-rail-label">' + esc(it.label) + '</span>' +
        '<span class="ac-rail-hint">' + esc(it.hint) + '</span>' +
        '</button>'
      );
    }).join('');

    var status;
    if (!state.accountsOk) {
      status = '账号列表暂不可获取';
    } else if (!curId) {
      status = '当前：无 YAML（仅按本次主题）';
    } else {
      status = '当前：' + curId + '（风格/方向参考）';
    }

    host.className = 'ac-rail';
    host.innerHTML =
      (state.accountsOk
        ? '<div class="ac-rail-list" role="group" aria-label="账号 YAML 列表">' + listHtml + '</div>'
        : '<p class="ac-rail-sub">' + esc(status) + '</p>') +
      '<p class="ac-rail-status">' + esc(status) + '</p>';

    host.querySelectorAll('.ac-rail-item').forEach(function (btn) {
      btn.addEventListener('click', function () {
        var id = btn.getAttribute('data-account-id') || '';
        setAccountId(id);
        if (typeof opts.onAccountChange === 'function') {
          opts.onAccountChange(id);
        }
      });
    });
  }

  /**
   * 渲染上下文条。
   * @param {HTMLElement} host 容器
   * @param {object} opts
   *   opts.taskLabel  {string|null}
   *   opts.nextAction {object|null}
   *   opts.onAccountChange {function|null}
   *   opts.variant {'select'|'rail'} 默认 select；rail=左侧点选列表
   *   opts.emptyLabel {string} 无账号选项文案
   */
  function render(host, opts) {
    if (!host) return;
    opts = opts || {};
    if (opts.variant === 'rail') {
      renderRail(host, opts);
    } else {
      renderSelect(host, opts);
    }

    if (!host._acBound) {
      host._acBound = true;
      global.addEventListener(EVENT, function () {
        if (host.isConnected === false) return;
        render(host, opts);
      });
    }
  }

  function ensureStyles() {
    if (document.getElementById('acBarStyles')) return;
    var css =
      '.ac-bar{background:#fff;border:1px solid #F0DCC0;border-radius:12px;' +
      'padding:10px 14px;margin:0 0 12px;font-size:.86rem;color:#3B2A1C}' +
      '.ac-line{display:flex;align-items:center;gap:8px;flex-wrap:wrap;min-height:26px}' +
      '.ac-line+.ac-line{margin-top:4px}' +
      '.ac-k{color:#6B5344;font-weight:800;font-size:.78rem;min-width:88px}' +
      '.ac-sel{border:1.5px solid #F0DCC0;border-radius:8px;padding:4px 8px;font:inherit;' +
      'background:#fff;color:#3B2A1C;max-width:280px}' +
      '.ac-pill{border-radius:999px;padding:1px 9px;font-size:.74rem;font-weight:800;' +
      'background:#F6EFE6;color:#6B5344}' +
      '.ac-pill.ok{background:#E8F5E9;color:#2E7D32}' +
      '.ac-pill.sim{background:#FFF3E0;color:#B26A00}' +
      '.ac-v{font-weight:700}' +
      '.ac-next{color:#D4722A;font-weight:800}' +
      '.ac-hint{color:#6B5344;font-weight:600;font-size:.78rem}' +
      '.ac-rail{background:#fff;border:1px solid #F0DCC0;' +
      'padding:12px;font-size:.82rem;color:#3B2A1C;height:100%;min-width:0;border-radius:16px}' +
      '.ac-rail-list{display:grid;grid-template-columns:repeat(auto-fill,minmax(170px,1fr));gap:8px}' +
      '.ac-rail-item{display:flex;flex-direction:column;align-items:flex-start;gap:2px;width:100%;' +
      'text-align:left;border:1.5px solid #F0DCC0;border-radius:10px;background:#FFF9F0;' +
      'padding:9px 11px;cursor:pointer;font:inherit;color:#3B2A1C;transition:border-color .15s,background .15s}' +
      '.ac-rail-item:hover{border-color:#E8893A}' +
      '.ac-rail-item.is-active{border-color:#D4722A;background:#FFE2C4;box-shadow:0 0 0 2px rgba(232,137,58,.2)}' +
      '.ac-rail-label{display:block;font-weight:800;font-size:.8rem;line-height:1.3;max-width:100%;' +
      'overflow:hidden;text-overflow:ellipsis;white-space:nowrap}' +
      '.ac-rail-hint{display:block;font-size:.68rem;color:#6B5344;margin-top:2px;font-weight:600}' +
      '.ac-rail-status{margin-top:10px;font-size:.72rem;color:#6B5344;font-weight:700;line-height:1.4}' +
      '@media (max-width:640px){.ac-rail-list{grid-template-columns:1fr}}';
    var el = document.createElement('style');
    el.id = 'acBarStyles';
    el.textContent = css;
    document.head.appendChild(el);
  }

  /**
   * 页面级初始化：在指定容器挂载上下文条。
   * @param {string|HTMLElement} hostOrId
   * @param {object} opts 同 render
   */
  function mount(hostOrId, opts) {
    var host = typeof hostOrId === 'string'
      ? document.getElementById(hostOrId)
      : hostOrId;
    if (!host) return Promise.resolve(null);
    ensureStyles();
    return loadAccounts().then(function () {
      render(host, opts);
      return host;
    });
  }

  global.AccountContext = {
    STORAGE_KEY: STORAGE_KEY,
    EVENT: EVENT,
    mount: mount,
    render: render,
    loadAccounts: loadAccounts,
    getAccountId: getAccountId,
    setAccountId: setAccountId,
    currentAccount: currentAccount,
    /** 已载入的 YAML 账号列表（只读快照）。 */
    get accounts() { return state.accounts.slice(); },
    /** 账号列表是否载入成功（false = 读取失败，不等于空列表）。 */
    get accountsOk() { return state.accountsOk; },
    esc: esc,
  };
})(window);
