/**
 * 选题对齐页 · 纯逻辑 / API 封装（无 DOM）
 * 由 topic_research.html 以 <script type="module"> import
 *
 * ⚠️ **P4 · 方案 B**：以下 7 个纯函数已搬移到 `evidence_view_models.js`
 *    （洞察工作空间共用）⇒ 此处改为**转出**，导出名与签名**逐字不变** ⇒
 *    创作页面的 import 与行为**完全不受影响**。
 *    - esc / buildAttributionNote / buildCommentContext
 *    - buildEvidenceOverlayModel / buildNoteOverlayModel
 *    - reasonText / freshnessNotice
 */
import {
  esc,
  buildAttributionNote,
  buildCommentContext,
  buildEvidenceOverlayModel,
  buildNoteOverlayModel,
  reasonText,
  freshnessNotice,
} from './evidence_view_models.js';

export {
  esc,
  buildAttributionNote,
  buildCommentContext,
  buildEvidenceOverlayModel,
  buildNoteOverlayModel,
  reasonText,
  freshnessNotice,
};

export const STAGE_LABEL = {
  created: '已创建',
  clarifying: '等待澄清',
  brief_ready: '待确认 Brief',
  running: '采集运行中',
  materials_ready: '摸底样本已就绪',
  sample_ready: '摸底样本研讨中',
  opportunities: '初步方向建议',
  intent_ready: '意向已收敛，可定向采集',
  evidence_ready: '弹药就绪，可去写稿',
  confirmed: '研究成果已保存',
};

/** 选题对齐：少量代表性样本即可，勿海采 */
export const DEFAULT_RESEARCH_COUNT = 10;

/** index 可为 0，禁止用 if (idx) 这类 Falsy 判断 */
export function isValidOppIndex(idx) {
  return idx !== null && idx !== undefined && Number(idx) >= 0 && !Number.isNaN(Number(idx));
}

export function hasOppSelection(selectedOppIndex, session) {
  if (isValidOppIndex(selectedOppIndex)) return true;
  const sel = session && session.selected_opportunity;
  if (!sel) return false;
  if (isValidOppIndex(sel.index)) return true;
  return !!(sel.title || sel.snapshot);
}

export function hasCrawlPreview(session) {
  return !!(session && session.crawl_preview && session.crawl_preview.preview_id);
}

export function hasMaterialRefs(session, materialsLength) {
  const n = materialsLength || 0;
  return n > 0 || !!(session && session.material_refs && (session.material_refs.note_ids || []).length);
}

export function hasResearchBrief(session) {
  return !!(session && session.research_brief);
}

/**
 * 是否已有**创作承诺**（决定能不能交写稿）。
 *
 * ⚠️ **纯提取**：原实现是 `topic_research.html` 内的私有函数
 * `hasCreationCommitForWrite()`（`topic_research.html:2191-2202`）。
 * 本函数是**逐字等价**的提取，**不改语义** ——
 * 提取目的是让 A+B 的四态提示状态机可在 Node 单测中完整覆盖。
 *
 * ## 判定依据（四者任一非空）
 * | 来源 | 字段 |
 * |---|---|
 * | Brief | `research_brief.creation_goal` |
 * | IntentPack | `intent_pack.confirmed_title` / `confirmed_angle` |
 * | 机会快照 | `selected_opportunity.title` / `selected_opportunity.snapshot.title` |
 *
 * ## ⚠️ 关键边界（P2 不变量）
 * **「已确认 Finding」不等于「有创作承诺」** ——
 * `research_findings_selection` **不在**判定依据里。
 * 仅有 accepted Finding 时本函数必须返回 `false`。
 */
export function hasCreationCommitForWrite(session) {
  const pack = (session && session.intent_pack) || {};
  const brief = (session && session.research_brief) || {};
  const sel = (session && session.selected_opportunity) || {};
  if (String(brief.creation_goal || '').trim()) return true;
  if (String(pack.confirmed_title || '').trim() || String(pack.confirmed_angle || '').trim()) {
    return true;
  }
  if (String(sel.title || '').trim()) return true;
  if (sel.snapshot && String(sel.snapshot.title || '').trim()) return true;
  return false;
}

/**
 * 是否有**当前任务有效**的创作承诺（S8 批次 4 · 出口③）。
 *
 * ⚠️ **与 `hasCreationCommitForWrite()` 的区别**
 * | 函数 | 回答的问题 |
 * |---|---|
 * | `hasCreationCommitForWrite` | 「有没有创作承诺」 |
 * | `hasCurrentTaskCreationCommit` | 「这个承诺是不是**当前任务**的」 |
 *
 * ⚠️ **为什么不合并成一个函数** ——
 * 「有没有」与「是否有效」是两个独立事实：
 * 旧 session 可能**有**承诺但那个承诺属于**上一轮任务**。
 * 计划 §7.4 要求把这两层**分开**判断。
 *
 * ## ⚠️ 判定逻辑（与后端 `creation_commit.resolve_creation_commit` **同口径**）
 * 1. 先用 `hasCreationCommitForWrite` 判「有没有承诺」；
 * 2. 没有 ⇒ `false`（`no_commitment`）。
 * 3. 有 ⇒ **按承诺来源**分开归属判定：
 *    - **只有** `brief.creation_goal` ⇒ Brief 随每次研究请求**整体替换**
 *      ⇒ 天然属于当前任务 ⇒ 有任务身份即 `true`；
 *    - 含 `pack.confirmed_title` / `confirmed_angle` ⇒ 比对
 *      `intent_pack.creation_commit_task_id` 与**当前任务身份**：
 *      未绑定 ⇒ `false`（`unknown_task`）／任务身份取不到 ⇒ `false`（`unknown_task`）／
 *      两者不一致 ⇒ `false`（`stale_commitment`，旧承诺残留）／一致 ⇒ `true`。
 *
 * ## ⚠️ 当前任务身份的来源
 * 与后端 `research_authorization.current_task_id()` **同口径** ——
 * 授权记录优先，回退 `session.research_task_id`。
 *
 * @param {object} session
 * @returns {{ valid: boolean, reason: string }}
 */
export function hasCurrentTaskCreationCommit(session) {
  if (!hasCreationCommitForWrite(session)) {
    return { valid: false, reason: 'no_commitment' };
  }
  const pack = (session && session.intent_pack) || {};
  const brief = (session && session.research_brief) || {};
  const commitTask = String(pack.creation_commit_task_id || '').trim();
  const nowTask = currentResearchTaskId(session);

  // ⚠️ **两类承诺的归属语义不同**（与后端 `creation_commit.resolve_creation_commit` 同口径）：
  // | 来源 | 归属锚点 | 理由 |
  // |---|---|---|
  // | `brief.creation_goal` | Brief 本身 | Brief 随每次研究请求**整体替换** ⇒ 天然是当前任务的 |
  // | `pack.confirmed_title/angle` | `pack.creation_commit_task_id` | IntentPack 跨任务累积合并 ⇒ 需显式绑定 |
  const packTitle = String(pack.confirmed_title || '').trim();
  const packAngle = String(pack.confirmed_angle || '').trim();
  const briefGoal = String(brief.creation_goal || '').trim();

  // ⓪ 会话是**S8 批次 2 之前创建的老会话**
  //    ⇒ 不存在「跨任务残留」这回事 ⇒ 等价于旧行为，不堵死老会话的写稿路径。
  //
  // ⚠️⚠️ **判据不是「没有任务身份」** —— 那是**错的**：
  //    **批次 2 之后创建的新会话在授权之前也没有任务身份**
  //    ⇒ 按「没有任务身份」豁免会让**新会话绕过承诺归属校验**。
  // ⇒ 用 `isLegacySession()`（按 `research_authorization` 键是否存在判定）。
  if (isLegacySession(session)) return { valid: true, reason: 'ok' };

  // ① 只有 Brief 的创作目标（用户一开始就说明了创作意图）⇒ 不需要显式绑定
  if (briefGoal && !packTitle && !packAngle) {
    return { valid: true, reason: 'ok' };
  }

  // ② IntentPack 的确认方向 ⇒ 必须绑定到**当前任务**
  if (!commitTask) return { valid: false, reason: 'unknown_task' };
  if (commitTask !== nowTask) return { valid: false, reason: 'stale_commitment' };
  return { valid: true, reason: 'ok' };
}

// ── S8 批次 4.5 · M2-a：方向承诺 / 写稿就绪（**两个独立状态**）──────────
//
// ⚠️ 与后端 `app/services/research/creation_commit.py` **同口径**。
//
// | 状态 | 含义 | 允许做什么 |
// |---|---|---|
// | **方向已承诺** | 用户已点选创作方向 | 开始第二轮定向采集 |
// | **写稿已就绪** | 针对该方向的第二轮研究已完成 | 进入 Writer（出口③）|
//
// ⚠️ **写稿就绪 ≠ 勾了 Findings** —— 总计划不变量：
//    「确认发现 ≠ 决定以它为题写稿」。

/**
 * 当前 session 的**已确认方向**（空串 = 未选方向）。
 *
 * ⚠️ 只认 `intent_pack.confirmed_title` / `confirmed_angle`。
 * ⚠️ **不含** `brief.creation_goal`（那是任务起点，不是「点选了方向」）。
 * ⚠️ **不含** `selected_opportunity.title`（旧机会卡残留，可能是上一轮的方向）。
 */
