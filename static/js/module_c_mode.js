/**
 * 模块 C · 模式选择（研究路径选择点）
 *
 * ## 定位
 * 统一入口 → 选择研究路径 → 进入对应工作空间。
 * ⚠️ **模式选择在「会话创建之前」** —— 研究路径在建会话时固化，创建后不可变
 *    （决策 13）。所以这里的选择就是「路径选择点」。
 *
 * ## 隔离原则
 * - 本模块**不含任何业务逻辑**，只做「选路径 → 跳页面」。
 * - 创作研究路径**不改变** `topic_research.html` 的任何既有行为
 *   （⚠️ 只在 `localStorage` 写一个「期望路径」，由目标页读取）。
 * - 洞察路径由 `insight_research.html` 自行建会话并传 `research_path='insight'`。
 */

/** 合法研究路径（与服务端 `session_store.RESEARCH_PATHS` 对齐）。 */
export const RESEARCH_PATHS = Object.freeze(['creation', 'insight']);

/** 默认路径（= 缺省行为 = 旧行为）。 */
export const DEFAULT_RESEARCH_PATH = 'creation';

/** 存放「本次选择的路径」的 localStorage 键。 */
export const PATH_STORAGE_KEY = 'xhs_research_path';

/** 读取已选路径（未选过 ⇒ 缺省 creation）。 */
export function readResearchPath() {
  try {
    const raw = window.localStorage.getItem(PATH_STORAGE_KEY) || '';
    const key = String(raw).trim().toLowerCase();
    return RESEARCH_PATHS.includes(key) ? key : DEFAULT_RESEARCH_PATH;
  } catch (_) {
    return DEFAULT_RESEARCH_PATH;
  }
}

/** 记住已选路径（供目标页建会话时使用）。 */
export function writeResearchPath(path) {
  const key = String(path || '').trim().toLowerCase();
  if (!RESEARCH_PATHS.includes(key)) return DEFAULT_RESEARCH_PATH;
  try {
    window.localStorage.setItem(PATH_STORAGE_KEY, key);
  } catch (_) {
    /* localStorage 不可用（隐私模式）⇒ 忽略，由 URL 参数兜底 */
  }
  return key;
}

/** 清除已选路径（新会话开始时用，避免沿用上一次的模式）。 */
export function clearResearchPath() {
  try {
    window.localStorage.removeItem(PATH_STORAGE_KEY);
  } catch (_) {
    /* ignore */
  }
}

/**
 * **已开放的研究路径**。
 */
export const OPEN_RESEARCH_PATHS = Object.freeze(['creation', 'insight']);

/** 该路径是否已对外开放。 */
export function isResearchPathOpen(path) {
  const key = String(path || '').trim().toLowerCase();
  return OPEN_RESEARCH_PATHS.includes(key);
}

/**
 * 模式说明文案（供选择页渲染）。
 * ⚠️ 「不可切换」的提示是**产品约束**，必须在选择页就讲清楚。
 */
export const RESEARCH_PATH_INFO = Object.freeze({
  creation: {
    title: '创作研究',
    desc: '我想写什么？值得写吗？—— 先和助手把主题、角度聊清楚，再顺着去写。',
    href: '/static/topic_research.html',
    badge: '选题 → 素材 → 写稿',
    open: true,
  },
  insight: {
    title: '用户与内容洞察',
    desc: '这个领域的人在讨论什么？—— 看清用户真实经历、需求与疑问，形成洞察报告。',
    href: '/static/insight_research.html',
    badge: '探索 → 分析 → 洞察报告',
    open: true,
  },
});

/**
 * 选择并跳转。
 * @param {string} path 'creation' | 'insight'
 */
export function goResearchPath(path) {
  const key = writeResearchPath(path);
  const info = RESEARCH_PATH_INFO[key];
  if (!info) return;
  // ⚠️ 未开放的路径 ⇒ 不跳转（决策 9：P1 不对外开放）
  if (info.open === false) return;
  window.location.href = info.href;
}
