/**
 * 洞察工作空间 · API 封装与范围构造（模块 C · P4）
 *
 * ## ⚠️ 为什么**不**复用 `topic_research_core.js` 的 `topicApi`
 *
 * `topicApi` 含创作专属端点（`createHandoff` / `updateMaterialSelection` /
 * `selectDirection` / `runResearchTopics` / `assessAndRunExternalResearch` …）
 * ⇒ 洞察页面 import 它就等于**把创作业务带进洞察工作空间**。
 *
 * ⇒ 本模块**只声明洞察需要的端点**，一个创作端点都不带。
 *
 * ## ⚠️ 为什么**不**复用 `scopeBodyFromLatest()`
 *
 * 它**内部硬读** `localStorage['xhs_creator_reference']`（创作参考档案）
 * 与 CreatorMemory 开关 ⇒ 会把创作上下文带进洞察的采集请求。
 *
 * ⇒ 本模块**独立构造**范围请求体，且**显式清空**所有创作字段。
 *
 * ## 双保险
 *
 * 前端传干净 **+** 服务端 `research_path_guard.strip_creation_context` 强制剥离。
 */

/** 洞察默认采集条数（与服务端 standard 档一致）。 */
export const INSIGHT_TARGET_COUNT = 20;

/** 洞察路径标识（服务端据此强制剥离创作上下文）。 */
export const INSIGHT_RESEARCH_PATH = 'insight';

/* ── 通用 fetch ──────────────────────────────────────────────────────── */

async function api(path, opts) {
  const resp = await fetch(path, Object.assign({
    headers: { 'Content-Type': 'application/json' },
  }, opts || {}));
  let data = null;
  try {
    data = await resp.json();
  } catch (e) {
    data = null;
  }
  if (!resp.ok) {
    const detail = data && data.detail !== undefined ? data.detail : null;
    const err = new Error(
      (detail && typeof detail === 'object')
        ? (detail.message || detail.error || JSON.stringify(detail))
        : (detail || `HTTP ${resp.status}`)
    );
    err.status = resp.status;
    err.detail = detail;
    err.payload = data;
    throw err;
  }
  return data;
}

/* ── 范围请求体（洞察专属）────────────────────────────────────────────── */

/**
 * 构造洞察的采集范围请求体。
 *
 * ⛔ **显式清空**所有创作字段（不依赖服务端剥离）：
 * - `account_id` —— 账号定位是创作语义
 * - `creator_reference_profile_id` / `creator_reference_version` —— 创作参考档案
 * - `use_creator_memory` / `selected_memory_ids` / `current_direction_ids` —— CreatorMemory
 *
 * @param {string} text 用户本轮原话
 * @param {object} session 当前洞察会话
 * @param {object} opts `{targetCount}`
 */
export function buildInsightScopeBody(text, session, opts) {
  const o = opts || {};
  const count = Number(o.targetCount) > 0 ? Number(o.targetCount) : INSIGHT_TARGET_COUNT;
  return {
    user_query: String(text || '').trim(),
    clarification: null,
    conversation_context: null,
    topic_words: [],
    min_comments: 0,
    min_likes: 0,
    min_favorites: 0,
    target_count: count,
    // ⛔ 创作侧字段：一律不传
    account_id: null,
    creator_reference_profile_id: null,
    creator_reference_version: null,
    use_creator_memory: false,
    selected_memory_ids: null,
    current_direction_ids: null,
    // ⭐ 服务端据此走独立人设 + 强制剥离
    research_path: INSIGHT_RESEARCH_PATH,
  };
}

/* ── 洞察 API（只有洞察用得到的端点）─────────────────────────────────── */