export function currentDirection(session) {
  const pack = (session && session.intent_pack) || {};
  return (
    String(pack.confirmed_title || '').trim() ||
    String(pack.confirmed_angle || '').trim()
  );
}

/**
 * **方向已承诺** —— 用户已点选创作方向。
 *
 * ⚠️ 这是「可以开始第二轮定向采集」的门槛，
 *    **不是**写稿门槛（那是 `isWriteReady()`）。
 */
export function hasDirectionCommit(session) {
  return !!currentDirection(session);
}

/**
 * 本 session 是否是「**S8 批次 2 之前创建的老会话**」。
 *
 * ## ⚠️ 为什么不能用「没有任务身份」判老会话
 *
 * | 会话 | `research_task_id` | 是不是老会话？ |
 * |---|---|---|
 * | 批次 2 之前创建的老会话 | `undefined`（字段根本不存在） | ✅ 是 |
 * | **批次 2 之后创建的新会话**（尚未授权） | `null`（字段存在但为空） | ❌ 不是 |
 *
 * ⇒ 「没有任务身份」**不足以**区分两者 ——
 * 新会话在授权之前也没有任务身份 ⇒ 若按它豁免，
 * 新会话会**绕过全部写稿门禁**。
 *
 * ## ✅ 可靠判据：`research_authorization` 这个键是否存在
 * - 老会话 ⇒ 键**不存在**（批次 2 之前没有这个字段）
 * - 新会话 ⇒ 键**存在**（值可能是 `null`）
 *
 * ⚠️ 与后端 `creation_commit.is_legacy_session()` **同口径**。
 */
export function isLegacySession(session) {
  const sess = session && typeof session === 'object' ? session : {};
  return !Object.prototype.hasOwnProperty.call(sess, 'research_authorization');
}

/**
 * **当前是第几轮** —— 本轮该不该出正式 Findings。
 *
 * ## ⚠️ 判据 = **后端写的标记** `session.first_round`
 *
 * 后端在第一轮摸底采集完成时写 `true`，进入第二轮定向采集后写 `false`
 * （见后端 `routes_research_session.sync_run_materials`）。
 * ⇒ 前端**不推导**轮次，只读这个字段（与后端守卫 `creation_commit.is_first_round` 同源）。
 *
 * ## ⚠️ 返回值
 * | 值 | 含义 |
 * |---|---|
 * | `true` | **第一轮**（摸底与方向选择）⇒ 本轮**不出**正式 Findings |
 * | `false` | 第二轮或之后 ⇒ 正常出 Findings |
 * | `null` | **未知**（老会话 / 后端未写）⇒ **按老行为**处理（不特化） |
 *
 * ⚠️ `null` 刻意**不**当成 `true` ——
 * 老会话（批次 2 之前）没有轮次概念，**不得**因此改变它们的既有表现。
 *
 * @param {object} session
 * @returns {boolean|null}
 */
export function isFirstRound(session) {
  const sess = session && typeof session === 'object' ? session : {};
  const v = sess.first_round;
  if (v === true) return true;
  if (v === false) return false;
  return null;
}

/**
 * **写稿已就绪** —— 能否进入 Writer（出口③）。
 *
 * ## 判定顺序（与后端同口径，不可调换）
 * 1. **老会话豁免** —— 批次 2 之前创建的会话 ⇒ 放行（批次 4 既定原则）；
 * 2. 先判方向 —— 没方向 ⇒ `no_direction`；
 * 3. 再判 `session.deep_dive` 标记存在 —— 没有 ⇒ `no_deep_dive`；
 * 4. 后判绑定 —— 方向变了 / 任务变了 ⇒ 标记失效。
 *
 * @param {object} session
 * @returns {{ ready: boolean, reason: string }}
 */
export function isWriteReady(session) {
  // ⚠️ 老会话豁免（必须最先判 —— 否则老会话会因「没有方向」被误杀）
  if (isLegacySession(session)) return { ready: true, reason: 'ok' };

  // ⚠️ **承诺归属校验**（2026-12-01 补齐）。
  //    后端 `creation_commit.resolve_write_readiness` 的第一步就是它
  //    ⇒ 前端必须**同口径**，否则会出现
  //    「前端显示可以写稿 → 用户点了 → 后端 409 拒绝」。
  //
  //    ⚠️ 判定顺序与后端一致：承诺归属 → 方向 → 跳过第二轮 → 第二轮完成。
  const commit = hasCurrentTaskCreationCommit(session);
  if (!commit.valid) return { ready: false, reason: commit.reason };

  const direction = currentDirection(session);
  if (!direction) return { ready: false, reason: 'no_direction' };

  // ⚠️ **用户显式选择「仅用已选样本去写稿」** ⇒ 放行。
  //    用户已主动放弃第二轮 ⇒ 不得强迫他先跑第二轮。
  const pack = (session && session.intent_pack) || {};
  if (pack.allow_write_with_samples) return { ready: true, reason: 'ok' };

  const mark = (session && session.deep_dive) || null;
  if (!mark || typeof mark !== 'object') {
    return { ready: false, reason: 'no_deep_dive' };
  }

  const markDirection = String(mark.direction || '').trim();
  if (!markDirection || markDirection !== direction) {
    return { ready: false, reason: 'stale_direction' };
  }

  const markTask = String(mark.task_id || '').trim();
  const nowTask = currentResearchTaskId(session);
  if (markTask && nowTask && markTask !== nowTask) {
    return { ready: false, reason: 'stale_task' };
  }

  return { ready: true, reason: 'ok' };
}

/**
 * 当前 session 的**研究任务身份**（与后端同口径）。
 *
 * ⚠️ 授权记录是**权威来源**（它记着「本次授权属于哪个任务」）；
 *    回退 `session.research_task_id`。
 */
export function currentResearchTaskId(session) {
  const auth = (session && session.research_authorization) || {};
  const authTask = String(auth.task_id || '').trim();
  if (authTask) return authTask;
  return String((session && session.research_task_id) || '').trim();
}

/**
 * 决定「本次采集」使用哪个**任务身份**（task_id）。
 *
 * ## 语义（2026-12-01 用户裁决 · S8 批次 5 走查发现）
 *
 * **任务号代表「用户正在完成的创作任务」，不是「每一次采集」。**
 *
 * ```
 * 同一个创作任务：A
 * ├── 第一轮摸底：run_id = 采集记录 1
 * ├── 用户选择方向：承诺绑定 task_id = A
 * └── 第二轮定向：run_id = 采集记录 2（**新 run**）⇒ 仍属于 task_id = A
 * ```
 *
 * | 情形 | task_id | run_id |
 * |---|---|---|
 * | 第一轮摸底（`exploratory`） | **新建** | 新建 |
 * | 第二轮定向（`targeted`） | **沿用当前任务** | **新建** |
 * | 用户真正开启独立新任务 | 新建 | 新建 |
 *
 * ⚠️ **为什么第二轮必须沿用**：
 * 方向承诺绑定在 `intent_pack.creation_commit_task_id`（= 第一轮的任务）。
 * 若第二轮另起任务 ⇒ 承诺被判 `stale_commitment` ⇒
 * **交付卡（出口③）永不出现** ⇒ V6c 无法成立。
 * ⇒ 判据是**业务语义**（同一篇稿子的两个阶段），不是「为了让按钮出现」。
 *
 * ⚠️ **仍然保留的规则**（S8 批次 2）：「重新授权 = 新任务」——
 * 那是**用户重开一轮独立研究**（或重试）时的语义，
 * 与「当前任务按既定流程进入第二轮」**不是同一件事**。
 *
 * ⚠️ **run_id 绝不沿用** —— 第二轮必须是**新的采集记录**，
 * 否则后端会判定「本次授权的采集已完成」⇒ 复用旧 run ⇒ 新采集从未发生。
 *
 * @param {object} opts
 * @param {string} [opts.phase] 本轮采集阶段：`'exploratory'` | `'targeted'`
 * @param {string} [opts.currentTaskId] 当前任务身份（授权记录优先）
 * @param {string} [opts.newTaskId] 新的任务身份（由调用方生成）
 * @returns {string} 本次采集应使用的 task_id
 */
export function resolveCrawlTaskId(opts) {
  const o = opts || {};
  const phase = String(o.phase || 'exploratory').trim();
  const currentTaskId = String(o.currentTaskId || '').trim();
  const newTaskId = String(o.newTaskId || '').trim();
  // ⚠️ 第二轮定向 = 同一创作任务的第二阶段 ⇒ 沿用任务身份
  if (phase === 'targeted' && currentTaskId) return currentTaskId;
  return newTaskId || currentTaskId;
}

