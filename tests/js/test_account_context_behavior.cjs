/* 5.1 账号上下文条行为验证（最小 DOM 模拟，无浏览器依赖）
 *
 * 目的：真实验证「切换账号 → 写 localStorage → 广播事件 → 回调触发 → 重绘」
 * 而不只是字符串匹配。
 */
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const SRC = fs.readFileSync(
  path.join(__dirname, '..', '..', 'static', 'js', 'account_context.js'),
  'utf8'
);

let failures = 0;
function check(name, cond, extra) {
  if (cond) {
    console.log('OK   ' + name);
  } else {
    failures++;
    console.log('FAIL ' + name + (extra ? '  -> ' + extra : ''));
  }
}

/** 极简 DOM：只需 select 的 value / options / change 事件。 */
function makeEnv({ fetchImpl, accountRows }) {
  const listeners = {};
  const localStorage = {
    _d: {},
    getItem(k) { return Object.prototype.hasOwnProperty.call(this._d, k) ? this._d[k] : null; },
    setItem(k, v) { this._d[k] = String(v); },
    removeItem(k) { delete this._d[k]; },
  };

  const selectEl = {
    value: '',
    innerHTML: '',
    disabled: false,
    isConnected: true,
    _handlers: {},
    addEventListener(type, fn) { (this._handlers[type] = this._handlers[type] || []).push(fn); },
    querySelector() { return selectEl; },
    dispatch(type) { (selectEl._handlers[type] || []).forEach((f) => f()); },
  };

  const host = {
    className: '',
    innerHTML: '',
    isConnected: true,
    _handlers: {},
    querySelector(sel) { return sel === '#acAccountSel' ? selectEl : null; },
    addEventListener(type, fn) { (host._handlers[type] = host._handlers[type] || []).push(fn); },
  };

  const styleEl = { id: '', textContent: '' };
  const document = {
    getElementById(id) {
      if (id === 'accountContext') return host;
      if (id === 'acBarStyles') return styleEl;
      return null;
    },
    createElement() { return { id: '', textContent: '' }; },
    head: { appendChild() {} },
    querySelector() { return null; },
  };

  const window = {
    localStorage,
    document,
    dispatchEvent(ev) { (listeners[ev.type] || []).forEach((f) => f(ev)); },
    addEventListener(type, fn) { (listeners[type] = listeners[type] || []).push(fn); },
    CustomEvent: function (type, init) { this.type = type; this.detail = init && init.detail; },
  };
  window.window = window;

  const sandbox = {
    window,
    document,
    localStorage,
    CustomEvent: window.CustomEvent,
    fetch: fetchImpl,
    console,
    Promise,
    Array,
    Object,
    String,
    setTimeout,
  };
  sandbox.globalThis = sandbox;
  vm.createContext(sandbox);
  vm.runInContext(SRC, sandbox);
  return { window, host, selectEl, localStorage, listeners };
}

const ACCOUNT_ROWS = {
  accounts: [
    { account_id: 'dragon_anime_account', file: 'dragon_anime_account.yaml', owner_account_key: '', bound: false },
    { account_id: 'bound_account', file: 'bound.yaml', owner_account_key: 'own_abc123', bound: true },
  ],
};

function makeFetch(mode) {
  return function (url) {
    if (url === '/api/creator-memory/accounts') {
      if (mode === 'fail') return Promise.reject(new Error('network down'));
      return Promise.resolve({ ok: true, json: () => Promise.resolve(ACCOUNT_ROWS) });
    }
    return Promise.reject(new Error('unexpected url ' + url));
  };
}