export const insightApi = {
  /** 创建洞察会话（路径由服务端强制）。 */
  createSession(body) {
    return api('/research-sessions/insight', {
      method: 'POST',
      body: JSON.stringify(body || {}),
    });
  },
  getSession(sessionId) {
    return api('/research-sessions/' + encodeURIComponent(sessionId));
  },
  /**
   * 删除会话（复用**已存在**的 `DELETE /research-sessions/{id}`）。
   *
   * ⚠️ 服务端会同时终止该会话关联的采集任务并删掉会话记录。
   */
  deleteSession(sessionId) {
    return api('/research-sessions/' + encodeURIComponent(sessionId), {
      method: 'DELETE',
    });
  },
  /**
   * 更新会话（**洞察专属**用到的字段）。
   *
   * ⚠️ 模块 C · P4 · A3：洞察**必须**把 brief 落到服务端 ——
   *    `run_insight_research()` 硬依赖服务端 brief
   *    （前端内存里的 brief 它读不到 ⇒ 报告永远 `needs_clarification`）。
   *    ⛔ **不传** `user_goal_raw`（创建时已写，重复写无意义）。
   *    ⛔ **不传**任何创作字段（服务端守卫也会拦）。
   */
  patchSession(sessionId, body) {
    return api('/research-sessions/' + encodeURIComponent(sessionId), {
      method: 'PATCH',
      body: JSON.stringify(body || {}),
    });
  },
  /**
   * 追加一条消息（**已存在**的端点 —— 不新增重复能力）。
   *
   * ⚠️ 模块 C · P4 · A8：首条用户消息必须**真实落盘**到服务端。
   *    ⚠️ `role == "user"` **不经过**去重逻辑 ⇒ 调用方**不得**再本地 push 一份，
   *    否则会**双写**。⇒ 返回值即最新会话，前端用它刷新状态。
   */
  appendMessage(sessionId, body) {
    return api('/research-sessions/' + encodeURIComponent(sessionId) + '/messages', {
      method: 'POST',
      body: JSON.stringify(body || {}),
    });
  },
  /**
   * 洞察历史会话列表（**独立端点** —— 服务端保证只返回 insight 会话）。
   *
   * ⚠️ 不复用 `GET /research-sessions`（那个摘要**不含** `research_path`
   *    ⇒ 创作 + 洞察混合列表，无法只显示洞察）。
   */
  insightHistory(limit) {
    const q = Number(limit) > 0 ? '?limit=' + Number(limit) : '';
    return api('/research-sessions/insight-history' + q);
  },
  /** 洞察多轮对话（本路径专属）。 */
  insightChat(sessionId, body) {
    return api('/research-sessions/' + encodeURIComponent(sessionId) + '/insight-chat', {
      method: 'POST',
      body: JSON.stringify(body || {}),
    });
  },
  /** 采集预览（服务端按 `research_path` 走洞察门禁）。 */
  createPreview(body) {
    return api('/local-crawl/previews', {
      method: 'POST',
      body: JSON.stringify(body || {}),
    });
  },
  createRun(body) {
    return api('/local-crawl/runs', {
      method: 'POST',
      body: JSON.stringify(body || {}),
    });
  },
  getRun(runId) {
    return api('/local-crawl/runs/' + encodeURIComponent(runId));
  },
  /** 同步本轮采集到的材料（洞察只读，不做选材）。 */
  syncRunMaterials(sessionId, body) {
    return api('/research-sessions/' + encodeURIComponent(sessionId) + '/sync-run-materials', {
      method: 'POST',
      body: JSON.stringify(body || {}),
    });
  },
  /** 执行洞察研究（产出洞察报告）。`opts.from_stage` 指定则从该阶段重跑。 */
  runInsightResearch(sessionId, opts) {
    const from = (opts && opts.from_stage) || '';
    const q = from ? ('?from_stage=' + encodeURIComponent(from)) : '';
    return api('/research-sessions/' + encodeURIComponent(sessionId) + '/insight-research' + q, {
      method: 'POST',
      body: JSON.stringify({}),
    });
  },
  /**
   * 读取洞察管道阶段进度（只读，供轮询）。
   *
   * ⚠️ 数据来自后端 run 记录的 `pipeline` 子对象 ⇒ 前端只渲染，不推测。
   */
  getInsightProgress(sessionId) {
    return api('/research-sessions/' + encodeURIComponent(sessionId) + '/insight-progress');
  },
  /**
   * 读取**新**研究报告（`report_layer.json` 渲染视图，只读）。
   *
   * ⚠️ 这是洞察报告的**唯一**读取入口；旧 `exploration_report` 已退出。
   * ⚠️ 报告缺失时服务端返回 `available=false`（不是 404）⇒ 调用方显示提示。
   */
  getResearchReport(sessionId, runId) {
    const q = runId ? ('?run_id=' + encodeURIComponent(runId)) : '';
    return api('/research-sessions/' + encodeURIComponent(sessionId) + '/research-report' + q);
  },
};

/* ── 阶段文案（洞察自有，不复用创作的 STAGE_LABEL）─────────────────────── */

/** 洞察会话阶段 → 用户可读文案。 */
export const INSIGHT_STAGE_LABEL = {
  created: '已创建',
  clarifying: '等待澄清',
  brief_ready: '研究问题已明确',
  running: '采集运行中',
  materials_ready: '材料已就绪',
  evidence_ready: '洞察报告已生成',
  confirmed: '已完成',
};

/**
 * 采集状态 → 用户可读进度文案。
 *
 * ⚠️ **不复用**创作的 `humanCollectProgress` —— 那个函数在创作语境里
 * 带「摸底/定向」的业务含义（定向弹药是创作专属）。
 */
export function humanInsightProgress(st) {
  const info = st || {};
  const status = String(info.status || '').toLowerCase();
  if (status === 'queued') return '正在准备检索…';
  if (status === 'running') {
    const recalled = Number((info.progress && info.progress.recalled) || 0);
    if (recalled > 0) return '正在检索笔记（已找到 ' + recalled + ' 条）…';
    return '正在检索笔记…';
  }
  if (status === 'done' || status === 'completed') {
    const count = Number(info.count || 0);
    return count ? '已找到 ' + count + ' 条相关内容' : '检索完成';
  }
  if (status === 'failed') return '检索没成功，可以换个说法再试。';
  if (status === 'interrupted') return '检索被中断了，可以再试一次。';
  return '正在检索…';
}