/**
 * 统计当前 Session 的**写稿选材**状态。
 *
 * ⚠️ 数据来源：`session.material_refs.notes[].selected_for_writing`
 * （前端**已持有**该数据 —— `skipToWriteWithSamples` 一直在读它）。
 *
 * ⚠️ **旧数据兼容**：与 `buildMaterialSelectionMap()` 用**同一套口径** ——
 * `notes[]` 全部缺 `selected_for_writing` 字段（历史会话）⇒ 视为**全选**
 * （与后端 `create_handoff_from_session` 的「回退全量 note_ids」一致）。
 * 否则页面会显示「0 篇已保留」，实际却交付全部材料。
 *
 * @returns {{ selectedCount: number, totalCount: number }}
 */
export function countMaterialSelection(session) {
  const refs = (session && session.material_refs) || {};
  const notes = Array.isArray(refs.notes) ? refs.notes : [];
  const total = (refs.note_ids || []).length;
  const { selectedMap, legacyDefaultAll } = buildMaterialSelectionMap(session);
  if (legacyDefaultAll) {
    return { selectedCount: Object.keys(selectedMap).length, totalCount: total };
  }
  let selectedCount = 0;
  for (const n of notes) {
    if (n && typeof n === 'object' && n.selected_for_writing) selectedCount += 1;
  }
  return { selectedCount, totalCount: total };
}

/**
 * A+B 收尾：**旧 Session**（`notes[]` 里**没有** `selected_for_writing` 字段）的选材默认态。
 *
 * ## 为什么需要这个函数
 *
 * 历史会话的 `material_refs.notes[]` 是**没有** `selected_for_writing` 字段的。
 * 后端对这种数据有明确约定（`handoff_store.create_handoff_from_session`）：
 *
 * > 「`notes` 存在但**缺少** `selected_for_writing` 字段」= **从未有过选材标记**
 * > ⇒ 回退**全量** `note_ids`（不拒绝创建 Handoff）
 *
 * ⇒ 后端语义：**旧数据 = 全部材料都会交给 Writer**。
 *
 * ⚠️ 若前端用 `!!n.get('selected_for_writing')` 解析旧数据，缺字段 ⇒ `false`
 * ⇒ 页面显示「全部未勾选」，但实际 Handoff 会交付**全部**材料
 * ⇒ **页面与实际行为不一致**（用户以为只交 0 篇，实际交 N 篇）。
 *
 * ## 判定规则（与后端严格对齐）
 *
 * | `material_refs.notes[]` 的形态 | 前端默认态 |
 * |---|---|
 * | **全部** note 都**缺** `selected_for_writing` 字段 | **默认全选**（= 后端回退全量） |
 * | **至少一条** note **带**该字段 | 逐条按 `true` / `false` 显示（**显式 false 绝不重勾**） |
 * | `notes[]` 为空 | 无默认态（不产生映射） |
 *
 * ⚠️ **「全部缺失」才回退全选** —— 只要有**任何一条**带标记，
 * 就说明用户已经表达过意图 ⇒ **必须逐条尊重**，绝不把显式 `false` 当成旧数据重勾。
 *
 * ⚠️ **A 方案（2026-11-26）**：「未设置」有两种形态 ——
 *    ① **键缺失**（磁盘上的历史 JSON）
 *    ② **值为 `null`**（经 API 序列化后，Pydantic `Optional[bool] = None`）
 *    ⇒ 两种都算「未设置」；**只判 `hasOwnProperty` 会把 `null` 误判成「主动取消」**。
 *
 * @param {Object} session
 * @returns {{ selectedMap: Object, hasExplicitFlags: boolean, legacyDefaultAll: boolean }}
 *   - `selectedMap`：`note_id -> boolean`（仅包含 `notes[]` 里出现过的 note）
 *   - `hasExplicitFlags`：是否**至少有一条**带 `selected_for_writing` 字段
 *   - `legacyDefaultAll`：是否为**旧数据**（全部缺字段）⇒ 默认全选
 */
export function buildMaterialSelectionMap(session) {
  const refs = (session && session.material_refs) || {};
  const notes = Array.isArray(refs.notes) ? refs.notes : [];
  const selectedMap = {};
  let hasExplicit = false;
  let total = 0;

  for (const n of notes) {
    if (!n || typeof n !== 'object') continue;
    const nid = String(n.note_id || '').trim();
    if (!nid) continue;
    total += 1;
    // ⚠️ **值为 `null` / `undefined` = 未设置**（与「键缺失」同等对待）。
    //    只有显式的 `true` / `false` 才算「用户已表达意图」。
    //    ⚠️ 只判 `hasOwnProperty` 不够 —— `null` 是「键存在但值为空」，
    //       `hasOwnProperty` 返回 `true` ⇒ 会被误判成「用户主动取消」。
    const raw = n.selected_for_writing;
    if (raw !== null && raw !== undefined) {
      hasExplicit = true;
      // ⚠️ 显式 false **必须**保留为 false —— 绝不重勾
      selectedMap[nid] = raw === true;
    }
  }
  // ⚠️ 旧数据：全部缺字段 ⇒ 默认全选（与后端「回退全量 note_ids」一致）
  const legacyDefaultAll = total > 0 && !hasExplicit;
  if (legacyDefaultAll) {
    for (const n of notes) {
      if (!n || typeof n !== 'object') continue;
      const nid = String(n.note_id || '').trim();
      if (nid) selectedMap[nid] = true;
    }
  }

  return { selectedMap, hasExplicitFlags: hasExplicit, legacyDefaultAll };
}

/**
 * A+B：材料卡「被哪条发现引用」的**反向索引**（前端现算，零后端改动）。
 *
 * ⚠️ 为什么前端现算：`ResearchNoteIndexItem` 不含引用关系，
 * 但 `research_topics.findings[].supporting_evidence/counter_evidence[].note_id` 含。
 * 后端补字段属契约扩展，收益低。
 *
 * @param {Array} findings 已有 finding 列表（含 supporting / counter 证据数组）
 * @returns {Object} `note_id -> [{ findingId, title, role }]`
 */
export function buildNoteReferenceMap(findings) {
  const out = {};
  const list = Array.isArray(findings) ? findings : [];
  for (const f of list) {
    if (!f || typeof f !== 'object') continue;
    const fid = String(f.findingId || '');
    const title = String(f.title || '');
    const push = (ev, role) => {
      const nid = String((ev && ev.noteId) || '').trim();
      if (!nid) return;
      if (!out[nid]) out[nid] = [];
      out[nid].push({ findingId: fid, title, role });
    };
    for (const ev of Array.isArray(f.supporting) ? f.supporting : []) push(ev, 'support');
    for (const ev of Array.isArray(f.counter) ? f.counter : []) push(ev, 'counter');
  }
  return out;
}

/**
 * A+B：创作流程的**四态编号提示**（说清「现在是第几步、做完去哪」）。
 *
 * ## 四态
 * | 态 | 条件 | 提示 |
 * |---|---|---|
 * | ① | 有发现、还没确认任何一条 | 先看发现：点「确认这条研究发现」，可以多选 |
 * | ② | 已确认发现、但没勾选材料 | 再选素材：点右上「材料 (N)」勾选要交给写稿的笔记 |
 * | ③ | 已确认发现 + 已勾材料、但无创作承诺 | 还要确认写什么：说清这次想写什么、面向谁、希望达到什么目的 |
 * | ④ | 已确认发现 + 已勾材料 + 有创作承诺 | 可以去写稿了：在交付卡片点「确定本次创作主题，交给写稿助手」 |
 *
 * ## ⚠️ 返回 `null` = **不干预**
 * 未命中任一态时返回 `null`，由调用方保留原有提示
 * （研究中 / 待澄清 / 摸底样本 / 交付就绪 等状态提示**不得被覆盖**）。
 *
 * @returns {string|null}
 */
export function computeCreationFlowHint(opts) {
  const o = opts || {};
  if (o.collecting || o.busy) return null;

  const findings = Array.isArray(o.findings) ? o.findings : [];
  if (!findings.length) return null;

  // ⚠️ **S8 批次 4.5 · M2-g · 第一轮特化**：
  //    第一轮（摸底与方向选择）**按设计不出正式 Findings**
  //    ⇒ 「先看发现 → 选素材 → 确认写什么 → 去写稿」这套四步提示**不适用**。
  //    ⇒ 换成第一轮该说的话：**先敲定方向**。
  //
  // ⚠️ 只在 `firstRound === true`（后端标记明确）时特化；
  //    `null`（老会话 / 未知）⇒ 保持原行为。
  if (o.firstRound === true) {
    return '方向还没敲定：先在下方跟助手聊定这次想写什么、面向谁；有方向后就能定向采集、拿到正式结论。';
  }

  const selectedMap = o.selectedMap || {};
  let acceptedCount = 0;
  for (const f of findings) {
    const fid = String((f && f.findingId) || '');
    if (fid && selectedMap[fid] === 'accepted') acceptedCount += 1;
  }

  const sel = countMaterialSelection(o.session);
  const matN = sel.totalCount;
  const matLabel = '材料 (' + matN + ')';

  // ① 有发现未选
  if (acceptedCount === 0) {
    return '① 先看发现：在上方研究卡片点「确认这条研究发现」，可以多选。确认研究发现不等于决定以它为题写稿。';
  }

  // ② 已选发现、未选材料
  if (sel.selectedCount === 0) {
    return '② 再选素材：点右上「' + matLabel + '」勾选要交给写稿的笔记（至少 1 篇）。未勾选的笔记不会作为完整素材进入写稿素材包。';
  }

  // ③ 已选发现 + 已选材料、但没有创作承诺
  if (!o.hasCreationCommit) {
    return '③ 还要确认写什么：在下方说清这次想写什么、面向谁、希望达到什么目的，或先跟助手聊定方向。';
  }

  // ④ 齐备
  return '④ 可以去写稿了：在交付卡片点「确定本次创作主题，交给写稿助手」。';
}