(async function run() {
  // ---------- 场景 1：正常载入 + 切换账号 ----------
  {
    const env = makeEnv({ fetchImpl: makeFetch('ok') });
    const AC = env.window.AccountContext;

    let changedTo = null;
    let eventFired = false;
    env.window.addEventListener(AC.EVENT, (ev) => {
      eventFired = true;
      changedTo = ev.detail && ev.detail.accountId;
    });

    await AC.mount('accountContext', {
      onAccountChange: (id) => { changedTo = id; },
    });

    check('上下文条已渲染', env.host.className === 'ac-bar', env.host.className);
    check('默认无 YAML（不自动选第一项）', AC.getAccountId() === '', AC.getAccountId());
    check('空选项文案存在', env.host.innerHTML.includes('默认无 YAML'));
    check('未选择时显示未选择创作账号', env.host.innerHTML.includes('未选择创作账号'));
    check('已绑定账号也出现在选项里', env.host.innerHTML.includes('bound_account（已绑定）'));

    // 切换到已绑定账号
    env.selectEl.value = 'bound_account';
    env.selectEl.dispatch('change');

    check('切换后 localStorage 已更新',
      env.localStorage.getItem('xhs_current_account_id') === 'bound_account',
      env.localStorage.getItem('xhs_current_account_id'));
    check('切换事件已广播', eventFired);
    check('事件携带新账号 id', changedTo === 'bound_account', String(changedTo));
    check('绑定状态随之更新为已绑定',
      env.host.innerHTML.includes('CreatorMemory 已绑定'), env.host.innerHTML.slice(0, 200));
    check('重绘后仍保留新账号选中',
      env.host.innerHTML.includes('value="bound_account" selected'),
      env.host.innerHTML.slice(0, 300));

    // 可切回无 YAML
    env.selectEl.value = '';
    env.selectEl.dispatch('change');
    check('可清空为无 YAML', AC.getAccountId() === '', AC.getAccountId());
    check('清空后移除 localStorage',
      env.localStorage.getItem('xhs_current_account_id') == null);
  }

  // ---------- 场景 1b：左侧 rail 点选 ----------
  {
    const env = makeEnv({ fetchImpl: makeFetch('ok') });
    const AC = env.window.AccountContext;
    // rail 用 querySelectorAll('.ac-rail-item')，最小 DOM 需补上
    const buttons = [];
    env.host.querySelectorAll = function (sel) {
      if (sel === '.ac-rail-item') return buttons;
      return [];
    };
    const origRenderBind = env.host.querySelector;
    env.host.querySelector = function (sel) {
      if (sel === '#acAccountSel') return env.selectEl;
      return null;
    };
    // 覆盖 innerHTML setter 不够；改为在 mount 后手工模拟 click API
    await AC.mount('accountContext', { variant: 'rail', emptyLabel: '默认无 YAML' });
    check('rail 已渲染', env.host.className === 'ac-rail', env.host.className);
    check('rail 默认无 YAML', AC.getAccountId() === '', AC.getAccountId());
    check('rail 含默认项文案', env.host.innerHTML.includes('默认无 YAML'));
    check('rail 列出账号', env.host.innerHTML.includes('dragon_anime_account'));

    AC.setAccountId('dragon_anime_account');
    check('rail 可程序化选中账号', AC.getAccountId() === 'dragon_anime_account');
    AC.setAccountId('');
    check('rail 可程序化清空', AC.getAccountId() === '');
  }

  // ---------- 场景 2：读取失败 ----------
  {
    const env = makeEnv({ fetchImpl: makeFetch('fail') });
    const AC = env.window.AccountContext;
    await AC.mount('accountContext', {});
    check('读取失败显示暂不可获取',
      env.host.innerHTML.includes('暂不可获取'), env.host.innerHTML.slice(0, 200));
    check('读取失败不当成空账号（显示未选择/不可获取）',
      !env.host.innerHTML.includes('CreatorMemory 已绑定'));
  }

  // ---------- 场景 3：账号列表为空仍可选「无 YAML」----------
  {
    const env = makeEnv({
      fetchImpl: () => Promise.resolve({ ok: true, json: () => Promise.resolve({ accounts: [] }) }),
    });
    await env.window.AccountContext.mount('accountContext', {});
    check('列表为空仍可保留无 YAML 选项', env.selectEl.disabled === false);
    check('列表为空时默认仍是无 YAML',
      env.window.AccountContext.getAccountId() === '');
  }

  console.log();
  console.log(failures === 0 ? 'ALL PASS' : 'FAILURES: ' + failures);
  process.exit(failures === 0 ? 0 : 1);
})();