/**
 * 选题对齐对话流可用动作（底部不再堆按钮，由聊天流挂载）
 * @returns {{ showConfirmStart: boolean, showReanalyze: boolean, showSupplement: boolean, showGoWrite: boolean, hint: string }}
 */
export function computeTopicActions(opts) {
  const o = opts || {};
  const session = o.session || null;
  const stage = o.stage || (session && session.stage) || 'created';
  const materialsLength = o.materialsLength || 0;
  const oppCount = o.oppCount || 0;
  const hasSelectedOpp = !!o.hasSelectedOpp;
  const collecting = !!o.collecting;
  const busy = !!o.busy;

  const hasPreview = hasCrawlPreview(session);
  const hasMaterials = hasMaterialRefs(session, materialsLength);
  const hasBrief = hasResearchBrief(session);

  // 已有样本后不再催「开始找摸底笔记」（旧 crawl_preview 残留也不要露出来）
  const showConfirmStart =
    !busy &&
    !collecting &&
    hasPreview &&
    !hasMaterials &&
    stage !== 'running' &&
    stage !== 'confirmed';
  const pack = (session && session.intent_pack) || {};
  // ⚠️ **S8 批次 3（M5）**：补采入口的渲染条件放宽为
  //   「`targeted_keywords` 非空**且**仍是当前有效建议」。
  //
  // 旧条件只看「有材料 + 有 brief」⇒ 用户点了却必然被硬门槛拦住
  //   （要求先在输入框写要求）—— 而检索词本就该来自 `targeted_keywords`。
  //
  // ⚠️ **有效性**：建议关联到产生它的研究结果版本 ⇒ 研究结果更新后
  //   旧建议失效（`research_supplement.status === "stale"`）⇒ 不再展示。
  const sup = (session && session.research_supplement) || {};
  // ⚠️ **S8 批次 3 补充**：待确认建议里的关键词 = **用户已经看到的那一份**
  //   （阶段 A 未写入 `intent_pack`）⇒ 优先取它。
  const supProposalKeywords = (sup.keywords || [])
    .map((x) => String(x || '').trim())
    .filter(Boolean);
  const supKeywords = supProposalKeywords.length
    ? supProposalKeywords
    : (pack.targeted_keywords || [])
        .map((x) => String(x || '').trim())
        .filter(Boolean);
  // ⚠️ **只有合法的 pending 建议才展示入口** —— 否则用户点了必然被
  //   后端拒绝（`no_pending_supplement`）。这正是 V6b 暴露的问题。
  const supUsable =
    supKeywords.length > 0 && sup.status !== 'stale' && sup.status !== 'done';
  const showSupplement = !busy && !collecting && hasMaterials && hasBrief && supUsable;
  const readyTargeted = !!pack.ready_for_targeted_crawl || stage === 'intent_ready';
  const allowWriteSamples = !!pack.allow_write_with_samples;
  const evidenceReady =
    stage === 'evidence_ready' || stage === 'confirmed' || allowWriteSamples;
  const directionish =
    readyTargeted || !!pack.confirmed_title || !!pack.confirmed_angle;
  // B2.3：Assisted 去写稿须已有创作承诺（Brief.creation_goal 或确认方向）
  const briefCg =
    session && session.research_brief
      ? String(session.research_brief.creation_goal || '').trim()
      : '';
  const sel = (session && session.selected_opportunity) || {};
  const selTitle =
    String(sel.title || '').trim() ||
    String((sel.snapshot && sel.snapshot.title) || '').trim();
  const hasCreationCommit =
    !!briefCg ||
    !!String(pack.confirmed_title || '').trim() ||
    !!String(pack.confirmed_angle || '').trim() ||
    !!selTitle;
  // 已由采后 Discovery Brief 承担「看方向」；旧机会卡入口易干扰，永久关闭
  const showReanalyze = false;

  // ⚠️ **S8 批次 4.5 · M2-a**：**写稿已就绪**（不是「有创作承诺」）。
  //
  // ⚠️ **原判定是 `hasCreationCommit`** —— 它**已含** `selected_opportunity.title`
  //    ⇒ 用户点完方向承诺就成立 ⇒ **第一轮就能进写稿**，
  //    恰好违背「第二轮完成后才允许写稿」的核心目的。
  //
  // ⇒ 现在门禁是「**针对当前方向的第二轮研究已完成**」。
  // ⚠️ **不要求用户勾 Findings**（不变量：「确认发现 ≠ 决定以它为题写稿」）。
  const writeReady = isWriteReady(session);

  // ⚠️ **S8 批次 4.5 · M2-a**：**方向已承诺** ⇒ 可发起第二轮定向采集。
  // ⚠️ 与 `showGoWrite` **分开** —— 这正是本次要拆的两个状态。
  const directionCommitted = hasDirectionCommit(session);

  // 摸底后默认不催写稿；仅**第二轮定向研究完成**后展示交付卡
  const showGoWrite =
    !busy &&
    !collecting &&
    stage !== 'confirmed' &&
    hasBrief &&
    hasMaterials &&
    evidenceReady &&
    writeReady.ready;

  const showTargetedCrawl =
    !busy && !collecting && hasMaterials && !evidenceReady && directionish;
  const showSkipToWrite =
    !busy && !collecting && hasMaterials && !evidenceReady && directionish;

  // ── S8 批次 2：研究触发（`reuse` 场景）──────────────────────────────
  // ⚠️ 前端**不判定** material_mode —— 只判断「用户是否已授权 + 有没有材料可研究」。
  // ⚠️ `hasMaterials` 已在上面算出；授权状态来自 session。
  const auth = (session && session.research_authorization) || {};
  const authorized = !!auth.granted;
  const hasFindings = !!(o.findings && o.findings.length);
  // ⚠️ 已有 Findings 时**不**重复催触发（用户可以用「重新研究」入口）
  //
  // ⚠️ **S8 批次 4.5 · M2-g**：新增「**必须有已确认方向**」的条件。
  //
  // 第一轮（摸底）不再产生正式 Findings ⇒ `!hasFindings` 在第一轮恒为真
  // ⇒ 「开始研究」按钮会在第一轮就冒出来 ⇒ 但那时**没有方向**，
  //    后端守卫（`first_round_no_synthesis`）会直接拒绝 ⇒ 用户点了没反应。
  //
  // ⇒ 「开始研究」= **第二轮定向研究** ⇒ 必须先有方向。
  // ⚠️ 方向从哪来？用户在对话里跟 Agent 敲定方向 → 写入 `intent_pack`。
  //
  // ⚠️ **S8 批次 4.5 · 2026-12-01 修正**：第一轮**即使有方向也不显示**本按钮。
  //
  // ## 为什么
  // | 轮次 | `first_round` | 用户该做什么 | 对应按钮 |
  // |---|---|---|---|
  // | **第一轮** | `true` | 敲定方向 → **定向采集** | 「按敲定方向定向采集素材」 |
  // | **第二轮** | `false` | 出正式结论 | 「开始研究」 |
  //
  // ⚠️ 第一轮点「开始研究」⇒ 后端守卫（`first_round_no_synthesis`）直接拒绝
  //    ⇒ 前端没有该 status 分支 ⇒ **静默失败，用户什么都看不到**。
  // ⇒ 前端**不该提供这个入口**（不是修后端，是不让用户走到死路）。
  //
  // ⚠️ 判据 = 后端标记 `session.first_round`；`null`（老会话）⇒ **按老行为**。
  const firstRound = isFirstRound(session);
  const showResearch =
    !busy &&
    !collecting &&
    authorized &&
    hasMaterials &&
    hasBrief &&
    !hasFindings &&
    directionCommitted &&
    stage !== 'running' &&
    // ⚠️ 第一轮不出正式 Findings ⇒ 本入口专属第二轮
    firstRound !== true;

  // ── S8 批次 4.5 · 方案 A：第一轮「结束研究」入口 ──────────────────
  //
  // ⚠️ **为什么需要**：出口①的「结束研究」按钮**只在成果视图的操作条里**
  //    ⇒ 第一轮成果入口隐藏 ⇒ **进不去成果视图** ⇒ **点不到「结束研究」**
  //    ⇒ 死锁（用户「结束研究后空手而归」）。
  //
  // ⚠️ **判据**：第一轮 + 有材料 + **还没结束过** ⇒ 给一个出口。
  //    · 已结束 ⇒ 不重复给（成果视图里有「重新打开」）
  //    · 第二轮 ⇒ **不给**（成果视图里已有该按钮，避免两处重复）
  const closedAt = String((session && session.research_closed_at) || '').trim();
  const showCloseResearch =
    !busy &&
    !collecting &&
    firstRound === true &&
    hasMaterials &&
    !closedAt;

  let hint = '发送后，助手会帮你澄清方向；需要材料时会在回复下方给出下一步。';
  if (collecting) {
    hint = '正在找参考笔记。请等完成后再聊；发送不会推进、也不会打断采集。';
  } else if (hasMaterials && !evidenceReady) {
    hint = '摸底样本已在：直接问我对笔记的看法/分类；敲定方向后再定向采集或选用已选样本写稿。';
  } else if (showGoWrite) {
    hint = '弹药已就绪：可在交付卡片确认去写稿。';
  } else if (showConfirmStart) {
    hint = '方向已理解：可在回复下方点「开始找参考笔记」（摸底样本）。';
  }

  // ── A+B：创作流程四态提示 ──────────────────────────────────────
  // ⚠️ **不覆盖**上面的原有状态提示（研究中 / 待澄清 / 摸底 / 交付 / stale / unknown 等）。
  //    只有在「有研究成果 + 未在采集 + 弹药就绪」这一窄区间里，
  //    才用更具体的编号步骤替换通用话术（说清「现在是第几步、做完去哪」）。
  const flowHint = computeCreationFlowHint({
    session,
    findings: o.findings || [],
    selectedMap: o.selectedMap || {},
    hasCreationCommit: hasCreationCommitForWrite(session),
    // ⚠️ **S8 批次 4.5 · M2-g · 第一轮特化**：把后端标记传下去
    firstRound: isFirstRound(session),
    collecting,
    busy,
  });
  if (flowHint) hint = flowHint;

  return {
    showConfirmStart,
    showReanalyze,
    showSupplement,
    showGoWrite,
    hasCreationCommit,
    // ── S8 批次 4.5 · M2-a：两个独立状态 ──────────────────────────
    /** 方向已承诺（可发起第二轮定向采集） */
    directionCommitted,
    /** 写稿已就绪（可进入 Writer）；`.reason` 用于给用户解释为何还不行 */
    writeReady: writeReady.ready,
    writeReadyReason: writeReady.reason,
    showTargetedCrawl,
    showSkipToWrite,
    // S8 批次 2：研究触发（`reuse` 场景：已有材料 + 已授权 + 尚无 Findings）
    showResearch,
    // ── S8 批次 4.5 · 方案 A：第一轮「结束研究」入口 ──────────────────
    showCloseResearch,
    hasPreview,
    hasMaterials,
    hasBrief,
    hint,
  };
}

// ── S8 批次 4.5 · M2-f：材料与方向的相关度分组 ─────────────────────
//
// ⚠️ **问题**：摸底阶段的关键词是**泛**的（用户还在探索方向）
//    ⇒ 第一轮会采回一批**与最终方向无关**的泛池材料。
//    ⚠️ 混在一起显示 ⇒ 用户以为"材料库 22 篇都是相关的"，
//    而方向卡却说"仅 1 篇" ⇒ **观感矛盾**。
//
// ⚠️ **口径**（**硬关键词命中**，不做模糊匹配 —— 模糊口径会被
//    "解谜/氛围"这类泛词污染，反而分不开）：
//    从「当前方向」里抽出**作品名/专有名词**，
//    标题或正文里出现即算相关。
//
// ⚠️ **只改呈现**，**不改采集逻辑** ⇒ 零风险。

/**
 * 从一段文本里抽出「作品名 / 专有名词」候选。
 *
 * ⚠️ 规则（确定性，无 LLM）：
 *   ① `《…》` / `「…」` / `"…"` 包住的 ⇒ **一定是作品名**（权重最高）
 *   ② 书名号内的**去掉数字与后缀**（如「小小梦魇2」⇒「小小梦魇」）
 *   ③ 英文标题里 ≥3 字母的词（含空格分隔的短语）⇒ 作品名候选
 *
 * @param {string} text
 * @returns {string[]}
 */
export function extractWorkKeys(text) {
  const raw = String(text || '');
  if (!raw.trim()) return [];
  const out = [];
  const push = (s) => {
    const v = String(s || '').trim();
    if (!v || v.length < 2) return;
    if (out.indexOf(v) !== -1) return;
    out.push(v);
  };

  // ① 书名号 / 引号包裹
  const quoted = raw.match(/[《「『"'"]([^》」』"'"]{2,30})[》」』"'"]/g) || [];
  quoted.forEach((q) => {
    const inner = q.replace(/^[《「『"'"']+|[》」』"'"']+$/g, '').trim();
    // ② 去掉数字与常见后缀 ⇒「小小梦魇2」→「小小梦魇」
    const base = inner
      .replace(/[0-9０-９]+/g, '')
      .replace(/(游戏|评测|测评|通关|攻略|实况|录像|直播|漫画|动画|系列|篇)$/g, '')
      .trim();
    push(base);
    push(inner);
  });

  // ③ 英文作品名（**1~2 词**短语）
  // ⚠️ **只取 1~2 词** —— 作品名通常 ≤2 词（"Little Nightmares"）；
  //    但**不能**取整句（"Steam game review is good" ⇒ 永远匹配不上任何材料）。
  // ⚠️ 停用词（steam/game/review…）**不参与**短语拼接，也不单独成为关键词。
  const STOP_EN = new Set([
    'the', 'and', 'for', 'with', 'from', 'game', 'games', 'review', 'reviews',
    'steam', 'itch', 'play', 'nice', 'best', 'good', 'new', 'one', 'two',
    'video', 'made', 'part', 'you', 'your', 'this', 'that', 'are', 'was',
  ]);
  const words = (raw.match(/[A-Za-z][A-Za-z0-9'’]*/g) || []).map((w) => w.trim());
  const usable = words.filter((w) => w && !STOP_EN.has(w.toLowerCase()));
  usable.forEach((w) => {
    if (w.replace(/[^A-Za-z]/g, '').length < 4) return;
    push(w);
  });
  // ⚠️ 相邻 2 词组合（作品名多为双词）
  for (let i = 0; i + 1 < usable.length; i++) {
    const pair = usable[i] + ' ' + usable[i + 1];
    // ⚠️ 两个词都太短 ⇒ 不足以当作品名
    if (usable[i].replace(/[^A-Za-z]/g, '').length < 4) continue;
    if (usable[i + 1].replace(/[^A-Za-z]/g, '').length < 3) continue;
    push(pair);
  }

  return out;
}

/**
 * 收集「当前方向」的全部硬关键词。
 *
 * ⚠️ 来源（按可靠性排序）：
 *   ① `research_brief.subject`（作品名，最可靠）
 *   ② `intent_pack.confirmed_title` / `confirmed_angle`
 *   ③ `research_brief.task_goal`
 *   ④ `user_goal_raw`
 *   ⑤ **本轮采集实际用过的关键词**（`crawlKeywords`）
 *
 * ⚠️ **为什么加 ⑤**：
 *    方向文本通常**只有中文**（如「《小小梦魇2》」），
 *    而材料标题可能是**英文**（"Little nightmares 2"）
 *    ⇒ 只用 ①~④ 会把英文标题误判成「泛池」。
 *    ⚠️ 采集关键词天然含**中英文别名**
 *    （如「Little Nightmares 2 暗黑童话」）⇒ 补上这一路就对齐了。
 *
 * @param {object} session
 * @param {string[]} [crawlKeywords] 本轮采集实际用过的关键词
 * @returns {string[]}
 */
export function collectDirectionKeys(session, crawlKeywords) {
  if (!session) return [];
  const out = [];
  const push = (s) => {
    const v = String(s || '').trim();
    if (!v || out.indexOf(v) !== -1) return;
    out.push(v);
  };
  const brief = session.research_brief || {};
  const pack = session.intent_pack || {};
  [
    brief.subject,
    pack.confirmed_title,
    pack.confirmed_angle,
    brief.task_goal,
    session.user_goal_raw,
  ].forEach((t) => {
    extractWorkKeys(t).forEach(push);
  });
  // ⑤ 采集关键词 ⇒ **只取其中提取出的作品名**（中英文别名）
  //
  // ⚠️ **绝不把采集关键词整句当关键词** —— 采集关键词是**宽口径**
  //    （如「Steam 冷门神作」「Steam 被低估的游戏」），
  //    整句入表 ⇒ "Steam" 命中所有 Steam 笔记 ⇒ 泛池全被误判成「相关」。
  //    ⚠️ 只取 `extractWorkKeys` 的产物 ⇒「小小梦魇2」「Little Nightmares」。
  (Array.isArray(crawlKeywords) ? crawlKeywords : []).forEach((k) => {
    extractWorkKeys(k).forEach(push);
  });
  return out;
}

/**
 * 单篇材料是否与当前方向相关。
 *
 * ⚠️ **命中口径**：标题或正文里出现任一硬关键词（不区分大小写）。
 * ⚠️ **正文缺失时只看标题**（材料索引只含元信息，属正常降级）。
 *
 * @param {object} item 材料（需有 title / content）
 * @param {string[]} keys 硬关键词
 * @returns {boolean}
 */
export function isMaterialOnTopic(item, keys) {
  if (!Array.isArray(keys) || !keys.length) return true; // ⚠️ 无关键词 ⇒ 不分组
  const it = item || {};
  const blob = (String(it.title || '') + ' ' + String(it.content || '')).toLowerCase();
  if (!blob.trim()) return true; // ⚠️ 无标题无正文 ⇒ 不判定
  for (let i = 0; i < keys.length; i++) {
    const k = String(keys[i] || '').toLowerCase();
    if (!k) continue;
    if (blob.indexOf(k) !== -1) return true;
  }
  return false;
}

/**
 * 把材料分成「相关」与「探索期泛池」两组。
 *
 * ⚠️ **不下结论说哪些材料"没用"** —— 只按硬关键词分组，
 *    泛池材料**仍然保留、仍可点开、仍可勾选**（不改变任何写入行为）。
 *
 * @param {Array} materials
 * @param {object} session
 * @param {string[]} [crawlKeywords] 本轮采集实际用过的关键词（覆盖中英文别名）
 * @returns {{onTopic: Array, offTopic: Array, keys: string[]}}
 */
export function groupMaterialsByTopic(materials, session, crawlKeywords) {
  const list = Array.isArray(materials) ? materials : [];
  const keys = collectDirectionKeys(session, crawlKeywords);
  if (!keys.length) return { onTopic: list, offTopic: [], keys: [] };
  const onTopic = [];
  const offTopic = [];
  list.forEach((it) => {
    if (isMaterialOnTopic(it, keys)) onTopic.push(it);
    else offTopic.push(it);
  });
  return { onTopic, offTopic, keys };
}

export function softKeywords(list, maxN) {
  const arr = (list || []).map((x) => String(x || '').trim()).filter(Boolean);
  const max = maxN || 5;
  if (arr.length <= max) return arr.join('、') || '—';
  return arr.slice(0, max).join('、') + ' 等';
}

export function humanIntentReply(briefOrDetail, fallback) {
  const b = briefOrDetail || {};
  const reply = String(b.assistant_reply || '').trim();
  if (reply) return reply;
  const q = String(b.clarifying_question || '').trim();
  if (q) return q;
  return fallback || '';
}

const CONTEXT_CHAR_LIMIT = 5000;
const RECENT_FULL_ASSISTANTS = 3;
const ASSISTANT_HEAD = 250;
const ASSISTANT_TAIL = 100;
const SKIP_CONTEXT_ACTIONS = {
  select_opportunity: true,
  start_run: true,
  targeted_preview: true,
  run_done: true,
  run_done_targeted: true,
  reanalyze: true,
};
const CRAWL_CONTEXT_ACTIONS = {
  start_run: true,
  targeted_preview: true,
  run_done: true,
  run_done_targeted: true,
};

function clipAssistantForContext(text) {
  const s = String(text || '');
  if (s.length <= ASSISTANT_HEAD + ASSISTANT_TAIL + 1) return s;
  return s.slice(0, ASSISTANT_HEAD) + '…' + s.slice(-ASSISTANT_TAIL);
}

function visibleDialogueMessages(session, excludeLastUserText) {
  const msgs = (session && session.messages) || [];
  const skip = (excludeLastUserText || '').trim();
  const out = [];
  let sawCrawl = false;
  for (let i = 0; i < msgs.length; i++) {
    const m = msgs[i] || {};
    const action = m.action || '';
    if (CRAWL_CONTEXT_ACTIONS[action]) sawCrawl = true;
    if (SKIP_CONTEXT_ACTIONS[action]) continue;
    if ((m.kind || '') === 'status' && action) continue;
    const role = m.role === 'user' ? '用户' : (m.role === 'assistant' ? '助手' : '');
    if (!role) continue;
    const content = String(m.content || '').trim();
    if (!content) continue;
    if (skip && role === '用户' && content === skip) continue;
    out.push({ role: role, content: content });
  }
  return { dialogue: out, sawCrawl: sawCrawl };
}

export function buildConversationContext(session, excludeLastUserText) {
  const pack = (session && session.intent_pack) || {};
  const sel = (session && session.selected_opportunity) || {};
  const title = String(pack.confirmed_title || sel.title || '').trim();
  const angle = String(pack.confirmed_angle || '').trim();
  const kws = (pack.targeted_keywords || []).map((x) => String(x || '').trim()).filter(Boolean);
  const tagLines = ['【当前已敲定方向/标签】'];
  if (title || angle) {
    if (title) tagLines.push('题材：' + title);
    if (angle) tagLines.push('角度：' + angle);
    if (kws.length) tagLines.push('关键词：' + kws.slice(0, 4).join('、'));
  } else {
    tagLines.push('尚未敲定具体题材。');
  }
  tagLines.push('若用户原话前后矛盾，以时间更晚的用户原话为准；本轮点名的题材应覆盖标签。');
  const tag = tagLines.join('\n');

  const vis = visibleDialogueMessages(session, excludeLastUserText);
  const dialogue = vis.dialogue;
  const userLines = ['【用户历次原话全集（防遗忘）】'];
  let n = 0;
  for (let i = 0; i < dialogue.length; i++) {
    if (dialogue[i].role !== '用户') continue;
    n += 1;
    userLines.push(n + '. ' + dialogue[i].content);
  }
  if (!n) userLines.push('（尚无已落盘的用户原话）');
  const users = userLines.join('\n');

  const asstIdx = [];
  for (let i = 0; i < dialogue.length; i++) {
    if (dialogue[i].role === '助手') asstIdx.push(i);
  }
  const fullFrom = Math.max(0, asstIdx.length - RECENT_FULL_ASSISTANTS);
  const asstMode = {};
  for (let k = 0; k < asstIdx.length; k++) {
    asstMode[asstIdx[k]] = k >= fullFrom ? 'full' : 'clip';
  }

  function renderDialogue() {
    const lines = ['【近期聊天框可见问答流】'];
    if (!dialogue.length) {
      lines.push('（无）');
    } else {
      for (let i = 0; i < dialogue.length; i++) {
        let text = dialogue[i].content;
        if (dialogue[i].role === '助手') {
          const mode = asstMode[i] || 'clip';
          if (mode === 'drop') continue;
          if (mode === 'clip') text = clipAssistantForContext(text);
        }
        lines.push(dialogue[i].role + '：' + text);
      }
    }
    if (vis.sawCrawl) lines.push('[已采集参考笔记]');
    return lines.join('\n');
  }

  function total() {
    return tag + '\n\n' + users + '\n\n' + renderDialogue();
  }

  function over() {
    return total().length > CONTEXT_CHAR_LIMIT;
  }

  if (over()) {
    for (let k = 0; k < asstIdx.length; k++) {
      const i = asstIdx[k];
      if (asstMode[i] !== 'clip') continue;
      asstMode[i] = 'drop';
      if (!over()) break;
    }
  }
  if (over()) {
    for (let k = 0; k < asstIdx.length; k++) {
      const i = asstIdx[k];
      if (asstMode[i] !== 'full') continue;
      asstMode[i] = 'clip';
      if (!over()) break;
    }
  }
  if (over()) {
    for (let k = 0; k < asstIdx.length; k++) {
      const i = asstIdx[k];
      if (asstMode[i] === 'drop') continue;
      asstMode[i] = 'drop';
      if (!over()) break;
    }
  }
  return total();
}

export function scopeBodyFromLatest(latestText, session, targetCount) {
  const q = (latestText || '').trim();
  const ctx = buildConversationContext(session, q);
  const count = targetCount != null ? targetCount : DEFAULT_RESEARCH_COUNT;
  const body = {
    user_query: q,
    clarification: null,
    conversation_context: ctx || null,
    topic_words: [],
    min_comments: 0,
    min_likes: 0,
    min_favorites: 0,
    target_count: count,
    account_id: (session && session.account_id) || null,
  };
  let ref = null;
  try {
    ref = JSON.parse(localStorage.getItem('xhs_creator_reference') || 'null');
  } catch (e) {
    ref = null;
  }
  if (ref && (ref.profile_id || '').trim()) {
    body.creator_reference_profile_id = String(ref.profile_id).trim();
    if (ref.version != null && ref.version !== '') {
      const ver = parseInt(ref.version, 10);
      if (!isNaN(ver)) body.creator_reference_version = ver;
    }
  }
  // CreatorMemory（Stage 4）：用户主动开启才引用账号既往经验。
  // 开关状态存在 localStorage；默认关闭 → 不读取、不注入。
  // 页面上的勾选框优先（用户本次的明确选择）。
  const cm = readCreatorMemoryPrefs();
  const cmCheckbox = document.getElementById('useCreatorMemory');
  const cmEnabled = cmCheckbox ? !!cmCheckbox.checked : !!cm.enabled;
  if (cmEnabled) {
    body.use_creator_memory = true;
    if (Array.isArray(cm.selectedIds) && cm.selectedIds.length) {
      body.selected_memory_ids = cm.selectedIds.slice();
    }
    if (Array.isArray(cm.directionIds) && cm.directionIds.length) {
      body.current_direction_ids = cm.directionIds.slice();
    }
  }
  return body;
}

/** 读取 CreatorMemory 使用偏好（默认关闭）。 */
export function readCreatorMemoryPrefs() {
  try {
    const raw = localStorage.getItem('xhs_creator_memory_prefs');
    if (!raw) return {enabled: false, selectedIds: [], directionIds: []};
    const obj = JSON.parse(raw);
    return {
      enabled: !!obj.enabled,
      selectedIds: Array.isArray(obj.selectedIds) ? obj.selectedIds : [],
      directionIds: Array.isArray(obj.directionIds) ? obj.directionIds : [],
    };
  } catch (e) {
    return {enabled: false, selectedIds: [], directionIds: []};
  }
}

/** 保存 CreatorMemory 使用偏好。 */
export function saveCreatorMemoryPrefs(prefs) {
  const payload = {
    enabled: !!(prefs && prefs.enabled),
    selectedIds: (prefs && Array.isArray(prefs.selectedIds)) ? prefs.selectedIds : [],
    directionIds: (prefs && Array.isArray(prefs.directionIds)) ? prefs.directionIds : [],
  };
  try {
    localStorage.setItem('xhs_creator_memory_prefs', JSON.stringify(payload));
  } catch (e) {
    /* ignore */
  }
  return payload;
}

export function buildOpportunitySnapshot(op, idx) {
  if (!op || !(op.title || '').trim()) return null;
  return {
    index: (op.index != null ? op.index : idx),
    title: op.title || '',
    audience_need: op.audience_need || '',
    novelty: op.novelty || '',
    limitations: op.limitations || '',
    claim_type: op.claim_type || 'interpretation',
    evidence_strength: op.evidence_strength || 'medium',
    evidence: Array.isArray(op.evidence) ? op.evidence : [],
  };
}

export function humanCollectProgress(st) {
  const recalled = (st.progress && st.progress.recalled) || 0;
  const stage = (st.stage || '').toLowerCase();
  if (st.status === 'queued') return '排队准备找笔记…';
  if (stage.indexOf('recall') >= 0 || recalled > 0) {
    return '正在浏览相关笔记…已扫到约 ' + recalled + ' 条，继续筛选代表性样本';
  }
  if (stage.indexOf('rank') >= 0 || stage.indexOf('deep') >= 0) {
    return '正在筛选更贴题的几条参考…（已扫约 ' + recalled + ' 条）';
  }
  return '正在找参考笔记…' + (recalled ? ('已扫约 ' + recalled + ' 条') : '请稍候');
}

export async function api(path, opts) {
  const resp = await fetch(path, Object.assign({
    headers: { 'Content-Type': 'application/json' },
  }, opts || {}));
  const text = await resp.text();
  let body = null;
  try { body = text ? JSON.parse(text) : null; } catch (_) { body = { raw: text }; }
  if (!resp.ok) {
    const detail = body && body.detail !== undefined ? body.detail : body;
    const err = new Error(
      typeof detail === 'string' ? detail :
      (detail && detail.message) || resp.statusText || ('HTTP ' + resp.status)
    );
    err.status = resp.status;
    err.detail = detail;
    throw err;
  }
  return body;
}

/** 选题对齐相关 REST 封装 */
export const topicApi = {
  listSessions(limit) {
    const q = (limit != null ? ('?limit=' + encodeURIComponent(limit)) : '');
    return api('/research-sessions' + q);
  },
  createSession(body) {
    return api('/research-sessions', { method: 'POST', body: JSON.stringify(body || {}) });
  },
  getSession(sessionId) {
    return api('/research-sessions/' + encodeURIComponent(sessionId));
  },
  deleteSession(sessionId) {
    return api('/research-sessions/' + encodeURIComponent(sessionId), {
      method: 'DELETE',
    });
  },
  patchSession(sessionId, body) {
    return api('/research-sessions/' + encodeURIComponent(sessionId), {
      method: 'PATCH',
      body: JSON.stringify(body || {}),
    });
  },
  appendMessage(sessionId, msg) {
    return api('/research-sessions/' + encodeURIComponent(sessionId) + '/messages', {
      method: 'POST',
      body: JSON.stringify(msg || {}),
    });
  },
  materialChat(sessionId, body) {
    return api('/research-sessions/' + encodeURIComponent(sessionId) + '/material-chat', {
      method: 'POST',
      body: JSON.stringify(body || {}),
    });
  },
  syncRunMaterials(sessionId, body) {
    return api('/research-sessions/' + encodeURIComponent(sessionId) + '/sync-run-materials', {
      method: 'POST',
      body: JSON.stringify(body || {}),
    });
  },
  getReadingCards(sessionId, runId) {
    let path = '/research-sessions/' + encodeURIComponent(sessionId) + '/reading-cards';
    if (runId) path += '?run_id=' + encodeURIComponent(runId);
    return api(path);
  },
  // ── S6：研究发现 / 证据浮层 / 材料全文 ──────────────────────────
  /** 触发研究（S4）。 */
  runResearchTopics(sessionId, body) {
    return api('/research-sessions/' + encodeURIComponent(sessionId) + '/research-topics', {
      method: 'POST',
      body: JSON.stringify(body || {}),
    });
  },
  /**
   * 授予研究授权（S8 批次 2）。
   *
   * ⚠️ 授权**只能**由用户真实动作产生 —— `research_brief.status === 'ready'`
   * **不是**授权（它产生于 preview 请求，严格早于用户动作）。
   * ⚠️ 本端点**不判定** material_mode（后端是唯一判定者），**不启动采集**。
   */
  grantResearchAuthorization(sessionId, body) {
    return api('/research-sessions/' + encodeURIComponent(sessionId) + '/research-authorization', {
      method: 'POST',
      body: JSON.stringify(body || {}),
    });
  },
  /** 读取研究结果（含 freshness / result_version）。 */
  getResearchTopics(sessionId) {
    return api('/research-sessions/' + encodeURIComponent(sessionId) + '/research-topics');
  },
  /** 读取研究状态。 */
  getResearchStatus(sessionId) {
    return api('/research-sessions/' + encodeURIComponent(sessionId) + '/research-status');
  },
  /** 证据下钻（回到原文）。 */
  getEvidence(sessionId, findingId, locator) {
    return api(
      '/research-sessions/' + encodeURIComponent(sessionId) +
      '/evidence/' + encodeURIComponent(findingId) + '/' + encodeURIComponent(locator)
    );
  },
  /** 材料全文（完整正文 + 本次采集到的评论）。 */
  getNoteDetail(sessionId, noteId) {
    return api(
      '/research-sessions/' + encodeURIComponent(sessionId) +
      '/notes/' + encodeURIComponent(noteId)
    );
  },
  /** 材料索引（元信息列表，不含正文）。 */
  getNoteIndex(sessionId) {
    return api('/research-sessions/' + encodeURIComponent(sessionId) + '/notes');
  },
  /**
   * A+B：设置写稿选材集合（只改 selected_for_writing，不动研究材料集合）。
   *
   * ⚠️ **不要**用 `patchSession({material_refs})` 做这件事 ——
   * `patch_session` 对 `material_refs` 是整体替换，前端漏字段会清空研究材料集合。
   */
  updateMaterialSelection(sessionId, selectedNoteIds) {
    return api(
      '/research-sessions/' + encodeURIComponent(sessionId) + '/material-selection',
      {
        method: 'PATCH',
        body: JSON.stringify({
          selected_note_ids: Array.isArray(selectedNoteIds) ? selectedNoteIds : [],
        }),
      }
    );
  },
  discoveryBrief(sessionId, body) {
    return api('/research-sessions/' + encodeURIComponent(sessionId) + '/discovery-brief', {
      method: 'POST',
      body: JSON.stringify(body || {}),
    });
  },
  // ── S8 批次 4.5 · M2-e：点选方向卡 ⇒ 方向承诺生效 ──────────────────
  // ⚠️ 后端会校验标题必须命中**已落盘**的候选（客户端不得写任意方向）。
  selectDirection(sessionId, body) {
    return api('/research-sessions/' + encodeURIComponent(sessionId) + '/select-direction', {
      method: 'POST',
      body: JSON.stringify(body || {}),
    });
  },
  assessAndRunExternalResearch(sessionId, body) {
    return api(
      '/research-sessions/' + encodeURIComponent(sessionId) + '/external-research/assess-and-run',
      {
        method: 'POST',
        body: JSON.stringify(body || {}),
      }
    );
  },
  createHandoff(sessionId, body) {
    return api('/research-sessions/' + encodeURIComponent(sessionId) + '/handoff', {
      method: 'POST',
      body: JSON.stringify(body || {}),
    });
  },
  getHandoff(handoffId) {
    return api('/creation-handoffs/' + encodeURIComponent(handoffId));
  },
  createPreview(body) {
    return api('/local-crawl/previews', { method: 'POST', body: JSON.stringify(body || {}) });
  },
  createRun(body) {
    return api('/local-crawl/runs', { method: 'POST', body: JSON.stringify(body || {}) });
  },
  getRun(runId) {
    return api('/local-crawl/runs/' + encodeURIComponent(runId));
  },
  getRunResult(runId) {
    return api('/local-crawl/runs/' + encodeURIComponent(runId) + '/result');
  },
};

// ══════════════════════════════════════════════════════════════════
// S6：研究发现 / 证据浮层 / 材料全文 —— 纯逻辑（无 DOM，可单测）
// ══════════════════════════════════════════════════════════════════

/** 研究状态 → 用户可读文案（不暴露内部 token） */
export function researchStatusText(status, st) {
  const s = String(status || '').toLowerCase();
  const info = st || {};
  if (s === 'running') {
    return '正在研究…稍等一会儿就好。';
  }
  if (s === 'done') {
    const degraded = (info.degraded || []).length;
    return degraded
      ? '研究完成了，但有部分内容没能覆盖，下面如实标出。'
      : '研究完成了。';
  }
  if (s === 'synthesis_failed') {
    return '研究发现没能生成成功（综合阶段出错），可以点「重试综合」再试一次。';
  }
  if (s === 'degraded') {
    return '研究完成，但结果不完整，请留意下面标注的局限。';
  }
  if (s === 'failed') {
    return '这次研究没能完成，可以换个说法再试一次。';
  }
  if (s === 'empty') {
    return '这次没有可用的材料，没能给出研究结果。';
  }
  if (s === 'needs_clarification') {
    return '需要先确认一下方向。';
  }
  return '暂时无法判断研究状态。';
}

/**
 * 研究发现 → 渲染模型（支持依据 / 不同观点分开）
 * ⚠️ **绝不**输出内部字段（evidence_strength / claims_coverage / note_ids /
 *    fingerprint / trace / result_version）。
 */
export function buildFindingsModel(topics) {
  const t = topics || {};
  const findings = [];
  const raw = Array.isArray(t.findings) ? t.findings : [];
  // S6：用户已做的选择（accepted / excluded）—— 必须带进模型，
  //    否则重新渲染后卡片不知道「这条已经确认过了」，
  //    用户点了按钮却看不到任何变化（反馈缺失）。
  const selMap = buildSelectionMap(t.selection);
  for (let i = 0; i < raw.length; i++) {
    const f = raw[i] || {};
    const supporting = buildEvidenceModel(f.supporting);
    const counter = buildEvidenceModel(f.counter);
    // ⚠️ **S8 批次 4**：独立成果视图要**明写**追溯信息
    //    （证据强度 / 涉及材料篇数 / 支持条数 / 反例条数）。
    //    ⇒ 这里把后端已给的 `evidence_label` / `type_label` 带出来，
    //    并从证据里**去重**统计本条发现实际引用了哪些材料。
    const noteIds = [];
    for (const e of supporting.concat(counter)) {
      if (e.noteId && noteIds.indexOf(e.noteId) < 0) noteIds.push(e.noteId);
    }
    findings.push({
      findingId: String(f.finding_id || ''),
      title: String(f.title || ''),
      finding: String(f.finding || ''),
      why: String(f.why || ''),
      limits: String(f.limits || ''),
      confidenceText: String(f.confidence_text || ''),
      // ⚠️ 后端已把内部枚举翻成**用户可读**文案（不暴露 strong/medium/weak）。
      evidenceLabel: String(f.evidence_label || ''),
      typeLabel: String(f.type_label || ''),
      supporting: supporting,
      counter: counter,
      supportingCount: supporting.length,
      counterCount: counter.length,
      noteCount: noteIds.length,
      selectedStatus: selMap[String(f.finding_id || '')] || 'undecided',
    });
  }
  return {
    summary: String(t.summary || ''),
    findings: findings,
    scope: t.scope || {},
    limits: Array.isArray(t.limits) ? t.limits.map(String) : [],
    degraded: Array.isArray(t.degraded) ? t.degraded.map(String) : [],
    freshness: String(t.freshness || 'unknown'),
    resultVersion: String(t.result_version || ''),
    hasResult: !!t.has_result,
    // ⚠️ **只**带出「哪条被选成什么」的映射 ——
    //    不能把 selection 整个对象塞进来（它带 input_fingerprint 等内部字段）。
    selectedMap: selMap,
  };
}

/**
 * 用户选择 → `{ finding_id: status }` 映射。
 *
 * ⚠️ 只认 `accepted` / `excluded`；其它状态（如 `undecided`）视为未选择。
 */
export function buildSelectionMap(selection) {
  const out = {};
  const sel = selection || {};
  const list = Array.isArray(sel.selections) ? sel.selections : [];
  for (let i = 0; i < list.length; i++) {
    const s = list[i] || {};
    const fid = String(s.finding_id || '').trim();
    if (!fid) continue;
    const st = String(s.status || '').trim();
    if (st === 'accepted' || st === 'excluded') out[fid] = st;
  }
  return out;
}

/** 单侧证据 → 渲染模型（含下钻可用性） */
export function buildEvidenceModel(list) {
  const out = [];
  const arr = Array.isArray(list) ? list : [];
  for (let i = 0; i < arr.length; i++) {
    const e = arr[i] || {};
    const available = e.drilldown_available !== false;
    out.push({
      locator: String(e.locator || ''),
      kind: String(e.kind || 'comment'),
      excerpt: String(e.excerpt || ''),
      noteId: String(e.note_id || ''),
      noteTitle: String(e.note_title || ''),
      noteAuthor: String(e.note_author || ''),
      drilldownAvailable: available,
      drilldownNote: available ? '' : String(e.drilldown_note || '该材料已不在当前研究范围'),
    });
  }
  return out;
}

/**
 * 提交选择 → 请求体
 * ⚠️ `result_version` 只**回传**，前端不展示、不解释。
 */
export function buildSelectionPayload(selections, resultVersion) {
  const list = [];
  const arr = Array.isArray(selections) ? selections : [];
  for (let i = 0; i < arr.length; i++) {
    const s = arr[i] || {};
    const fid = String(s.finding_id || s.findingId || '').trim();
    if (!fid) continue;
    list.push({
      finding_id: fid,
      status: String(s.status || 'undecided'),
      note: String(s.note || ''),
    });
  }
  return {
    result_version: String(resultVersion || ''),
    selections: list,
  };
}

/**
 * A′：**合并**当前操作与已有选择 → 完整选择集合。
 *
 * ## 为什么需要这个函数
 *
 * 后端 `research_read_service.save_selection()` 的语义是**整单替换**：
 * 提交的 `selections` **整体覆盖**已存的选择。
 *
 * ⚠️ 而前端原本只提交**当前点击的那一条** ⇒ 用户确认第 2 条时，
 * 第 1 条的选择被**静默抹掉**（用户数据丢失）。
 *
 * | 用户操作 | 原实现提交 | 后端保存结果 |
 * |---|---|---|
 * | 确认 `rf_01` | `[rf_01]` | `[rf_01]` |
 * | 再确认 `rf_02` | `[rf_02]` | **`[rf_02]`** ← `rf_01` 丢失 |
 *
 * 页面文案明确承诺「**可以多选**」⇒ 必须兑现。
 *
 * ## 规则
 *
 * 1. 以 `existing`（已读到的选择集合）为基础
 * 2. **只替换** `findingId` 这一条
 * 3. 其余条目**原样保留**（含 `note` 备注）
 * 4. 输出顺序稳定（先按 existing 顺序，新增的追加在末尾）⇒ 便于测试断言
 *
 * ⚠️ **不改动后端写入语义** —— 仍是「整单替换 + 原子写 + 五项校验」，
 *    只是前端提交的**内容**变完整了。
 *
 * @param {Object} existing 已有的选择集合。
 *   支持**两种**形态（都接受）：
 *   · 嵌套：`{ rf_01: { status: 'accepted', note: '' } }`（保留 note）
 *   · 扁平：`{ rf_01: 'accepted' }`（`buildSelectionMap()` 的输出形态）
 * @param {String} findingId 当前操作的那一条
 * @param {String} status 当前操作的新状态（`accepted` / `excluded` / `undecided`）
 * @param {String} note 当前操作的新备注（可选）
 * @returns {Array} 合并后的完整选择数组（可直接喂给 `buildSelectionPayload`）
 */
export function mergeSelection(existing, findingId, status, note) {
  const fid = String(findingId || '').trim();
  const out = [];
  const seen = Object.create(null);

  const src = existing && typeof existing === 'object' ? existing : {};
  for (const key of Object.keys(src)) {
    const id = String(key || '').trim();
    if (!id) continue;
    const raw = src[key];
    // ⚠️ 兼容两种形态：`{status, note}` 或裸字符串状态
    const item = raw && typeof raw === 'object' ? raw : { status: raw };
    const st = String(item.status || 'undecided');
    const nt = String(item.note || '');
    out.push({ finding_id: id, status: st, note: nt });
    seen[id] = true;
  }

  if (fid) {
    const st = String(status || 'undecided');
    const nt = String(note || '');
    if (seen[fid]) {
      // ⚠️ 只替换当前这一条 —— 其余原样保留
      for (const item of out) {
        if (item.finding_id === fid) {
          item.status = st;
          item.note = nt;
          break;
        }
      }
    } else {
      out.push({ finding_id: fid, status: st, note: nt });
    }
  }

  return out;
}

/** 409 / 422 冲突 → 用户可读提示 */
export function conflictMessage(err) {
  const detail = err && err.detail !== undefined ? err.detail : '';
  const code = String(detail || '');
  if (code === 'unknown_finding_id') {
    return '这份结果已经更新过了，请刷新后重新选择。';
  }
  return '这份结果已经过期或材料有变动，请重新研究后再确认。';
}
