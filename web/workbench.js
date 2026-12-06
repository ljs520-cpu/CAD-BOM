/* ==========================================================================
   BOM 工作台（真实接口版）
   - 所有请求集中在本文件的 request() / API 对象里，页面代码不再直接 fetch。
   - 页面只渲染后端返回的 counts / summary / gap_flags / mat_detail / subtotal。
   - 能合并的动作合并：上传=体检+解析；校验=一次保存；写入=一次体检+一次确认三类。
   ========================================================================== */
'use strict';

const $ = (sel, root) => (root || document).querySelector(sel);
const $$ = (sel, root) => Array.from((root || document).querySelectorAll(sel));
const esc = (v) => String(v == null ? '' : v)
  .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
  .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
const fmt = (v) => (v == null || v === '' ? '—' : Number(v).toFixed(2));
const fmtInt = (v) => (v == null || v === '' ? '—' : String(v));
const nowText = () => new Date().toLocaleString('zh-CN', { hour12: false });

const LS_OPERATOR = 'bom_workbench_operator';
// ★ 2026-12-03：上次打开的图纸。刷新/重进工作台要回到这张图 + 它自己的 cur_step，
//   不能因为历史第一条变了就把人推走（用户口径「下次加载还是到具体步骤」）。
const LS_LAST_KEY = 'bom_workbench_last_key';
const LS_WRITES = 'bom_workbench_writes:';
// 处理全部缺口会调用 ERP；接口错误只靠 toast 3.6s 就消失，按图纸留一份日志。
const LS_GAP_ERP_LOG = 'bom_workbench_gap_erp_log:';
const MAX_UPLOAD = 50 * 1024 * 1024;

const IMAGE_EXT = ['.png', '.jpg', '.jpeg', '.webp', '.bmp'];

/* --------------------------------------------------------------------------
   统一请求封装：页面里只允许通过这里发请求
   -------------------------------------------------------------------------- */
async function request(path, opt) {
  opt = opt || {};
  const init = { method: opt.method || 'GET', headers: Object.assign({}, opt.headers || {}) };
  if (opt.cache) init.cache = opt.cache;
  let body = opt.body;
  if (opt.form) {
    init.body = opt.form;
  } else if (body !== undefined && body !== null) {
    if (typeof body === 'string') init.body = body;
    else {
      init.headers['Content-Type'] = 'application/json';
      init.body = JSON.stringify(body);
    }
  }
  const controller = new AbortController();
  init.signal = controller.signal;
  const timer = setTimeout(() => controller.abort(), opt.timeout || 120000);
  let res;
  try {
    res = await fetch(path, init);
  } catch (e) {
    clearTimeout(timer);
    if (e && e.name === 'AbortError') throw new Error('请求超时：' + path);
    throw new Error('网络请求失败：' + (e && e.message ? e.message : path));
  }
  clearTimeout(timer);
  let data = null;
  const text = await res.text();
  if (text) {
    try { data = JSON.parse(text); } catch (e) { data = text; }
  }
  if (!res.ok) {
    const detail = (data && (data.detail || data.msg || data.error)) || (typeof data === 'string' ? data : '');
    throw new Error(detail || ('HTTP ' + res.status + ' ' + path));
  }
  return data;
}

const API = {
  userCurrent: () => request('/api/user/current'),
  userList: (q) => request('/api/user/list?limit=2000' + (q ? '&q=' + encodeURIComponent(q) : ''), { timeout: 60000 }),
  userLogin: (code) => request('/api/user/login', { method: 'POST', body: { user_code: code }, timeout: 60000 }),
  userSave: (u) => request('/api/user/current', { method: 'POST', body: { user: u || null }, timeout: 30000 }),
  userSync: (force) => request('/api/user/sync', { method: 'POST', body: { force: !!force }, timeout: 180000 }),
  // 以图搜同款（设置 → 舆情管理）：上传只拿 token，搜索只认 token
  sourcingPlatforms: () => request('/api/sourcing/platforms', { timeout: 30000 }),
  sourcingUpload: (file) => {
    const fd = new FormData();
    fd.append('file', file);
    return request('/api/sourcing/upload', { method: 'POST', form: fd, timeout: 60000 });
  },
  sourcingLogin: (platform) => request('/api/sourcing/login', { method: 'POST', body: { platform }, timeout: 30000 }),
  // 用该平台已登录的持久化 profile 打开结果页/商品页：不再让浏览器裸跳外链（会要求重新登录）
  sourcingOpen: (payload) => request('/api/sourcing/open', { method: 'POST', body: payload, timeout: 30000 }),
  sourcingStart: (payload) => request('/api/sourcing/search', { method: 'POST', body: payload, timeout: 30000 }),
  sourcingJob: (jobId) => request('/api/sourcing/job?job_id=' + encodeURIComponent(jobId), { timeout: 30000 }),
  // 基础数据：表结构由后端 meta 给（列头 / 主键 / 隐藏列都在后端）
  tableMeta: () => request('/api/table/meta', { timeout: 60000 }),
  tableRead: (table, params) => {
    const p = params || {};
    const qs = '?page=' + (p.page || 1) + '&limit=' + (p.limit || 50)
      + (p.q ? '&q=' + encodeURIComponent(p.q) : '')
      + (p.file ? '&file=' + encodeURIComponent(p.file) : '')
      + (p.filters ? '&filters=' + encodeURIComponent(p.filters) : '');
    return request('/api/table/' + encodeURIComponent(table) + qs, { timeout: 120000 });
  },
  // 选择器：加载整表首屏 / 关键词搜索分开走；列表请求不带 q，搜索请求必带 q。
  tableList: (table, params) => API.tableRead(table, Object.assign({}, params || {}, { q: '' })),
  tableSearch: (table, params) => API.tableRead(table, Object.assign({}, params || {}, {
    q: (params && params.q) || ''
  })),
  tableUpsert: (table, row) => request('/api/table/' + encodeURIComponent(table), {
    method: 'POST', body: row, timeout: 60000
  }),
  tableDelete: (table, key) => request('/api/table/' + encodeURIComponent(table), {
    method: 'DELETE', body: key, timeout: 60000
  }),
  // 基础数据 › 物料库行内「推 ERP」（单条 RmData_Inter；判定 can_push 由后端下发）
  erpPushMaterial: (body) => request('/api/erp/push_material', {
    method: 'POST', body: body || {}, timeout: 150000
  }),
  // ★ 2026-11-27（用户口径「缺口一次性保存得支持补材料的新增接口」）：
  //   物料库没有的物料，缺口面板里直接新增到本地物料主档，回填当前行后再统一保存。
  materialCreate: (key, body) => request('/api/bom/' + encodeURIComponent(key) + '/material-create', {
    method: 'POST', body: body || {}, timeout: 60000
  }),
  // 单位字典别名表（后端唯一真源）：code→name；树接口已随 BOM 下发，这里供单独刷新/兜底
  unitAliasMap: () => request('/api/unit/alias_map', { timeout: 60000 }),
  // 基础数据 › 物料库颜色列：本地 ERP 颜色字典（全量；后端不再截 2000 条）
  dictColors: () => request('/api/dict/colors', { timeout: 60000 }),
  // 基础数据 › 新增货品资料弹窗：ERP 单位字典 / 产品类别 / 手工推送（FG/PtData_Inter）
  erpUnitDict: () => request('/api/erp/unit_dict', { timeout: 60000 }),
  goodsSortList: () => request('/api/goods-sort/list?limit=2000', { timeout: 60000 }),
  erpPushManual: (body) => request('/api/erp/push_manual', {
    method: 'POST', body: body, timeout: 150000
  }),
  history: () => request('/api/history'),
  recordTree: (key) => request('/api/cad_parse_parts/tree?pdf_name=' + encodeURIComponent(key), { timeout: 180000, cache: 'no-store' }),
  imageGeometry: (key) => request('/api/image/geometry?key=' + encodeURIComponent(key), { timeout: 60000, cache: 'no-store' }),
  parseLog: (key) => request('/api/parse-log?key=' + encodeURIComponent(key), { timeout: 30000 }),
  upload: (file) => {
    const fd = new FormData();
    fd.append('file', file);
    return request('/api/upload', { method: 'POST', form: fd, timeout: 180000 });
  },
  vlmModels: () => request('/api/vlm/models', { timeout: 30000 }),
  vlmModelSelect: (id) => request('/api/vlm/models/' + encodeURIComponent(id) + '/select', {
    method: 'POST', timeout: 30000
  }),
  skills: () => request('/api/skills', { timeout: 30000 }),
  skillDetail: (id) => request('/api/skills/' + encodeURIComponent(id), { timeout: 30000 }),
  // 专家匹配规则：后端按文件名 / 图纸类型 / 内容选默认专家，前端只渲染结果
  skillsMatch: (body) => request('/api/skills/match', { method: 'POST', body: body || {}, timeout: 30000 }),
  // 设置页：解析规则（列表型 / 参数型）与模型配置
  // 判定规则 = craft_rules，派生材料 = material_rules：两张表，各一条写通道
  rulesCat: (cat) => request('/api/rules/' + encodeURIComponent(cat), { timeout: 30000 }),
  typeMatchCategories: () => request('/api/type-match/categories', { timeout: 30000 }),
  bomTemplates: () => request('/api/bom-template/list?limit=10000', { timeout: 60000 }),
  // 统一规则弹窗的工序下拉数据源（后端合成工序库 + 工艺路线明细，前端只渲染）
  craftRuleOptions: () => request('/api/craft/rule_options', { timeout: 60000 }),
  rulesReset: () => request('/api/rules/reset', { method: 'POST', timeout: 30000 }),
  ruleUpdate: (cat, id, patch) => request('/api/rules/' + encodeURIComponent(cat) + '/'
    + encodeURIComponent(id), { method: 'PUT', body: Object.assign({ id: id }, patch || {}), timeout: 30000 }),
  ruleUpdateParam: (cat, key, value) => request('/api/rules/' + encodeURIComponent(cat) + '/'
    + encodeURIComponent(key), { method: 'PUT', body: { value: value }, timeout: 30000 }),
  ruleAdd: (cat, body) => request('/api/rules/' + encodeURIComponent(cat), {
    method: 'POST', body: body, timeout: 30000
  }),
  ruleDelete: (cat, id) => request('/api/rules/' + encodeURIComponent(cat) + '/'
    + encodeURIComponent(id), { method: 'DELETE', timeout: 30000 }),
  vlmModelSave: (body) => request('/api/vlm/models', { method: 'POST', body: body, timeout: 30000 }),
  vlmModelDelete: (id) => request('/api/vlm/models/' + encodeURIComponent(id), {
    method: 'DELETE', timeout: 30000
  }),
  vlmModelPing: (id) => request('/api/vlm/models/' + encodeURIComponent(id) + '/ping', {
    method: 'POST', timeout: 90000
  }),
  // 词典（解析期判定词表）与接口连接
  glossary: () => request('/api/glossary', { timeout: 60000 }),
  glossarySave: (body) => request('/api/glossary', { method: 'POST', body: body, timeout: 60000 }),
  erpConfig: () => request('/api/erp/config', { timeout: 60000, cache: 'no-store' }),
  erpConfigSave: (sections) => request('/api/erp/config', {
    method: 'POST', body: { sections: sections }, timeout: 60000
  }),
  erpConfigClear: (section, keys) => request('/api/erp/config/clear', {
    method: 'POST', body: { section: section, keys: keys || ['base_url', 'username', 'password'] }, timeout: 60000
  }),
  erpConfigEnabled: (section, enabled) => request('/api/erp/config/enabled', {
    method: 'POST', body: { section: section, enabled: !!enabled }, timeout: 30000
  }),
  // ★ 2026-11-26：账套（连接抽到共用集成后，单字段填值 + 顶栏显示）
  //   no-store：账套随时会被保存，GET 不能吃浏览器缓存（否则顶栏读到旧值）
  accountSets: () => request('/api/erp/account_sets', { timeout: 30000, cache: 'no-store' }),
  accountSetsSave: (names, current) => request('/api/erp/account_sets', {
    method: 'POST', body: { names: names, current: current }, timeout: 60000
  }),
  erpTest: () => request('/api/erp/test_conn?full=true', { timeout: 90000 }),
  appConfig: () => request('/api/app-config', { timeout: 30000, cache: 'no-store' }),
  appConfigSave: (patch) => request('/api/app-config', {
    method: 'POST', body: patch || {}, timeout: 60000
  }),
  logsSummary: () => request('/api/logs/summary', { timeout: 30000, cache: 'no-store' }),
  logsClear: () => request('/api/logs/clear', { method: 'POST', body: {}, timeout: 60000 }),
  preflight: (path, mode) => request('/api/preflight', {
    method: 'POST', body: { path: path, unit: 'auto', mode: mode }, timeout: 180000
  }),
  checkDrawing: (path, mode, key) => request('/api/drawing/check', {
    method: 'POST', body: { path: path || '', mode: mode || '', key: key || '' }, timeout: 600000
  }),
  drawingStructure: (key) => request('/api/drawing/structure?key=' + encodeURIComponent(key), {
    timeout: 10000, cache: 'no-store'
  }),
  structureToBom: (key, opt) => request('/api/drawing/structure-to-bom', {
    method: 'POST', body: Object.assign({ key: key }, opt || {}), timeout: 180000
  }),
  preflightKey: (key, mode) => request('/api/preflight', {
    method: 'POST', body: { key: key, unit: 'auto', mode: mode || 'cad' }, timeout: 180000
  }),
  parse: (payload) => request('/api/parse', { method: 'POST', body: payload, timeout: 60000 }),
  parseStatus: (taskId) => request('/api/parse/status?task_id=' + encodeURIComponent(taskId), { timeout: 30000 }),
  cancelParse: (taskId) => request('/api/parse/cancel?task_id=' + encodeURIComponent(taskId), { method: 'POST', timeout: 30000 }),
  saveRecord: (key, body) => request('/api/record/' + encodeURIComponent(key) + '/save', {
    method: 'POST', body: body, timeout: 180000
  }),
  deleteRecord: (key) => request('/api/record/' + encodeURIComponent(key) + '/delete', { method: 'POST', timeout: 60000 }),
  setOrderNo: (key, orderNo) => request('/api/record/' + encodeURIComponent(key) + '/order-no', {
    method: 'POST', body: { order_no: orderNo }, timeout: 30000
  }),
  bomVersions: (key) => request('/api/bom/versions/list?pdf_name=' + encodeURIComponent(key), { timeout: 30000 }),
  // BOM 页「导出 Excel」：后端生成分层BOM/部件汇总/工序汇总/缺口四张表
  bomExport: (key) => request('/api/bom/' + encodeURIComponent(key) + '/export', { timeout: 180000 }),
  assemblyHistory: (key) => request('/api/assembly/history?key=' + encodeURIComponent(key) + '&limit=40', { timeout: 60000, cache: 'no-store' }),
  assemblyBuild: (body) => request('/api/assembly/diagram', { method: 'POST', body: body, timeout: 60000 }),
  assemblyStatus: (taskId) => request('/api/assembly/status?task_id=' + encodeURIComponent(taskId), { timeout: 30000 }),
  bomVersionDiff: (key, a, b) => request('/api/bom/versions/diff?pdf_name=' + encodeURIComponent(key)
    + '&a=' + encodeURIComponent(a) + '&b=' + encodeURIComponent(b), { timeout: 30000 }),
  materialList: (page, limit) => request('/api/material/search?page='
    + encodeURIComponent(page || 1) + '&limit=' + encodeURIComponent(limit || 100),
    { timeout: 60000 }),
  materialSearch: (key, page, limit) => request('/api/material/search?page='
    + encodeURIComponent(page || 1) + '&limit=' + encodeURIComponent(limit || 100)
    + '&q=' + encodeURIComponent(key || ''), { timeout: 60000 }),
  // 规则弹窗：本地 ERP 主数据编号候选（产品/部件/材料），不调 ERP 接口
  erpCodeCandidates: (q, goodsType) => request('/api/erp/code_candidates?q='
    + encodeURIComponent(q || '') + '&goods_type=' + encodeURIComponent(goodsType || 0)
    + '&limit=100', { timeout: 60000 }),
  materialPriceLookup: (keys) => request('/api/material/price_lookup', {
    method: 'POST', body: { keys: keys || [] }, timeout: 30000
  }),
  materialUpdate: (row) => request('/api/table/material_master', {
    method: 'POST', body: row, timeout: 60000
  }),
  // ★ 2026-11-25：BOM 页「匹配规则」—— 按类型匹配规则把每行分类绑到 ERP **现有**类别
  //   （bind_only：不新建类别、不碰 SortData_Inter）；工序 / BOM模板由同一套规则在建树时回填。
  goodsSortAnalyze: (key) => request('/api/goods-sort/analyze', {
    method: 'POST', body: { key: key }, timeout: 180000
  }),
  goodsSortApply: (body) => request('/api/goods-sort/apply', {
    method: 'POST', body: body || {}, timeout: 600000
  }),
  gapFillLog: (key, body) => request('/api/record/' + encodeURIComponent(key) + '/gap-fill-log', {
    method: 'POST', body: body || {}, timeout: 30000
  }),
  // ★ 2026-11-25：缺口按类型分派的后端编排（订单号 / 单价回填物料库 / ERP 编号取号+建档）
  gapProcessAll: (key, body) => request('/api/gap/process_all/' + encodeURIComponent(key), {
    method: 'POST', body: body || {}, timeout: 600000
  }),
  gapFillLogs: (key) => request('/api/record/' + encodeURIComponent(key) + '/gap-fill-logs?limit=30', {
    timeout: 30000
  }),
  // ★ 2026-11-29 体检明细人工确认：轻量覆盖层（不碰 ERP / 不写物料库）
  manualConfirmGaps: (key, hint, path) => request('/api/manual-confirm/gaps?key='
    + encodeURIComponent(key || '')
    + '&name=' + encodeURIComponent((hint && hint.name) || '')
    + '&code=' + encodeURIComponent((hint && hint.code) || '')
    + '&path=' + encodeURIComponent(path || ''), {
    timeout: 30000
  }),
  manualConfirmGet: (key) => request('/api/manual-confirm?key=' + encodeURIComponent(key || ''), {
    timeout: 30000
  }),
  manualConfirmSave: (body) => request('/api/manual-confirm', {
    method: 'POST', body: body || {}, timeout: 30000
  }),
  requote: (key) => request('/api/record/' + encodeURIComponent(key) + '/requote', {
    method: 'POST', body: { actor: state.operator }, timeout: 180000
  }),
  pushBom: (key, dryRun) => request('/api/erp/push_bom/' + encodeURIComponent(key), {
    method: 'POST', body: { dry_run: !!dryRun }, timeout: 300000
  }),
  pushBor: (key, dryRun) => request('/api/erp/push_bor/' + encodeURIComponent(key), {
    method: 'POST', body: { dry_run: !!dryRun }, timeout: 300000
  }),
  // ★ 2026-12-03（BOM结构确认 / BOR结构确认 分两个卡页）：BOR 读本地台账，
  //   首次打开后端自动按 BOM 父阶 × 工艺路线生成；这里只渲染与搬运编辑值。
  borStructure: (key) => request('/api/erp/bor_structure/' + encodeURIComponent(key), {
    timeout: 120000
  }),
  borSave: (key, body) => request('/api/erp/bor_save/' + encodeURIComponent(key), {
    method: 'POST', body: body || {}, timeout: 180000
  }),
  // ★ 2026-11-26（用户口径「允许重推，dry-run 不需要」）：订单 BOM 只有真推，
  //   这里不再传 dry_run；要看报文走 API.orderBomPreview，要看字段明细走 API.orderBomAudit。
  orderBomAudit: (key, body) => request('/api/erp/order_bom_audit/' + encodeURIComponent(key), {
    method: 'POST', body: body || {}, timeout: 180000
  }),
  pushOrderBom: (key, orderNo, dims) => request('/api/erp/order_bom_push/' + encodeURIComponent(key), {
    method: 'POST', body: { order_no: orderNo || '', dims: dims || null }, timeout: 300000
  }),
  // ★ 2026-11-27 一键推送：后端按产品资料 fIfCategory（1=类货品）自动选通道
  pushAuto: (key, orderNo) => request('/api/erp/push_auto/' + encodeURIComponent(key), {
    method: 'POST', body: { order_no: orderNo || '' }, timeout: 600000
  }),
  // ★ 2026-11-25 五步流程：进度存后端数据库，顺序锁也在后端算 —— 前端只拿结果渲染
  workbenchFlow: (key) => request('/api/workbench/flow?key=' + encodeURIComponent(key), { timeout: 30000 }),
  workbenchEnter: (key, step) => request('/api/workbench/enter', {
    method: 'POST', body: { key: key, step: step }, timeout: 30000
  }),
  // 第③步「BOM 校验」确认：后端重算缺口，0 缺口才打标放行第④步（2026-11-25 修死锁）
  workbenchVerify3: (key) => request('/api/workbench/verify_step3', {
    method: 'POST', body: { key: key }, timeout: 120000
  })
};

/* --------------------------------------------------------------------------
   状态
   -------------------------------------------------------------------------- */
let UPLOAD_MODELS = [];
let UPLOAD_SKILLS = [];
let UPLOAD_ACTIVE_MODEL = '';
let UPLOAD_LOADING = null;
let UPLOAD_SELECTED_EXPERTS = [];
let UPLOAD_SELECTED_STRATEGY = '';
let UPLOAD_MATCH = null;
let UPLOAD_MATCH_SEQ = 0;
// 2026-11-30：文件选完自动上传并检查。序号用于避免用户快速换文件时旧上传回写新状态。
let UPLOAD_AUTO_SEQ = 0;
const state = {
  step: 1,
  // ★ 2026-11-25 五步流程进度（后端 /api/workbench/flow 返回，落库事实来源）：
  //   {steps:[{step,title,done,enterable,state}], flags:{1..5}, cur, allow_max, msg}
  flow: null,
  operator: '工作台',
  user: {},
  history: [],
  selectedHistory: '',
  key: '',
  data: null,
  // ★ 2026-11-25：读时被「AI 臆造行」口径隐藏的行（后端 ai_dropped，纯展示，不动数据）
  aiDropped: [],
  quality: null,
  qualityData: null,
  qualityKey: '',
  qualityLoading: false,
  qualityError: '',
  qualitySeq: 0,
  loadSeq: 0,
  parts: [],
  assemblies: [],
  rows: [],
  collapsed: new Set(),
  selectedRow: '',
  edits: new Map(),
  structuralDirty: false,
  filter: 'all',
  // ★ 2026-12-03：③页结构确认分两个卡页 'bom'（产品→部件→材料）/ 'bor'（父阶→制程/工序）
  bomView: 'bom',
  bor: { key: '', loading: false, saving: false, data: null, error: '', seq: 0, collapsed: new Set(),
    selG: '', selM: '', del: new Set(), foldedOnce: false },
  query: '',
  parse: { taskId: '', running: false, pct: 0, logs: [], error: '', doneKey: '', mode: '', elapsed: 0, logKey: '', run: null },
  parseTimer: null,
  parseGen: 0,
  targetStates: { bom: 'idle', order: 'idle', bor: 'idle' },
  writeRoute: '',
  lastWrite: '',
  uploadFile: null,
  asm: { key: '', loading: false, list: [], view: 'iso', gen: {}, pending: null },
  uploadPreviewUrl: '',
  pendingUpload: null,
  prepared: null,
  structure: null,
  structureKey: '',
  preflightDone: false,
  // ★ 2026-11-30：体检弹窗点「进入下一步」时若还在检查/出图，先记下，
  //   等检查结束自动 startParse；不再只切步骤导致停在「等待解析任务」。
  healthNextQueued: false,
  gapFix: null,
  matPick: { mode: '', rid: '', seq: 0, timer: null, rows: [], page: 0, total: 0, loading: false, hasMore: false, q: '' },
  erpPick: { seq: 0, timer: null, items: [], total: 0, loading: false, q: '', goodsType: 0, target: null },
  partPick: { mode: '', rid: '', src: 'std', seq: 0, timer: null, rows: [], page: 0, total: 0, loading: false, hasMore: false, q: '' },
  productDirty: false,
  gapPriceCache: {},
  gapPriceAt: 0,
  gapPricePromise: null,
  gapPriceSig: '',
  procModal: null,
  procChanges: new Map(),
  drawIdx: 0,
  writeBusy: false,
  versions: [],
  versionB: 0,
  versionBusy: false,
  flowAction: null
};

/* --------------------------------------------------------------------------
   通用 UI
   -------------------------------------------------------------------------- */
function toast(msg) {
  const el = $('#toast');
  el.textContent = String(msg || '');
  el.classList.add('show');
  clearTimeout(toast._timer);
  toast._timer = setTimeout(() => el.classList.remove('show'), 3600);
}

function busy(text) {
  $('#loadingText').textContent = text || '处理中…';
  $('#loadingOverlay').classList.add('show');
}
function idle() { $('#loadingOverlay').classList.remove('show'); }

function showConfirm(opts) {
  const modal = $('#confirmModal');
  $('#confirmTitle').textContent = opts.title || '确认';
  $('#confirmBody').innerHTML = opts.body || '';
  const ok = $('#confirmOk');
  ok.textContent = opts.okText || '确认';
  ok.disabled = opts.okEnabled === false;
  ok.classList.toggle('danger', !!opts.danger);
  ok.style.background = opts.danger ? 'var(--red)' : '';
  ok.style.borderColor = opts.danger ? 'var(--red)' : '';
  modal.classList.add('show');
  ok.onclick = async () => {
    if (ok.disabled) return;
    ok.disabled = true;
    try { if (opts.onOk) await opts.onOk(); } finally { ok.disabled = false; }
  };
}

function hideConfirm() { $('#confirmModal').classList.remove('show'); }

function setOperator(name) {
  const v = String(name || '').trim() || '工作台';
  state.operator = v;
  $('#operatorLabel').textContent = v;
  $('#operatorAvatar').textContent = v.slice(0, 1) || '操';
  try { localStorage.setItem(LS_OPERATOR, v); } catch (e) { /* ignore */ }
}

/* --------------------------------------------------------------------------
   用户登录（免密选择用户名，2026-11-25）
   原先工作台只有 localStorage 里的「操作人」名字，没有任何登录入口，
   用户点上方的胶囊也切不了人 —— 现在接 /api/user/list + /api/user/login，
   登录后同时写 /api/user/current（刷新/换地址都能恢复）。
   -------------------------------------------------------------------------- */
function openUserModal() {
  $('#userModal').classList.add('show');
  loadUserOptions();
}
function closeUserModal() { $('#userModal').classList.remove('show'); }

async function loadUserOptions(prefer) {
  const sel = $('#userSelect');
  const hint = $('#userHint');
  const btn = $('#userLogin');
  if (!sel) return;
  /* ★ 2026-11-25（用户口径「用户的选择登录还是不对」）：app_user 有两百多人，
     原生 select 既不能搜也不好看 —— 直接走共用下拉（搜索 + 滚动分页懒加载），
     选项文案「姓名（工号）」由 fselSplit 自动拆成主/副两行。 */
  if (!sel.dataset.fsel) initFancySelect(sel, { scope: 'user', emptyText: '请选择用户' });
  if (hint) hint.textContent = '用户列表加载中，请稍候…';
  // 244 个用户首查约 1.6 秒；加载中把登录按钮禁用，避免用户点「加载中…」被提示「请先选择用户名」
  if (btn) { btn.disabled = true; btn.textContent = '加载中…'; }
  sel.innerHTML = '<option value="">加载中…</option>';
  try {
    const r = await API.userList();
    const rows = (r && r.rows) || [];
    if (!rows.length) {
      sel.innerHTML = '<option value="">暂无用户，请先拉取 ERP 用户</option>';
      if (hint) hint.textContent = '本地 app_user 表为空，点左下「拉取 ERP 用户」。';
      return;
    }
    /* 文案：姓名与工号相同的（ERP 里大量如此）只显示一遍，别「022023（022023）」 */
    sel.innerHTML = rows.map((u) => {
      const code = String(u.user_code || '').trim();
      const name = String(u.user_name || '').trim();
      const label = (name && name !== code) ? (name + '（' + code + '）') : (name || code);
      return '<option value="' + esc(code) + '">' + esc(label) + '</option>';
    }).join('');
    const want = prefer || (state.user && (state.user.user_code || state.user.user_name)) || '';
    if (want) {
      const hit = rows.find((u) => u.user_code === want) || rows.find((u) => u.user_name === want);
      if (hit) sel.value = hit.user_code;
    }
    if (hint) hint.textContent = '共 ' + rows.length + ' 个用户。';
  } catch (e) {
    sel.innerHTML = '<option value="">用户列表加载失败</option>';
    if (hint) hint.textContent = '加载失败：' + e.message;
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = '登录'; }
  }
}

async function doUserLogin() {
  const sel = $('#userSelect');
  if (!sel) return;
  const code = sel.value;
  if (!code) { toast('请先选择用户名'); return; }
  const btn = $('#userLogin');
  if (btn) { btn.disabled = true; btn.textContent = '登录中…'; }
  try {
    const r = await API.userLogin(code);
    const u = (r && r.user) || {};
    state.user = u;
    setOperator(u.user_name || u.user_code || code);
    try { await API.userSave(u); } catch (e) { /* 服务端记忆失败不影响本次登录 */ }
    closeUserModal();
    toast('✅ 已登录：' + (u.user_name || u.user_code || code));
  } catch (e) {
    toast('❌ 登录失败：' + e.message);
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = '登录'; }
  }
}

async function syncErpUsers(ev) {
  const btn = $('#userSync');
  const hint = $('#userHint');
  const force = !!(ev && ev.shiftKey);
  if (btn) { btn.disabled = true; btn.textContent = '同步中…'; }
  try {
    const r = await API.userSync(force);
    const n = (r && (r.count || r.synced || (r.rows && r.rows.length))) || 0;
    if (hint) hint.textContent = '已同步 ' + n + ' 个用户。';
    await loadUserOptions();
  } catch (e) {
    if (hint) hint.textContent = '同步失败：' + e.message;
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = '拉取 ERP 用户'; }
  }
}

/* --------------------------------------------------------------------------
   五步流程口径（2026-11-25 用户要求）
   ① 图纸体检 → ② AI解析 → ③ BOM校验 → ④ 生成BOM → ⑤ 撤回BOM
   全站状态文案只认这五步：步骤条、顶栏当前文件、历史列表的「流程状态」列
   都从 flowStage()/flowStateText() 取，不再出现「已落库 / 待基础维护」这类
   后端状态机原词。
   -------------------------------------------------------------------------- */
const FLOW = ['① 图纸体检', '② AI解析', '③ BOM校验', '④ 生成BOM', '⑤ 撤回BOM'];

function flowPushDone() {
  return ['bom', 'order', 'bor'].some((k) => state.targetStates[k] === 'done') || !!state.lastWrite;
}
function flowMissing() {
  const s = (state.data && state.data.summary) || {};
  return Number(s.missing_price || 0) + Number(s.missing_erp || 0)
    + Number(s.missing_material || 0);
}

function fmtSec(v) {
  const n = Number(v);
  return Number.isFinite(n) ? (Math.round(n * 10) / 10).toFixed(1) + 's' : '—';
}
function currentParseRun() {
  return (state.data && state.data.parse_run) || state.parse.run || {};
}
function renderParseRun(run) {
  const times = (run && run.timings) || [];
  $$('#parsePipeline .pipe-time').forEach((el, i) => {
    el.textContent = times[i] == null ? '—' : fmtSec(times[i]);
  });
}
function flowStage() {
  if (!state.data) return state.parse.running ? 2 : 1;
  if (flowPushDone()) return 5;
  if (flowMissing() === 0 && state.edits.size === 0) return 4;
  return 3;
}
function flowStateText(n) {
  /* ★ 2026-11-25 状态以后端落库进度为准（用户实报：明明只到第③步，第④步却显示
     「已生成」、顶栏跳到第⑤步 —— 不能再拿 localStorage 的写入留痕倒推流程状态）。
     后端 flags 说完成 → 已完成；没完成 → 给「待…」；正在跑的解析单独显示「解析中」。 */
  if (state.flow) {
    if (n === 2 && state.parse.running) {
      return state.parse.elapsed ? ('解析中 · ' + fmtSec(state.parse.elapsed)) : '解析中';
    }
    if (flowDoneFlag(n)) {
      if (n === 2) {
        const r = currentParseRun();
        if (r && r.total_s) return '已完成 · ' + fmtSec(r.total_s);
      }
      if (n === 3 && flowMissing()) return '已完成·有缺口';
      return '已完成';
    }
    if (n === 1) return '待体检';
    if (n === 2) return '待解析';
    if (n === 3) return flowMissing() ? '有缺口（未保存）' : '待校验';
    if (n === 4) return '待生成';
    if (n === 5) return flowAllowMax() >= 5 ? '可撤回' : '未解锁';
    return '';
  }
  return _flowStateTextRaw(n);
}
function _flowStateTextRaw(n) {
  const has = !!state.data;
  const q = state.quality;
  if (n === 1) {
    if (q) {
      const sum = q.summary || {};
      if (Number(sum.fail || 0) > 0) return '不符合';
      if (Number(sum.warn || 0) > 0) return '需修正';
      return '已完成';
    }
    if (!has && state.pendingUpload && state.preflightDone) {
      return state.qualityError ? '检查未完成' : '检查完成';
    }
    return has ? '已完成' : '待体检';
  }
  if (n === 2) {
    if (state.parse.running) {
      return state.parse.elapsed ? ('解析中 · ' + fmtSec(state.parse.elapsed)) : '解析中';
    }
    if (has) {
      const r = currentParseRun();
      return (r && r.total_s) ? ('已完成 · ' + fmtSec(r.total_s)) : '已完成';
    }
    return '待解析';
  }
  if (n === 3) {
    if (!has) return '待校验';
    if (state.edits.size) return editFieldCount() + ' 处修改';
    return flowMissing() ? '有缺口' : '已校验';
  }
  if (n === 4) {
    if (flowPushDone()) return '已生成';
    return has ? '待生成' : '待生成';
  }
  if (n === 5) return has ? '可撤回' : '无记录';
  return '';
}
function flowStateTone(n) {
  const t = flowStateText(n);
  if (/不符合|失败/.test(t)) return 'bad';
  if (/缺口|待|解析中|处修改/.test(t)) return 'warn';
  return 'ok';
}

const STEP_META = {
  1: { icon: '1', primary: '选择历史图纸', title: '图纸体检', detail: '', state: '待开始', tone: 'wait' },
  2: { icon: '2', primary: '进入 BOM 校验', title: 'AI 解析', detail: '', state: '待开始', tone: 'wait' },
  3: { icon: '3', primary: '进入生成 BOM', title: 'BOM 校验', detail: '', state: '待校验', tone: 'wait' },
  4: { icon: '4', primary: '一键体检并写入', title: '生成 BOM', detail: '', state: '待写入', tone: 'wait' },
  5: { icon: '5', primary: '撤回本系统记录', title: '撤回 BOM', detail: '', state: '可撤回', tone: 'wait' }
};

/* ★ 2026-11-25 用户口径「步骤不能跳着点击，状态都存后台和数据库」：
   能不能进第 N 步由后端 /api/workbench/flow 的 allow_max 决定（允许到 = 连续已完成
   前缀的下一步），done 标记也以后端 flags 为准；前端这两函数只做渲染与显示，
   不参与判定。后端没数据（还没体检过的图纸）时回落 allow_max=1。 */
function flowAllowMax() {
  if (state.flow && state.flow.allow_max) return Number(state.flow.allow_max);
  // ★ 2026-11-25（用户实报「解析中切到第①步就回不去第②步」）：
  //   后端进度没拿回来时（服务重启/接口超时/首帧未加载），旧实现一律回落 1，
  //   用户在前面几步之间来回切就被锁在第①步。这里按本地已知事实兜底放宽：
  //   体检报告已出 → 可进第②步；解析正在跑 → 第②步处于「进行中」，必须能回看；
  //   已有 BOM 树 → 可进第③步。真判定仍以后端 allow_max 为准，拿到就用后端。
  let m = 1;
  if (state.quality || state.data || state.pendingUpload) m = 2;
  if (state.data) m = 3;
  if (state.parse && state.parse.running) m = Math.max(m, 2);
  return m;
}
function flowDoneFlag(n) {
  return !!(state.flow && state.flow.flags && state.flow.flags[String(n)]);
}
/* ★ 2026-12-03（用户口径「切换不该把步骤改掉，下次加载要回到具体步骤」）：
   后端 cur = 用户上次停留的位置（不被 allow_max 改写），open = 本次能停留的位置。
   恢复时用 open；只有真越界（缺口把 s3 撤了）才临时停在 allow，用户点过的新位置
   仍留在库里，缺口补完下次加载照旧回到那一步。 */
function flowResumeStep(def, flow) {
  const f = flow || state.flow;
  if (!f) return def || 1;
  const cur = Number(f.cur) || 0;
  const allow = Number(f.allow_max) || 1;
  const open = f.open != null ? Number(f.open) : Math.min(cur || 1, allow);
  return Math.max(1, Math.min(open || 1, 5));
}
function stepDone(n) {
  if (state.flow) return flowDoneFlag(n);
  // 后端进度还没拉回来（首屏首帧）→ 按本地已知事实过渡一帧，随后 syncFlow 覆盖
  if (n === 1) return !!state.quality && (!!state.data || !!state.pendingUpload);
  if (!state.data) return false;
  if (n === 2) return !state.parse.running;
  if (n === 3) return flowMissing() === 0 && state.edits.size === 0;
  if (n === 4) return flowPushDone();
  if (n === 5) return false;
  return false;
}

function stepLocked(n) {
  return n > flowAllowMax();
}

async function syncFlow(key) {
  /* 拉后端进度并回填 state.flow；失败保持旧值（不把界面锁死）
     ★ 2026-12-03 深夜：防竞态原来靠 flowSeq 计数器，可同一张图有 4 处会顺手 syncFlow
     （体检 finally / 解析轮询 / 生成BOM / loadRecord），互相把对方的 seq 顶掉，
     init 拿到 null 就按第①步落地 —— 用户实报「刷新又回第①步」。
     改成按 key 守：慢回来的旧请求只要还停在同一个 key 就照写（值一样），
     切了图才丢弃。这比计数器少一个状态，也不会被同 key 的并发请求误伤。 */
  const k = key || state.key;
  if (!k) { state.flow = null; return null; }
  try {
    const r = await API.workbenchFlow(k);
    if (state.key === k) state.flow = r && r.ok ? r : null;
  } catch (e) { /* 拉取失败保留旧值 */ }
  return state.flow;
}

async function setStep(n, force) {
  /* ★ 2026-12-03（用户实报「缺口补完也进不了第④步，非得刷新页面」）：
     旧顺序是**先拿本地缓存的 allow_max 拦，再问后端** —— 补完缺口后 state.flow 还是
     补之前那份（allow_max=3），点④被本地拦下，后端的 enter 根本没发出去。
     改成先问后端：/api/workbench/enter 就是「能不能进这一步」的唯一裁决，
     它返回的 flow 顺手当最新进度用。后端拒绝才提示，前端不再自己判一次。
     渲染逻辑全部保持不变，只是把裁决前移；force / 解析中回看仍然纯本地。 */
  const askFirst = !force && state.key && !(n === 2 && state.parse && state.parse.running);
  if (askFirst) {
    try {
      const r = await API.workbenchEnter(state.key, n);
      if (!r || !r.ok) {
        toast((r && r.message) || '进入该步骤失败');
        return;
      }
      state.flow = r;                      // 后端放行 → 进度就是最新的
    } catch (e) {
      toast((e && e.message) || '进入该步骤失败');
      await syncFlow(state.key);
      if (n > flowAllowMax()) return;      // 后端确实不让进，按最新进度拦
    }
  } else if (!force) {
    const allow = flowAllowMax();
    if (n > allow) {
      toast(state.flow && state.flow.msg
        ? state.flow.msg
        : ('第' + n + '步要先完成前一步才能进入'));
      return;
    }
  }
  // ★ 2026-11-25 用户实报「点第①②步后状态就变了、看不了」：回退查看上游步骤时
  //   不再清下游会话态（编辑/写入留痕/批次号）。真正要重解析时由「开始解析」清，
  //   见 startParse 里的 resetDownstreamState()。
  state.step = n;
  $$('.step-page').forEach((p) => p.classList.toggle('show', +p.dataset.stepPage === n));
  /* ★ 2026-11-28：上传常驻面板已移到流程条之前（全页最上方），
     只在 ① 图纸体检步骤显示，避免在 ②~⑤ 步占住首屏。 */
  const uploadPanel = $('#uploadModal');
  if (uploadPanel) uploadPanel.style.display = n === 1 ? '' : 'none';
  $$('.step').forEach((b) => {
    const k = +b.dataset.step;
    b.classList.toggle('active', k === n);
    b.classList.toggle('done', stepDone(k) && k !== n);
    b.classList.toggle('locked', stepLocked(k));
  });
  const st = STEP_META[n];
  // ★ 2026-11-25：五个状态统一从 flowStateText 取，别再写死「已落库」
  for (let i = 1; i <= 5; i += 1) {
    const el = $('#stepState' + i);
    if (el) el.textContent = flowStateText(i);
  }
  renderFlow();
  if (n === 1) renderStep1();
  if (n === 3) renderBomTable();
  if (n === 4) renderStep4();
  if (n === 5) renderStep5();
  renderDrawingRail();
  renderTopContext();
  /* 进哪一步这个动作本身也落库（cur_step）—— 已在函数开头问过后端，这里不再重复发；
     解析正在进行中进第②步只做「回看进度」，不写 cur_step（旧行为保留）。 */
}

/* 第③步「BOM 校验」的确认动作：缺口由后端重算（前端不数缺口），0 缺口才打标放行第④步。
   2026-11-25 修死锁：旧口径 s3 只在「一次性保存」时打标，0 缺口的图纸没有行要改 → 永远
   停在「待校验」，主按钮「进入生成 BOM」又被顺序锁拦下。 */
async function verifyStep3AndNext() {
  if (!state.key) { toast('先选一张图纸'); return; }
  try {
    const r = await API.workbenchVerify3(state.key);
    if (r && r.flow && r.flow.ok) state.flow = r.flow;   // 后端已打标：界面按新进度放行
    if (r && r.ok) {
      toast(r.message || '校验通过');
      renderFlow();
      setStep(4);
    } else {
      toast((r && r.message) || '还有缺口，先处理再校验');
      renderFlow();
    }
  } catch (e) {
    toast((e && e.message) || '校验失败');
  }
}

function flowMetricsHtml(q) {
  const sum = (q && q.summary) || {};
  const score = q && q.score != null ? q.score : '—';
  return '<div class="flow-metrics">'
    + '<span class="flow-metric score"><em>评分</em><b>' + esc(String(score)) + '</b><small>/100</small></span>'
    + '<span class="flow-metric ok"><em>符合</em><b>' + esc(String(sum.ok || 0)) + '</b><small>项</small></span>'
    + '<span class="flow-metric warn"><em>需修正</em><b>' + esc(String(sum.warn || 0)) + '</b><small>项</small></span>'
    + '<span class="flow-metric bad"><em>不符合</em><b>' + esc(String(sum.fail || 0)) + '</b><small>项</small></span>'
    + '</div>';
}

function renderFlow() {
  const n = state.step;
  const meta = STEP_META[n];
  let title = meta.title;
  let detail = meta.detail;
  let detailHtml = '';
  let stateText = meta.state;
  let tone = meta.tone;
  let primary = meta.primary;
  let secondary = '';
  let onPrimary = null;
  let onSecondary = null;
  let onRecheck = null;
  let primaryDisabled = false;
  let recheckDisabled = false;

  if (n === 1) {
    const pending = state.pendingUpload;
    if (!state.data && pending) {
      const q = state.quality;
      if (state.qualityLoading) {
        title = '正在检查图纸并生成总览…';
        detail = '检查阶段一次完成：读取图框、轮廓、文字层与尺寸标注，生成全量图纸；② AI 只做语义补全，不重复读 CAD、不重复出图。';
        stateText = '检查中';
        tone = 'wait';
        primary = '检查中…';
        primaryDisabled = true;
        secondary = '选择历史';
        onSecondary = openHistory;
      } else if (state.preflightDone) {
        if (q) {
          const sum = q.summary || {};
          title = '图纸体检';
          detail = '评分 ' + (q.score == null ? '—' : q.score) + '/100 · 符合 ' + (sum.ok || 0)
            + ' 项 · 需修正 ' + (sum.warn || 0) + ' 项 · '
            + ((state.prepared && state.prepared.deferred) ? '总览图 ' : '预览图 ')
            + ((state.prepared && state.prepared.images.length) || 0) + ' 张';
          detailHtml = flowMetricsHtml(q);
          stateText = q.label;
          tone = q.status === 'ok' ? 'ok' : 'wait';
          primary = q.status === 'ok' ? '进入 AI 解析' : '仍然进入 AI 解析';
        } else {
          title = '图纸检查未完成';
          detail = state.qualityError || '检查阶段没有返回报告；可重新检查，或直接进入 AI 解析。';
          stateText = '检查未完成';
          tone = 'bad';
          primary = '仍然进入 AI 解析';
        }
        onPrimary = () => startParse(pending);
        secondary = '重新上传';
        onSecondary = openUpload;
        onRecheck = () => runDrawingCheck(pending);
        recheckDisabled = state.qualityLoading;
      } else {
        title = '等待图纸检查';
        detail = '上传后先检查图纸并生成总览图；检查完成前不会启动 AI 解析。';
        stateText = '待检查';
        tone = 'wait';
        primary = '检查图纸';
        onPrimary = () => runDrawingCheck(pending);
        secondary = '重新上传';
        onSecondary = openUpload;
      }
    } else if (state.data) {
      const q = qualityFor(state.key);
      if (q) {
        const sum = q.summary || {};
        title = '图纸体检';
        detail = '评分 ' + (q.score == null ? '—' : q.score) + '/100 · 符合 ' + (sum.ok || 0)
          + ' 项 · 需修正 ' + (sum.warn || 0) + ' 项 · 不符合 ' + (sum.fail || 0) + ' 项';
        detailHtml = flowMetricsHtml(q);
        stateText = q.label;
        tone = q.status === 'ok' ? 'ok' : (q.status === 'na' ? 'wait' : 'wait');
      } else {
        title = '正在检查图纸规范与轮廓…';
        detail = '检查完成后显示结论；BOM 缺口统一在 ③ 页处理。';
        stateText = state.qualityError ? '检查未完成' : '检查中';
        tone = 'wait';
      }
      primary = '进入 BOM 校验';
      onPrimary = () => setStep(3);
      secondary = '选择历史';
      onSecondary = openHistory;
      onRecheck = () => recheckDrawing();
      recheckDisabled = state.qualityLoading;
    } else {
      primary = '上传图纸';
      onPrimary = openUpload;
      secondary = '选择历史';
      onSecondary = openHistory;
    }
  } else if (n === 2) {
    if (state.parse.running) {
      title = '正在解析：' + esc(state.parse.stage || '后台处理中');
      detail = '进度 ' + Math.round(state.parse.pct || 0) + '% · ' + (state.parse.logs || []).length + ' 条日志';
      stateText = '解析中'; tone = 'wait';
      primary = '取消解析';
      onPrimary = cancelParse;
      secondary = '';
      onSecondary = null;
    } else if (state.data) {
      title = '解析已完成，结果已落库';
      detail = '可直接进入 BOM 校验；修改缺口后一次保存。';
      stateText = '已完成'; tone = 'ok';
      primary = '进入 BOM 校验';
      onPrimary = () => setStep(3);
      secondary = '上一步';
      onSecondary = () => setStep(1);
    } else {
      primary = '上一步';
      onPrimary = () => setStep(1);
      secondary = '';
      onSecondary = null;
    }
  } else if (n === 3) {
    const s = state.data ? (state.data.summary || {}) : {};
    const dirty = state.edits.size ? editFieldCount() : (state.structuralDirty ? 1 : 0);
    title = dirty ? '有 ' + (state.structuralDirty && !editFieldCount() ? '结构变更' : (dirty + ' 处修改')) + '待保存' : '校验结果';
    detail = '缺价 ' + (s.missing_price || 0) + ' 行 · 缺 ERP 编码 ' + (s.missing_erp || 0) + ' 行'
      + ((s.missing_material || 0) ? (' · 缺物料 ' + (s.missing_material || 0) + ' 行') : '')
      + (s.missing_order_no ? ' · 订单号未填（第④步订单 BOM 会拦截）' : '');
    const hasGap = (s.missing_price || 0) || (s.missing_erp || 0) || (s.missing_material || 0);
    stateText = dirty ? '待保存' : (hasGap ? '有缺口' : '已校验');
    tone = dirty || hasGap ? 'wait' : 'ok';
    primary = dirty ? '一次性保存' : '进入生成 BOM';
    onPrimary = dirty ? () => saveBom(false) : verifyStep3AndNext;
    secondary = '';
    onSecondary = null;
  } else if (n === 4) {
    const [badgeText, badgeTone] = writeBadgeStatus();
    title = '生成并写入 ERP';
    detail = '标准 BOM → 订单 BOM → 标准 BOR；一次确认后依次提交。';
    stateText = badgeText;
    tone = badgeTone === 'done' ? 'ok' : badgeTone === 'fail' ? 'bad' : 'wait';
    primary = '一键体检并写入';
    onPrimary = writeAll;
    secondary = '刷新状态';
    onSecondary = () => renderStep4();
  } else if (n === 5) {
    title = state.data ? '撤回本系统记录' : '没有可撤回的记录';
    detail = 'ERP 侧撤回需在数夫 ERP 处理；这里只删除本系统解析记录。';
    stateText = state.data ? '可撤回' : '无可撤回';
    tone = 'wait';
    primary = '撤回本系统记录';
    onPrimary = confirmDeleteRecord;
    secondary = '';
    onSecondary = null;
  }

  $('#flowSignal').textContent = String(meta.icon || n);
  $('#flowTitle').textContent = title;
  const fdetail = $('#flowDetail');
  if (detailHtml) fdetail.innerHTML = detailHtml;
  else fdetail.textContent = detail;
  const fs = $('#flowState');
  fs.textContent = stateText;
  fs.className = 'flow-state ' + tone;
  const p = $('#flowPrimary');
  p.textContent = primary;
  p.disabled = primaryDisabled;
  p.onclick = onPrimary;
  const s = $('#flowSecondary');
  s.textContent = secondary || '—';
  s.style.display = secondary ? '' : 'none';
  s.onclick = onSecondary;
  const rc = $('#flowRecheck');
  if (rc) {
    rc.style.display = onRecheck ? '' : 'none';
    rc.disabled = !!recheckDisabled;
    rc.onclick = onRecheck;
  }
}

function openParseLog() {
  const key = state.key || '';
  const modal = $('#parseLogModal');
  const view = $('#parseLogView');
  const meta = $('#parseLogMeta');
  const live = (state.parse.logs || []).slice(-400);
  if (live.length) {
    view.textContent = parseLogText(live);
    meta.textContent = (key || '当前记录') + ' · ' + live.length + ' 条日志';
    modal.classList.add('show');
    setTimeout(() => { view.scrollTop = 0; }, 0);
    return;
  }
  view.textContent = '正在读取历史日志…';
  meta.textContent = (key || '当前记录') + ' · 读取中…';
  modal.classList.add('show');
  setTimeout(() => { view.scrollTop = 0; }, 0);
  if (!key) {
    view.textContent = '暂无日志：当前没有选中记录';
    return;
  }
  API.parseLog(key).then((r) => {
    if (state.key !== key) return;
    const lines = (r && r.lines) || [];
    if (r && r.timings && r.timings.length) {
      state.parse.run = { total_s: r.total_s || 0, timings: r.timings };
      if (state.data && !state.data.parse_run) state.data.parse_run = state.parse.run;
      renderParsePage();
      renderFlow();
    }
    view.textContent = lines.length ? parseLogText(lines) : ((r && r.msg) || '暂无历史日志');
    meta.textContent = (key || '当前记录') + ' · ' + (lines.length
      ? (lines.length + ' 条 · ' + ((r.start_ts || r.started_at || '').slice(0, 19)
        + ' → ' + (r.finished_at || '').slice(0, 19)) + (r.total_s ? (' · 全程 ' + fmtSec(r.total_s)) : ''))
      : '暂无历史日志');
    view.scrollTop = 0;
  }).catch((e) => {
    view.textContent = '读取历史日志失败：' + (e && e.message ? e.message : e);
  });
}

/* --------------------------------------------------------------------------
   历史列表
   -------------------------------------------------------------------------- */
async function loadHistory() {
  try {
    const r = await API.history();
    state.history = Array.isArray(r) ? r : (r && r.rows) || [];
  } catch (e) {
    state.history = [];
    toast('历史记录读取失败：' + e.message);
  }
  renderHistory();
  renderHistorySummary();
}

function historyName(r) { return r.name || r.pdf_name || r.key || ''; }
// ★ 2026-11-25：流程状态列按五步口径映射，不再透出后端状态机原词
//   （待BOM确认 / 待基础维护 / 已确认）
function historyStatus(r) {
  const ps = historyParseStatus(r);
  if (ps === '解析失败') return '② AI解析 · 失败';
  if (ps !== '已解析') return '② AI解析 · ' + ps;
  const s = String(r.status || r.stage || '');
  if (/已撤回|撤回/.test(s)) return '⑤ 撤回BOM · 已撤回';
  if (/已确认|已生成|已写入|完成/.test(s)) return '④ 生成BOM · 已生成';
  if (/待基础维护|基础维护/.test(s)) return '④ 生成BOM · 待生成';
  return '③ BOM校验 · 待校验';
}
function historyProduct(r) { return r.product || r.product_name || '—'; }
function historySource(r) { return r.source || '—'; }
function historyTime(r) { return r.updated_at || r.mtime || r.time || '—'; }
function historyParts(r) {
  if (r.stats && r.stats.total != null) return r.stats.total;
  if (r.stats && r.stats.parts != null) return r.stats.parts;
  if (r.count != null) return r.count;
  return r.parts_count != null ? r.parts_count : '—';
}
function historyGaps(r) {
  if (r.stats && r.stats.gaps != null) return r.stats.gaps;
  return r.gaps != null ? r.gaps : '—';
}

function historyParseStatus(r) {
  if (r.parse_failed) return '解析失败';
  const n = Number(r.count);
  if (n === 0) return '解析失败';
  if (n > 0 || r.ok === true || r.parsed_at) return '已解析';
  if (r.status === 'parsing' || r.stage === 'parsing') return '解析中';
  return '待解析';
}
function historyParseTone(r) {
  const s = historyParseStatus(r);
  return s === '已解析' ? 'ok' : (s === '解析失败' ? 'bad' : 'warn');
}
function historyOperator(r) {
  const v = r.parsed_by;
  if (v == null) return '—';
  const t = String(v).trim();
  return (!t || t.toLowerCase() === 'none' || t.toLowerCase() === 'null' || t === 'nan') ? '—' : t;
}

function renderHistory() {
  const tb = $('#historyTbody');
  if (!tb) return;
  const count = $('#historyCount');
  if (count) count.textContent = '共 ' + state.history.length + ' 条';
  const oldCount = state.history.filter((r) => r.old).length;
  const purge = $('#historyPurge');
  if (purge) {
    purge.disabled = !oldCount;
    purge.textContent = oldCount ? ('清理旧记录 (' + oldCount + ')') : '清理旧记录';
  }
  if (!state.history.length) {
    tb.innerHTML = '<tr><td colspan="12" style="padding:28px;text-align:center;color:var(--muted)">暂无历史解析记录</td></tr>';
    $('#historyConfirm').disabled = true;
    const del = $('#historyDelete');
    if (del) del.disabled = true;
    const purgeEmpty = $('#historyPurge');
    if (purgeEmpty) purgeEmpty.disabled = true;
    return;
  }
  tb.innerHTML = state.history.map((r) => {
    const name = historyName(r);
    const sel = name === state.selectedHistory ? ' sel' : '';
    const flow = historyStatus(r);
    const flowOk = /已确认|已生成|已写入|已保存|完成|已撤回|已校验/.test(flow);
    const parseTone = historyParseTone(r);
    const pending = !!r.pending_valuation;
    const cost = (v) => '<td class="money">' + (pending || v == null || v === '' ? '—' : '¥' + fmt(v)) + '</td>';
    return '<tr data-name="' + esc(name) + '" class="' + sel + '">'
      + '<td><div class="hfile"><b>' + esc(name || '—') + '</b><span>' + esc(historyProduct(r)) + '</span></div></td>'
      + '<td><span class="badge ' + parseTone + '">' + historyParseStatus(r) + '</span></td>'
      + '<td>' + esc(historyTime(r)) + '</td>'
      + '<td>' + esc(historyOperator(r)) + '</td>'
      + '<td><span class="badge ' + (flowOk ? 'ok' : 'warn') + '">' + esc(flow) + '</span></td>'
      + cost(r.mat) + cost(r.labor) + cost(r.waste) + cost(r.sales) + cost(r.admin) + cost(r.finance) + cost(r.total)
      + '</tr>';
  }).join('');
  $('#historyConfirm').disabled = !state.selectedHistory;
  const del = $('#historyDelete');
  if (del) del.disabled = !state.selectedHistory;
}

function renderHistorySummary() {
  const box = $('#recordNotice');
  if (!box) return;
  if (!state.history.length) { box.style.display = 'none'; return; }
  box.style.display = '';
  box.innerHTML = '<div class="notice-ic">i</div><div><b>共 ' + state.history.length
    + ' 条历史解析记录。</b><br>选择历史只读取本地落库结果，不会重新调用模型。</div>';
}

async function openHistory() {
  // 每次打开都刷新后端历史，避免刚上传/解析完的记录要刷新页面才出现。
  try { await loadHistory(); } catch (e) { /* loadHistory 已提示 */ }
  state.selectedHistory = state.selectedHistory || (state.data && state.key) || (state.history[0] && historyName(state.history[0])) || '';
  renderHistory();
  $('#historyModal').classList.add('show');
}

function closeHistory() { $('#historyModal').classList.remove('show'); }

async function openSelectedHistory() {
  const name = state.selectedHistory;
  if (!name) { toast('请选择一条记录'); return; }
  closeHistory();
  // ★ 2026-12-03（用户口径「切换不该把步骤改掉」）：旧实现在这里硬跳第③步，
  //   于是「从第④步切到另一张图看一眼」就把步骤改了。落点交给 loadRecord
  //   按该图纸自己的 cur_step 恢复，这里不再指定。
  await loadRecord(name, { from: 'history' });
}

/* --------------------------------------------------------------------------
   读取记录 / 渲染总览
   -------------------------------------------------------------------------- */
function clone(v) {
  try { return structuredClone(v); } catch (e) { return JSON.parse(JSON.stringify(v)); }
}

/* --------------------------------------------------------------------------
   图片 BOM：AI 轮廓 / 整体尺寸摘要（后端已算好，前端只渲染）
   -------------------------------------------------------------------------- */
/* --------------------------------------------------------------------------
   图片 BOM：AI 轮廓摘要 —— 2026-11-27 按用户口径从前端移除（第③步不再显示图片栏位）
   -------------------------------------------------------------------------- */

async function loadRecord(key, opt) {
  opt = opt || {};
  if (!key) return false;
  const prevKey = state.key;          // ★ 同一个文件重载（保存后刷新）不改当前步骤
  const seq = ++state.loadSeq;
  if (!opt.silent) busy('读取 BOM 树、成本与 BOR…');   // opt.silent：规则变更后的后台重算，不弹全屏遮罩
  try {
    const data = await API.recordTree(key);
    if (seq !== state.loadSeq) return false;
    if (!data || data.ok === false) throw new Error((data && (data.msg || data.error)) || '读取记录失败');
    state.key = key;
    state.data = data;
    try { localStorage.setItem(LS_LAST_KEY, key); } catch (e) { /* 隐私模式忽略 */ }
    // ★ 2026-11-25：同一文件重新解析后 BOM 会变，但 state.key 不变；
    //   若沿用旧 asm 列表，openAsmDrawer 的 loadAsm(false) 会直接 return，
    //   界面继续显示上一次的 PNG/尺寸，看起来像「重解析没清缓存」。每次载入记录都失效。
    state.asm.key = '';
    state.asm.list = [];
    const asmDrawer = document.getElementById('asmDrawer');
    if (asmDrawer && asmDrawer.classList.contains('show')) loadAsm(true);
    state.parse.run = data.parse_run || null;
    if (!state.parse.running) {
      state.parse.logs = [];
      state.parse.logKey = '';
    }
    state.prepared = null;
    state.structure = null;
    renderStructure(null);
    state.preflightDone = false;
    state.pendingUpload = null;
    state.gapPriceCache = {};
    state.gapPriceAt = 0;
    state.drawIdx = 0;
    if (state.qualityKey !== key) {
      state.quality = null;
      state.qualityData = null;
      state.qualityKey = '';
      state.qualityError = '';
      state.qualityLoading = false;
      state.qualitySeq += 1;
    }
    state.parts = clone(data.parts || []);
    state.assemblies = clone(data.assemblies || []);
    state.edits.clear();
    state.structuralDirty = false;
    state.productDirty = false;
    state.procChanges.clear();
    // opt.keepUi：规则变更后的后台重算沿用当前筛选/搜索/折叠，不把用户视线打断
    if (!opt.keepUi) {
      state.collapsed.clear();
      state.selectedRow = '';
      state.filter = 'all';
      state.query = '';
      $('#bomSearch').value = '';
      $$('.filter-chip').forEach((c) => c.classList.toggle('on', c.dataset.filter === 'all'));
    }
    flattenTree(data);
    loadWriteStates();
    state.targetDetail = {};
    renderAll();   // 订单号在 renderBomSummary → orderNoView() 里统一刷，这里不再单独写一次
    syncGapErpLogButton();
    // 结构骨架是按图纸落盘产物：打开历史记录时单独取，不阻塞 BOM 主链路。
    API.drawingStructure(key).then((r) => {
      if (state.key !== key) return;
      if (r && r.ok && r.structure) {
        state.structure = r.structure;
        renderStructure(r.structure, key);
      }
    }).catch(() => {
      if (state.key === key) renderStructure(null);
    });
    // ★ 2026-11-27（用户口径「识别图片时会显示图片那个栏位前端删除」）：
    //   AI 轮廓缩略图卡已从第③步删除，这里不再请求 imageGeometry。
    renderAiDropped(data.ai_dropped || []);
    loadParseHistoryLog(key);
    /* ★ 2026-12-04（用户口径「选图纸少了读取 BOR」）：BOR 台账在这一步就后台预热。
       第③步的 BOR 卡页原来要等进去才发请求（冷态 3s+，转圈「正在读 BOR 台账…」）；
       现在载入记录时顺手预取，只填缓存不碰表格，进 BOR 卡页直接渲染。
       不放进遮罩里 await —— BOR 是另外一张表，让它拖住 BOM 主链路得不偿失。 */
    warmBor(key);
    // ★ 2026-11-25 五步进度以后端为准：打开**另一份**记录时按 cur_step 恢复上次停留的步骤；
    //   同一个文件重载（保存后 / 切子页回来）只刷新进度与状态文案，不把用户从当前页面推走。
    syncFlow(key).then(() => {
      const cur = state.flow && state.flow.cur ? Number(state.flow.cur) : 0;
      // ★ 2026-12-01（用户实报「解析完跑到第一步」）：解析刚完成时 loadRecord 的
      //   异步 syncFlow 会拿库里的旧 cur_step（很可能还是 1）把页面从第②/③步推回第①步；
      //   解析完成的落点由 pollParseTick 统一决定（进第③步），这里只刷新数据，不抢步骤。
      if (opt.from === 'parse') { renderAll(); return; }
      // ★ 2026-12-03 深夜（用户实报「刷新又回第①步」）：首屏恢复统一由 init 决定 ——
      //   loadRecord 这里再 syncFlow 一次会跟 init 的 syncFlow 抢 flowSeq，
      //   结果 init 拿到 null、按 1 落地。init 自己的流程自己收尾。
      if (opt.from === 'init') { renderAll(); return; }
      if (prevKey && prevKey === key) { renderAll(); return; }
      // 切到有记忆的图纸 → 回到它上次停留的具体步骤（越界时截到 allow）；
      // 没有记忆 → 保持当前视图，但不允许停在未解锁步骤上（截到 allow）。
      const resume = cur ? flowResumeStep(cur) : 0;
      if (resume && resume !== state.step) setStep(resume, true);
      else if (!resume && state.step > flowAllowMax()) setStep(flowAllowMax(), true);
      else renderAll();
    });
    setTimeout(() => { prefetchGapPrices(); }, 250);
    if (opt.from === 'history') toast('已打开：' + key);
    return true;
  } catch (e) {
    if (seq !== state.loadSeq) return false;
    toast('读取失败：' + e.message);
    return false;
  } finally {
    if (seq === state.loadSeq) idle();
  }
}

async function loadParseHistoryLog(key) {
  if (!key || state.parse.running || state.parse.logKey === key) return;
  state.parse.logKey = key;
  try {
    const r = await API.parseLog(key);
    if (state.key !== key || state.parse.running) return;
    const lines = (r && r.lines) || [];
    if (lines.length) state.parse.logs = lines;
    if (r && r.timings && r.timings.length) {
      state.parse.run = { total_s: r.total_s || 0, timings: r.timings };
      if (state.data) state.data.parse_run = state.parse.run;
    }
    renderParsePage();
    renderFlow();
  } catch (e) {
    // 日志读不到不影响 BOM 页；弹窗里会给出具体错误
  }
}

function flattenTree(data) {
  const rows = [];
  let uid = 0;
  const walk = (node, depth, parentName, ancestors, productName) => {
    if (!node || typeof node !== 'object') return;
    const isProject = node.type === 'project';
    const rid = 'r' + (node.i != null ? node.i : 'p') + '_' + (uid++);
    if (!isProject) {
      const row = {
        rid: rid,
        node: node,
        depth: depth,
        parentName: parentName || '',
        ancestors: ancestors.slice(),
        productName: productName || '',
        hasChildren: !!(node.children && node.children.length),
        childrenCount: (node.children || []).length
      };
      rows.push(row);
    }
    const childAncestors = isProject ? ancestors.slice() : ancestors.concat(rid);
    (node.children || []).forEach((c) => walk(c, isProject ? depth : depth + 1, node.name || '', childAncestors,
      productName || (node.type === 'product' ? node.name || '' : '')));
  };
  ((data.tree && data.tree.children) || []).forEach((p) => walk(p, 0, '', [], p.name || ''));
  // 兼容 tree 直接返回 product 数组的情况
  if (!rows.length && Array.isArray(data.tree)) {
    data.tree.forEach((p) => walk(p, 0, '', [], p.name || ''));
  }
  state.rows = rows;
}

function renderAll() {
  renderTopContext();
  renderStep1();
  renderParsePage();
  renderBomSummary();
  renderBomTable();
  applyBomView();          // ★ 2026-12-03：卡页状态跟着数据一起刷新（BOR 卡页不显示树表）
  if (state.bomView === 'bor') loadBorStructure(false);
  renderStep4();
  renderStep5();
  setStep(state.step, true);
}

function renderTopContext() {
  const pending = !state.data ? state.pendingUpload : null;
  const has = !!state.data || !!pending;
  const fileLabel = state.data ? state.key : (pending ? pending.name : '尚未选择图纸');
  $('#currentFile').textContent = fileLabel;
  // ★ 2026-11-25 用户实报「明明只到第③步，顶栏却显示第⑤步」：
  //   顶栏角标改为**当前所在步骤**（state.step），不再用 lastWrite 倒推的整体进度，
  //   与步骤条高亮保持同一口径。
  const stage = FLOW[state.step - 1] || FLOW[0];
  $('#recordPill').textContent = stage;
  $('#recordPill').className = 'stored-pill ' + (flowDoneFlag(state.step) ? '' : 'wait');
  // 2026-11-26 用户口径：顶栏那行「③ BOM校验 · 待校验 · 文件名 · N 行 · 缺价…」不需要，已整段下线
  const navName = $('#navFileName');
  const navStatus = $('#navFileStatus');
  if (navName) navName.textContent = fileLabel;
  if (navStatus) {
    navStatus.textContent = stage + ' · ' + flowStateText(state.step);
    navStatus.className = 'nav-file-status ' + flowStateTone(state.step);
  }
}

function qualityFor(key) {
  return state.quality && state.qualityKey === key ? state.quality : null;
}

function qualityModeFor(key) {
  const ext = fileExt(key);
  if (IMAGE_EXT.includes(ext)) return 'img';
  if (['.dwg', '.dxf'].includes(ext)) return 'cad';
  return 'vlm';
}

async function ensureQuality(key, force) {
  if (!key || state.qualityLoading) return;
  if (!force && qualityFor(key)) return;
  const seq = ++state.qualitySeq;
  state.qualityLoading = true;
  state.qualityKey = key;
  state.qualityError = '';
  renderStep1();
  try {
    const pf = await API.preflightKey(key, qualityModeFor(key));
    if (seq !== state.qualitySeq) return;
    state.qualityData = pf || null;
    state.quality = pf && pf.quality ? pf.quality : null;
    if (!state.quality) {
      state.qualityError = (pf && (pf.msg || pf.error || pf.text)) || '后端未返回检查报告';
    }
  } catch (e) {
    if (seq !== state.qualitySeq) return;
    state.qualityData = null;
    state.quality = null;
    state.qualityError = e.message || '检查失败';
  } finally {
    if (seq !== state.qualitySeq) return;
    state.qualityLoading = false;
    // ★ 2026-11-25：体检出报告后后端已把第①步进度落库 → 重新拉进度，
    //   让步骤条立刻解锁第②步（能不能点仍以后端 allow_max 为准）
    if (state.quality) syncFlow(key).then(() => { renderStep1(); renderFlow(); });
    renderStep1();
    renderFlow();
  }
}

function productRow() {
  return state.rows.find((r) => r.node && r.node.type === 'product') || null;
}

function step1Images() {
  const prepared = state.prepared || {};
  return (prepared.images && prepared.images.length ? prepared.images : ((state.data && state.data.images) || []));
}

function syncStripPageButtons(total, idx) {
  const prev = $('#stripPagePrev');
  const next = $('#stripPageNext');
  if (!prev || !next) return;
  const multiple = total > 1;
  prev.disabled = !multiple || idx <= 0;
  next.disabled = !multiple || idx >= total - 1;
}

/* 第①步预览与图纸抽屉共用 state.drawIdx 和 shiftDrawing()，保证翻页只有一套状态 */
function syncStep1Preview() {
  const imgs = step1Images();
  const preview = $('#previewImg');
  const empty = $('#previewEmpty');
  const badge = $('#previewBadge');
  const n = imgs.length;
  if (!n) {
    preview.style.display = 'none';
    preview.removeAttribute('src');
    empty.style.display = '';
    badge.textContent = '图纸预览';
    $('#previewZoom').style.display = 'none';
    syncStripPageButtons(0, 0);
    return;
  }
  const idx = clampDrawingIdx();
  const info = ((state.data && state.data.images_info) || [])[idx] || {};
  const pending = !state.data ? state.pendingUpload : null;
  preview.src = imgs[idx];
  preview.style.display = '';
  empty.style.display = 'none';
  badge.textContent = info.no
    ? ('图框 ' + info.no)
    : (n > 1 ? ('图框 ' + (idx + 1) + ' / ' + n) : (pending ? (state.preflightDone ? '本次上传 · 已检查/出图' : '本次上传 · 检查中') : '图纸预览'));
  $('#previewZoom').style.display = '';
  const pagesEl = $('#stripPages');
  if (pagesEl) pagesEl.textContent = (idx + 1) + ' / ' + n;
  syncStripPageButtons(n, idx);
}

function renderStep1() {
  const pending = !state.data ? state.pendingUpload : null;
  const d = state.data || {};
  const has = !!state.data || !!pending;
  const s = d.summary || {};
  syncStep1Preview();

  $('#stripFile').textContent = has ? (state.data ? state.key : pending.name) : '—';
  $('#stripSource').textContent = has
    ? (d.source || (pending ? (state.preflightDone ? '本次上传 · 已检查/出图' : '本次上传 · 检查中') : '—'))
    : '—';
  $('#stripUpdated').textContent = has ? (state.data ? (historyTime(findHistory(state.key)) || '—') : '—') : '—';

  const health = $('#previewHealth');
  const detailHealth = $('#recordHealth');
  const score = $('#scoreBig');
  const bar = $('#scoreBar');
  const copy = $('#scoreCopy');
  const checks = $('#recordChecks');
  const q = state.data ? qualityFor(state.key) : (pending ? state.quality : null);
  const qsum = q ? (q.summary || {}) : {};

  if (!has) {
    score.innerHTML = '—<span>/100</span>';
    bar.style.width = '0%';
    copy.textContent = '';
    checks.innerHTML = '<div class="empty-state small"><b>还没有检查结果</b><span>上传图纸或选择历史记录后显示。</span></div>';
    health.textContent = '待检查';
    health.className = 'tag idle';
    detailHealth.textContent = '待检查';
    detailHealth.className = 'tag idle';
    $('#checkProduct').textContent = '—';
    $('#checkParts').textContent = '—';
    $('#checkDims').textContent = '—';
    $('#checkNote').style.display = 'none';
    $('#preflightBox').innerHTML = '';
    $('#qualityDetails').innerHTML = '';
    return;
  }

  const scoreValue = q && q.score != null ? q.score : '—';
  score.innerHTML = esc(scoreValue) + '<span>/100</span>';
  bar.style.width = (q && q.score != null ? Math.max(0, Math.min(100, q.score)) : 0) + '%';
  if (q) {
    copy.innerHTML = '<b>' + esc(q.label) + '</b><br>符合 <b>' + esc(qsum.ok || 0)
      + '</b> 项 · 需修正 <b>' + esc(qsum.warn || 0) + '</b> 项 · 不符合 <b>' + esc(qsum.fail || 0)
      + '</b> 项';
    health.textContent = q.label;
    health.className = 'tag ' + (q.status === 'ok' ? 'ok' : (q.status === 'na' ? 'idle' : 'warn'));
    detailHealth.textContent = q.label;
    detailHealth.className = 'tag ' + (q.status === 'ok' ? 'ok' : (q.status === 'na' ? 'idle' : 'warn'));
    const conclusions = q.conclusion || [];
    checks.innerHTML = conclusions.map((c) => checkLine(c.status, c.name, c.detail, c.label)).join('')
      || '<div class="empty-state small"><b>没有可展示的检查项</b><span>报告结构异常，请重试。</span></div>';
  } else {
    const busy = state.qualityLoading;
    copy.innerHTML = busy
      ? '<b>正在检查图纸并生成总览…</b><br>先读图框与风险项，返回总体预览；逐图框高清图在进入 AI 解析后生成，不调用 AI。'
      : ('<b>检查未完成</b><br>' + esc(state.qualityError || '后端暂未返回检查报告。'));
    health.textContent = busy ? '检查中' : '检查未完成';
    health.className = 'tag warn';
    detailHealth.textContent = busy ? '检查中' : '检查未完成';
    detailHealth.className = 'tag warn';
    checks.innerHTML = '<div class="empty-state small"><b>' + (busy ? '正在检查图纸' : '检查报告不可用')
      + '</b><span>' + (busy ? '检查与总览完成后停在本页，由你决定是否进入 AI 解析。' : esc(state.qualityError || '可重新检查，或直接进入 AI 解析。')) + '</span></div>';
  }

  const product = productRow();
  const node = product ? product.node : null;
  // ★ 2026-11-26（用户实报「下面已经有产品身份了，上面还是空的」）：
  //   体检阶段还没有 BOM 树，但图名/图号已经从图面读到了 —— 后端在
  //   quality.identity.text 里给出可直接显示的文案（含「待核对」判断），
  //   这里只按优先级渲染，不在前端拼字符串。
  const ident = (q && q.identity) || {};
  $('#checkProduct').textContent = (node && (node.name || node.product_name))
    || d.product_name || ident.text || (pending ? '待解析' : '—');
  $('#checkParts').textContent = state.data
    ? ((s.total || 0) + ' 行 · 部件 ' + (s.parts || 0)
      + ' · 外购 ' + (s.buy || 0) + ' · 装配部件 ' + (s.assemblies || 0))
    : '待 AI 解析';
  $('#checkDims').textContent = (node && node.spec) || d.spec || (pending ? '待解析' : '—');
  const note = $('#checkNote');
  note.style.display = '';
  note.className = 'notice blue';
  note.innerHTML = '<div class="notice-ic">i</div><div><b>体检阶段就能补录，解析后不用再逐行改。</b><br>'
    + '名称 / 规格 / 材质 / 数量在「体检明细」里填，保存后②解析优先采用，③BOM 校验只处理 ERP / 单价 / 物料库。'
    + '检查项仍按《CAD绘图标准与规范 20261123_V1.0》逐条判定，只列<b>程序算得出证据</b>的项（线型 / 线宽 / 字高 / 图层 / '
    + '标注端点吸附 / 标注叠标 / 圆弧圆标注 / 剖面填充 / 明细字段）。读不到证据的条款不显示，不占位、不计分。</div>';

  renderTechnicalSummary(state.qualityData);
  renderQualityDetails(q);

  if (!q && !state.qualityLoading && !state.qualityError && state.key) {
    ensureQuality(state.key);
  }
}

function renderTechnicalSummary(pf) {
  const box = $('#preflightBox');
  if (!box) return;
  if (!pf) { box.innerHTML = ''; return; }
  const blockers = pf.blockers || [];
  if (!blockers.length) { box.innerHTML = ''; return; }
  box.innerHTML = '<div class="preflight-result bad">'
    + '<h4>解析条件不满足</h4><ul>'
    + blockers.map((x) => '<li class="blocker">' + esc(x) + '</li>').join('')
    + '</ul></div>';
}

/* ═══════════════════════════════════════════════════════════════
   体检明细 · 人工确认（2026-11-29）
   用户口径：尺寸取不到 / 名称不知道 / 材质不确定要能人工填写；人工确认
   优先级最大；体检完自动弹出来编辑；弹窗里能直接进下一步。
   只走 /api/manual-confirm 的轻量覆盖层，绝不碰 gap_process_all（ERP 写库）。
   ═══════════════════════════════════════════════════════════════ */
const manualConfirmState = { key: '', rows: [], quick: null, global: {}, identity: {}, currentIdentity: {}, savedParts: {}, gapCount: 0, confirmedCount: 0, fieldDefs: [] };

async function loadManualConfirm(key, force) {
  const box = $('#manualConfirmBody');
  if (!box) return;
  if (!key) {
    manualConfirmState.key = '';
    box.innerHTML = '<div class="empty-state small"><b>尚未选择图纸</b><span>上传或选择历史图纸后可填写人工确认。</span></div>';
    return;
  }
  if (!force && manualConfirmState.key === key) { renderManualConfirm(); return; }
  manualConfirmState.key = key;
  box.innerHTML = '<div class="empty-state small"><b>加载中…</b><span>读取本图纸的可确认项。</span></div>';
  try {
    // 体检已经读到的图名 / 图号直接当「明确」送进去，不在第一步重跑 VLM
    const _qid = (state.quality && state.quality.identity) || {};
    const [gaps, saved] = await Promise.all([
      API.manualConfirmGaps(key, { name: _qid.name || '', code: _qid.code || '' },
        (state.pendingUpload && state.pendingUpload.path) || ''),
      API.manualConfirmGet(key)
    ]);
    manualConfirmState.rows = (gaps && gaps.rows) || [];
    manualConfirmState.fieldDefs = (gaps && gaps.fields) || [];
    manualConfirmState.quick = (gaps && gaps.quick) || null;
    manualConfirmState.global = (gaps && gaps.global) || {};
    manualConfirmState.identity = (gaps && gaps.identity) || {};
    manualConfirmState.currentIdentity = (gaps && gaps.current_identity) || {};
    manualConfirmState.savedParts = (saved && saved.parts) || {};
    manualConfirmState.gapCount = Number((gaps && gaps.gap_count) || 0);
    manualConfirmState.confirmedCount = Number((gaps && gaps.confirmed_count) || 0);
    renderManualConfirm();
  } catch (e) {
    box.innerHTML = '<div class="notice red"><div class="notice-ic">!</div><div><b>人工确认项读取失败</b><br>'
      + esc((e && e.message) || e) + '</div></div>';
  }
}

function renderManualConfirm() {
  const box = $('#manualConfirmBody');
  const st = manualConfirmState;
  if (!box) return;
  const g = st.global || {}, id = st.currentIdentity || {}, idm = st.identity || {};
  const stat = $('#manualConfirmStat');
  if (stat) stat.textContent = '待确认 ' + (st.gapCount || 0) + ' 项 · 已确认 ' + (st.confirmedCount || 0)
    + ' 项 · 人工值优先级最高（跨解析复用）';
  const inp = (rid, field, val, ph, cls) => '<input class="mc-input ' + (cls || '') + '"'
    + ' data-mc-rid="' + esc(rid) + '" data-mc-field="' + esc(field) + '"'
    + ' data-mc-original="' + esc(val || '') + '"'
    + ' value="' + esc(val || '') + '" placeholder="' + esc(ph || '') + '" />';

  // ★ 第一步快检结论：明确 / 不明分开，一眼看到；重度校验留到③BOM 校验
  const qk = st.quick || {};
  const brief = (arr) => (arr || []).slice(0, 6).map((x) =>
    esc(x.label) + (x.value ? '：' + esc(String(x.value).slice(0, 22)) : '')).join(' · ') || '—';
  let html = '<div class="mc-quick">'
    + '<div class="mc-quick-summary">' + esc(qk.summary || '快检结论加载中…') + '</div>'
    + '<div class="mc-quick-cols">'
    + '<div class="mc-quick-clear"><b>✓ 明确 ' + (qk.clear_count || 0) + ' 项</b>'
    + '<span>' + brief(qk.clear) + '</span></div>'
    + '<div class="mc-quick-unknown"><b>! 不明 ' + (qk.unknown_count || 0) + ' 项</b>'
    + '<span>' + brief(qk.unknown) + '</span></div>'
    + '</div><div class="mc-quick-stage">' + esc(qk.stage || '') + '</div></div>';

  html += '<div class="mc-scope">'
    + '<div class="mc-scope-title">全局默认 <em>同 part_no 跨图纸复用</em></div>'
    + '<div class="mc-grid">'
    + '<label>默认产品名' + inp('__global', 'product_name', g.product_name, '留空=不改') + '</label>'
    + '<label>默认材质' + inp('__global', 'material', g.material, '留空=不改') + '</label>'
    + '</div></div>'
    + '<div class="mc-scope">'
    + '<div class="mc-scope-title">本图纸身份 <em>体检读到的图名 / 图号可人工纠正</em></div>'
    + '<div class="mc-grid">'
    + '<label>图名 / 产品名' + inp('__identity', 'name', idm.name || id.name, '留空=不改') + '</label>'
    + '<label>图号' + inp('__identity', 'code', idm.code || id.code, '留空=不改') + '</label>'
    + '</div></div>';

  const defs = (st.fieldDefs && st.fieldDefs.length) ? st.fieldDefs
    : [{ key: 'name', label: '名称' }, { key: 'spec', label: '规格 / 尺寸' },
       { key: 'material', label: '材质' }, { key: 'qty', label: '数量' }];
  const colStyle = '--mc-cols:' + defs.length + ';';
  if (!st.rows.length) {
    html += '<div class="empty-state small"><b>还没读到部件缺口</b>'
      + '<span>本图纸尚无解析记录；上面字段仍可先填，后续解析会优先采用。</span></div>';
  } else {
    html += '<div class="mc-table-head" style="' + colStyle + '"><span>部件</span>'
      + defs.map((d) => '<span>' + esc(d.label) + '</span>').join('') + '</div>';
    html += st.rows.map((r) => {
      const flds = {};
      (r.fields || []).forEach((f) => { flds[f.field] = f; });
      const cell = (field, label) => {
        const f = flds[field];
        if (!f) {
          // 已知值（如名称）后端不列入缺口字段，表格仍需展示，不能只显示「—」。
          const known = String(r[field] == null ? '' : r[field]).trim();
          return known ? '<span class="mc-value">' + esc(known) + '</span>' : '<span class="mc-dash">—</span>';
        }
        const val = f.manual || (f.gap ? '' : f.current);
        const cls = f.confirmed ? 'mc-ok' : (f.gap ? 'mc-missing' : '');
        return inp(r.rid, field, val, f.gap ? ('缺' + (label || f.label) + '，请填写') : f.current, cls);
      };
      const partLabel = r.source === 'preflight'
        ? '体检候选'
        : (r.part_no || (r.name || '未命名部件').slice(0, 10));
      return '<div class="mc-row" style="' + colStyle + '">'
        + '<span class="mc-part" title="' + esc(r.part_no || r.name || r.rid) + '">'
        + esc(partLabel) + '</span>'
        + defs.map((d) => cell(d.key, d.label)).join('')
        + '</div>';
    }).join('');
  }
  box.innerHTML = html;
}

async function saveManualConfirm() {
  const key = state.key || manualConfirmState.key;
  if (!key) { toast('请先上传或选择图纸'); return; }
  const parts = {}, identity = {}, global = {};
  let changed = 0;
  $$('#manualConfirmBody input[data-mc-rid]').forEach((el) => {
    const v = String(el.value || '').trim();
    const original = String(el.dataset.mcOriginal || '');
    // ★ 2026-11-30（用户实报「人工确认跟后面的解析不匹配」）：
    //   输入框预填的是当前记录值；用户没改的行绝不能写成人工值，否则会把
    //   旧解析结果整份冻结，后续解析越改越不对。只有相对预填值发生变化才提交。
    if (v === original) return;
    const rid = el.dataset.mcRid, f = el.dataset.mcField;
    if (!rid || !f) return;
    changed++;
    if (rid === '__global') global[f] = v;
    else if (rid === '__identity') identity[f] = v;
    else { (parts[rid] || (parts[rid] = {}))[f] = v; }
  });
  if (!changed) { toast('没有修改任何人工确认值'); return; }
  try {
    await API.manualConfirmSave({ key: key, parts: parts, identity: identity, global: global });
    toast('已保存 ' + changed + ' 项人工确认；后续解析优先采用');
    manualConfirmState.key = '';
    await loadManualConfirm(key, true);
  } catch (e) {
    toast('保存失败：' + ((e && e.message) || e), true);
  }
}

function renderQualityDetails(q) {
  const box = $('#qualityDetails');
  if (!box) return;
  const groups = (q && q.groups) || [];
  if (!groups.length) {
    box.innerHTML = '<div class="empty-state small"><b>没有分项检查数据</b><span>后端只返回了总分，分项数据暂不可用。</span></div>';
    return;
  }
  const tone = (st) => st === 'ok' ? 'ok' : (st === 'warn' ? 'warn' : (st === 'fail' ? 'fail' : 'na'));
  const stdText = q && q.standard
    ? (' · ' + q.standard.rule_count + ' 条标准 / 已挂接 ' + q.standard.attached_count + ' 条')
    : '';
  box.innerHTML = '<div class="qd-title">分项检查 <span>后端逐项判定 · 共 '
    + groups.reduce((n, g) => n + ((g.items || []).length), 0) + ' 项' + esc(stdText) + '</span></div>'
    + groups.map((g) => {
      const items = g.items || [];
      return '<details class="qd-group" open><summary>'
        + '<b>' + esc(g.name || g.key || '检查') + '</b>'
        + '<span class="qd-score">' + esc(g.score != null ? g.score : '—') + ' 分</span>'
        + '<span class="tag ' + tone(g.status) + '">' + esc(g.label || g.status || '—') + '</span>'
        + '<em>' + items.length + ' 项 · 权重 ' + esc(g.weight != null ? g.weight : '—')
        + (g.sub ? ' · ' + esc(g.sub) : '') + '</em>'
        + '</summary><div class="qd-table">' + items.map((it) => {
          const st = it.status || 'na';
          const value = it.value != null && String(it.value).trim() !== '' ? String(it.value) : '—';
          const clue = it.advice || it.detail || it.note || '';
          const more = (it.detail && it.detail !== clue) ? it.detail : '';
          const src = [
            it.clause ? ('§' + it.clause) : '',
            (it.source && !String(it.source).startsWith('标准 §')) ? it.source : ''
          ].filter(Boolean).join(' · ') || '—';
          return '<div class="qd-row ' + tone(st) + '">'
            + '<span class="qd-name">' + esc(it.name || '—') + '</span>'
            + '<span class="qd-value">' + esc(value) + '</span>'
            + '<span class="qd-tag">' + esc(it.label || st) + '</span>'
            + '<span class="qd-clue">' + esc(clue)
            + (more ? '<i class="qd-detail">' + esc(more) + '</i>' : '') + '</span>'
            + '<span class="qd-source">' + esc(src) + '</span>'
            + '</div>';
        }).join('') + '</div></details>';
    }).join('');
}

function checkLine(tone, title, detail, tag) {
  const isWarn = tone === 'warn';
  const isFail = tone === 'fail';
  const isNa = tone === 'na';
  const cls = isFail ? 'warn fail' : (isWarn || isNa ? 'warn' : '');
  const icon = isFail ? '✕' : (isWarn || isNa ? '!' : '✓');
  return '<div class="check-line"><div class="check-icon ' + cls + '">' + icon + '</div>'
    + '<div class="check-copy"><b>' + esc(title) + '</b><span>' + esc(detail) + '</span></div>'
    + (tag ? '<span class="check-tag">' + esc(tag) + '</span>' : '') + '</div>';
}

function findHistory(key) {
  return state.history.find((r) => historyName(r) === key) || {};
}

/* ③ 右侧图纸栏 / 图纸大图：只渲染后端 images；上一张/下一张按后端页序 */
function drawingImages() {
  if (state.step === 1) return step1Images();
  return (state.data && state.data.images) || [];
}
/* images_info 与 images 同序（后端一次生成），图号的唯一映射在这里。 */
function drawingImageInfos() {
  if (state.step !== 1) {
    const infos = (state.data && state.data.images_info) || [];
    return (state.data && state.data.images || []).map((url, i) => ({
      url: url,
      no: String((infos[i] || {}).no || '').trim(),
      name: String((infos[i] || {}).name || '').trim()
    }));
  }
  return step1Images().map((url) => ({ url: url, no: '', name: '' }));
}
function drawingIndexByNo(no) {
  const key = String(no || '').trim().toUpperCase();
  if (!key) return -1;
  return drawingImageInfos().findIndex((x) => x.no.toUpperCase() === key);
}
function clampDrawingIdx() {
  const imgs = drawingImages();
  if (!imgs.length) { state.drawIdx = 0; return 0; }
  state.drawIdx = Math.max(0, Math.min(imgs.length - 1, Number(state.drawIdx) || 0));
  return state.drawIdx;
}
function renderDrawingRail() {
  const rail = $('#bomDrawingRail');
  if (!rail) return;
  const imgs = drawingImages();
  const visible = state.step === 3 && !!state.data;
  rail.classList.toggle('off', !visible);
  if (!visible) return;
  const idx = clampDrawingIdx();
  const thumb = $('#railThumb');
  if (thumb) {
    thumb.style.display = imgs.length ? '' : 'none';
    thumb.src = imgs[idx] || '';
  }
}
function syncDrawingDrawer() {
  const imgs = drawingImages();
  const idx = clampDrawingIdx();
  $('#drawerImg').src = imgs[idx] || '';
  $('#drawerIdx').textContent = (imgs.length ? (idx + 1) : 0) + ' / ' + imgs.length;
  $('#drawerFileName').textContent = state.key || '—';
}
// ★ 2026-11-26（用户：「没法收缩页面」「图片没有自适应，看不到整体」）
//   ① drawerSetFit：整图适配（等比缩到可视框内，永远看得到全图）↔ 1:1 原始像素（可滚动看细节）；
//   ② initDrawerResize：给图纸面板加左侧拖拽手柄（双击恢复默认宽度），复用总装浮窗同一套 pointer 逻辑。
function drawerSetFit(fit) {
  const img = $('#drawerImg');
  const btn = $('#drawerReset');
  if (!img) return;
  img.style.width = 'auto';
  img.style.maxWidth = fit ? '100%' : 'none';
  img.style.maxHeight = fit ? '100%' : 'none';
  if (btn) btn.textContent = fit ? '1:1 原始尺寸' : '适配全图';
  state.drawerFit = !!fit;
}
function initDrawerResize() {
  const el = $('#drawingDrawer');
  const grip = $('#drawerGrip');
  if (!el || !grip) return;
  let dragging = false, startX = 0, startW = 0, pid = 0;
  grip.addEventListener('pointerdown', (e) => {
    if (e.button != null && e.button !== 0) return;
    dragging = true;
    startX = e.clientX;
    startW = el.getBoundingClientRect().width;
    pid = e.pointerId;
    try { grip.setPointerCapture(pid); } catch (err) { /* 老浏览器忽略 */ }
    e.preventDefault();
  });
  grip.addEventListener('pointermove', (e) => {
    if (!dragging) return;
    const maxW = Math.max(420, window.innerWidth - 30);
    const w = Math.max(420, Math.min(maxW, startW + (startX - e.clientX)));
    el.style.width = w + 'px';
  });
  const stop = () => {
    if (!dragging) return;
    dragging = false;
    if (pid && grip.releasePointerCapture) {
      try { grip.releasePointerCapture(pid); } catch (err) { /* 忽略 */ }
    }
    pid = 0;
  };
  grip.addEventListener('pointerup', stop);
  grip.addEventListener('pointercancel', stop);
  grip.addEventListener('dblclick', () => {
    el.style.width = '';
    toast('面板宽度已恢复默认');
  });
}
function openDrawingDrawer(idx) {
  if (!drawingImages().length) { toast('当前记录没有图纸预览'); return; }
  // 点击事件会传 Event 进来，只接受数字下标。
  if (typeof idx === 'number' && idx >= 0 && idx < drawingImages().length) state.drawIdx = idx;
  syncDrawingDrawer();
  drawerSetFit(true);            // 每次打开先给整图视角，需要看细节再点「1:1」
  $('#drawingDrawer').classList.add('show');
}
function jumpToDrawing(no) {
  const key = String(no || '').trim();
  const idx = drawingIndexByNo(key);
  if (idx < 0) {
    toast(key ? ('图号 ' + key + ' 没有对应图框') : '这一行还没有图号');
    return;
  }
  openDrawingDrawer(idx);
}
function closeDrawingDrawer() { $('#drawingDrawer').classList.remove('show'); }
function shiftDrawing(delta) {
  const imgs = drawingImages();
  if (!imgs.length) { toast('当前记录没有图纸预览'); return; }
  const next = clampDrawingIdx() + delta;
  if (next < 0 || next >= imgs.length) {
    toast(imgs.length > 1 ? '已经到图纸边界' : '当前只有 1 张图纸');
    return;
  }
  state.drawIdx = next;
  renderDrawingRail();
  syncDrawingDrawer();
  if (state.step === 1) syncStep1Preview();
}

/* ③ 总装示意图 / 交互三维 / 部件板：后端 /api/assembly/history + 按需生成
   ★ 2026-11-25 用户实报「解析过程没有产生 3D、浮窗看不到数据」：
     解析收尾生成的 iso 会被 force 重解析清掉 / 服务重启打断，浮窗就成了空壳。
     现在浮窗自己补：打开无产物 → 自动提交当前页签；切页签缺图 → 自动补该视角；
     页面顶部「生成当前页」可手动强制重建；进度/阶段全部来自后端 /api/assembly/status。 */
const ASM_VIEW_LABEL = { iso: '轴测示意图', explode: '爆炸示意图', threeview: '三视图', interactive: '交互三维', parts: '部件板' };
const ASM_GEN_VIEWS = ['iso', 'explode', 'threeview'];
const ASM_W_KEY = 'asmDrawerWidth';
const asm3d = { src: '' };

function asmLatest(view) {
  const rows = (state.asm.list || []).filter((r) => r && r.view === view && r.png);
  return rows.length ? rows[0] : null;
}
function asmPreviewRecord() {
  return (state.asm.list || []).find((r) => r && r.preview) || null;
}
function asmPartsRecord() {
  return (state.asm.list || []).find((r) => r && Array.isArray(r.parts) && r.parts.length) || null;
}
/* 交互三维 / 部件板都吃 iso 那一份产物（preview / parts 在 _result 里带出） */
function asmBaseView(view) {
  return (view === 'interactive' || view === 'parts') ? 'iso' : view;
}
function asmGenFor(base) {
  const g = state.asm.gen && state.asm.gen[base];
  return (g && g.key === state.key) ? g : null;
}
function asmGenActive(view) {
  return !!asmGenFor(asmBaseView(view));
}
function asmAnyGen() {
  return !!(state.asm.gen && Object.keys(state.asm.gen).length);
}
function asmPendingFor(base) {
  const p = state.asm.pending;
  return (p && p.key === state.key && asmBaseView(p.view) === base) ? p : null;
}
function asmBustUrl(url, stamp) {
  if (!url) return '';
  const sep = url.indexOf('?') < 0 ? '?' : '&';
  return url + sep + 'v=' + encodeURIComponent(stamp || Date.now());
}
function asmPreviewUrl(rec) {
  if (!rec || !rec.preview) return '';
  // 每次进入交互三维都换 URL，避免 iframe 拿到浏览器缓存的旧 GLB/HTML。
  return asmBustUrl(rec.preview, Date.now());
}
function asmShowPreview(rec) {
  const frame = $('#asm3dFrame');
  if (!frame || !rec || !rec.preview) return false;
  const url = asmPreviewUrl(rec);
  asm3d.src = url;
  frame.src = url;
  return true;
}
function renderAsmProgress() {
  const box = $('#asmProgress');
  if (!box) return;
  const view = state.asm.view;
  const base = asmBaseView(view);
  const g = asmGenFor(base);
  if (!g) {
    const pend = asmPendingFor(base);
    if (pend) {
      box.hidden = false;
      const bar = $('#asmProgressBar');
      if (bar) bar.style.width = '2%';
      const txt = $('#asmProgressText');
      if (txt) txt.textContent = '已排队 · 等待当前示意图生成结束';
      return;
    }
    box.hidden = true;
    return;
  }
  box.hidden = false;
  const pct = (typeof g.pct === 'number' && g.pct > 0) ? Math.max(1, Math.min(100, Math.round(g.pct))) : 1;
  const bar = $('#asmProgressBar');
  if (bar) bar.style.width = pct + '%';
  const txt = $('#asmProgressText');
  if (txt) txt.textContent = (g.stage || '生成中') + ' · ' + pct + '%' + (g.force ? ' · 强制重建' : '');
}
function renderAsmBusy() {
  $$('#asmDrawer .asm-tab').forEach((b) => {
    const base = asmBaseView(b.dataset.asmView);
    b.classList.toggle('gen', !!asmGenFor(base));
  });
  const btn = $('#asmGen');
  if (btn) {
    const view = state.asm.view;
    const base = asmBaseView(view);
    const can = ASM_GEN_VIEWS.indexOf(base) >= 0;
    const g = asmGenFor(base);
    const pend = asmPendingFor(base);
    btn.disabled = !can || !!g || !!pend;
    btn.textContent = !can ? '当前页无需生成' : (g ? '生成中…' : (pend ? '已排队' : (asmLatest(base) ? '重新生成当前页' : '生成当前页')));
  }
  renderAsmProgress();
}
function renderAsm() {
  const drawer = $('#asmDrawer');
  if (!drawer) return;
  const view = state.asm.view;
  const base = asmBaseView(view);
  const gen = asmGenFor(base);
  $('#asmFileName').textContent = state.key || '—';
  $$('#asmDrawer .asm-tab').forEach((b) => b.classList.toggle('on', b.dataset.asmView === view));
  const stageImg = $('#asmImg');
  const empty = $('#asmEmpty');
  const three = $('#asm3d');
  const parts = $('#asmParts');
  three.style.display = 'none';
  parts.style.display = 'none';
  stageImg.style.display = 'none';
  empty.style.display = 'none';
  empty.classList.toggle('gen', !!gen);
  if (gen) {
    empty.style.display = '';
    empty.innerHTML = '正在生成' + esc(ASM_VIEW_LABEL[base] || '示意图') + '…<br>'
      + esc(gen.stage || '准备中') + '<br>'
      + '<span style="font-size:10px;color:#94a3b8">首次生成 20～40 秒；同一份 BOM 的其它视角会复用布局</span>';
  } else if (view === 'parts') {
    const rec = asmPartsRecord();
    if (!rec) { empty.style.display = ''; empty.innerHTML = '该记录暂无部件板数据<br>点上方「生成当前页」按当前 BOM 生成'; }
    else {
      parts.style.display = 'block';
      const rows = rec.parts.map((p) => '<tr><td>' + esc(p.name || '—') + '</td><td>' + esc(p.spec || '—')
        + '</td><td>' + esc(p.material || '—') + '</td><td>' + esc(p.group || '—') + '</td><td class="num">'
        + esc(p.qty == null ? '—' : p.qty) + '</td></tr>').join('');
      parts.innerHTML = '<div class="asm-parts-title">部件板 <span>' + (rec.parts_rows || rec.parts.length) + ' 行 · ' + (rec.pieces_n || rec.parts_n || rec.parts.length) + ' 件 · 后端 /api/assembly/history</span></div>'
        + '<table class="asm-parts-table"><thead><tr><th>名称</th><th>规格</th><th>材质</th><th>分组</th><th class="num">数量</th></tr></thead><tbody>'
        + rows + '</tbody></table>';
    }
  } else if (view === 'interactive') {
    const rec = asmPreviewRecord() || asmLatest('iso');
    if (!rec || !rec.preview) {
      empty.style.display = '';
      empty.innerHTML = '该记录暂无旧版 3D 建模预览页<br>点上方「生成当前页」按当前 BOM 生成轴测三维';
    } else {
      three.style.display = 'flex';
      asmShowPreview(rec);
    }
  } else {
    const rec = asmLatest(view);
    if (!rec) {
      empty.style.display = '';
      empty.innerHTML = '该记录暂无可用的' + esc(ASM_VIEW_LABEL[view] || '示意图') + '<br>点上方「生成当前页」按当前 BOM 生成';
    } else {
      stageImg.style.display = 'block';
      // ★ 2026-11-25：同一文件名重建后 URL 不变，浏览器会拿旧 PNG；按 ts 加缓存戳。
      stageImg.src = asmBustUrl(rec.png, rec.ts || rec.created);
    }
  }
  const rec = asmLatest(view === 'interactive' ? 'iso' : view) || asmPartsRecord();
  $('#asmFoot').textContent = rec
    ? ('实际产物：PNG / STEP / STL / GLB / 旧版 3D 预览 · ' + (rec.created || '后端已生成') + ' · ' + (rec.view || '') + (rec.parts_n ? ' · ' + rec.parts_n + ' 件' : ''))
    : (gen ? '实际产物：生成中 · 后端 ' + (gen.stage || '准备中') : '实际产物：PNG / STEP / STL / GLB / 旧版 3D 预览 · 当前后端暂无产物 · 可点上方「生成当前页」');
  renderAsmBusy();
}
async function loadAsm(force) {
  if (!state.key) return;
  if (!force && state.asm.key === state.key && state.asm.list.length) return;
  state.asm.key = state.key;
  if (state.asm.pending && state.asm.pending.key !== state.key) state.asm.pending = null;
  state.asm.loading = true;
  try {
    const r = await API.assemblyHistory(state.key);
    state.asm.list = Array.isArray(r) ? r : (r && r.rows) || [];
  } catch (e) {
    // ★ 2026-11-25 用户实报「总装示意图读取失败：Failed to fetch」：
    //   服务重启 / 网络瞬时抖动时自动重试一次，不再一次失败就空成「暂无示意图」。
    try {
      await new Promise((res) => setTimeout(res, 800));
      const r2 = await API.assemblyHistory(state.key);
      state.asm.list = Array.isArray(r2) ? r2 : (r2 && r2.rows) || [];
    } catch (e2) {
      state.asm.list = [];
      toast('总装示意图读取失败：' + e2.message);
    }
  } finally {
    state.asm.loading = false;
    renderAsm();
  }
}
async function asmGenerate(view, force, silent) {
  if (!state.data || !state.key) { toast('请先选择图纸或历史记录'); return null; }
  view = view || state.asm.view;
  const base = asmBaseView(view);
  if (ASM_GEN_VIEWS.indexOf(base) < 0) { toast('当前页签不需要单独生成'); return null; }
  if (state.asm.gen[base]) {
    toast(state.asm.gen[base].key === state.key
      ? ASM_VIEW_LABEL[base] + ' 正在生成，请稍候'
      : '上一张示意图仍在生成，请稍候再试');
    return null;
  }
  if (asmAnyGen()) {
    // ★ 2026-11-25 用户实报「点生成当前页没生效」：iso 自动补图还在跑时点三视图，
    //   旧逻辑只 toast 一句「另一张正在生成」就丢弃请求，任务结束后三视图仍是空的。
    //   这里把当前页请求排队，等正在跑的任务结束自动接着生成。
    state.asm.pending = { view: view, force: !!force, key: state.key };
    if (!silent) toast('已排队：' + ASM_VIEW_LABEL[base] + ' 会在当前示意图生成结束后自动开始');
    renderAsm();
    return null;
  }
  const genKey = state.key;
  const g = state.asm.gen[base] = { pct: 0, stage: '提交任务', force: !!force, key: genKey };
  renderAsm();
  try {
    const r = await API.assemblyBuild({ key: genKey, view: base, ai: false, force: !!force });
    if (!r || !r.task_id) throw new Error((r && (r.detail || r.msg || r.error)) || '后端未返回 task_id');
    g.stage = '已提交';
    renderAsmBusy();
    const t0 = Date.now();
    const res = await new Promise((resolve, reject) => {
      const timer = setInterval(async () => {
        if (Date.now() - t0 > 600000) { clearInterval(timer); reject(new Error('生成超时（10 分钟）')); return; }
        try {
          const s = await API.assemblyStatus(r.task_id);
          if (typeof s.pct === 'number' && s.pct > 0) g.pct = s.pct;
          if (s.stage) g.stage = s.stage;
          renderAsmBusy();
          if (s.running) return;
          clearInterval(timer);
          if (s.error === '__CANCELLED__') { reject(new Error('已取消')); return; }
          if (s.error) { reject(new Error(s.error)); return; }
          if (s.result && s.result.ok) { resolve(s.result); return; }
          reject(new Error((s.result && s.result.reason) || '任务结束但没有产物'));
        } catch (e) { clearInterval(timer); reject(e); }
      }, 900);
    });
    if (state.key !== genKey) return null;   // 生成途中切了记录：结果不写进当前浮窗
    await loadAsm(true);
    toast('✅ ' + ASM_VIEW_LABEL[base] + ' 已生成' + (res && res.parts_n ? '（' + res.parts_n + ' 件）' : ''));
    return res;
  } catch (e) {
    const msg = String((e && e.message) || e);
    toast('❌ ' + ASM_VIEW_LABEL[base] + ' 生成失败：' + msg);
    if (state.key === genKey) {
      const empty = $('#asmEmpty');
      if (empty) {
        empty.style.display = '';
        empty.innerHTML = '❌ ' + esc(ASM_VIEW_LABEL[base] || '示意图') + ' 生成失败<br>'
          + '<span style="font-size:10px;color:#b91c1c;max-width:92%;display:inline-block;white-space:normal">' + esc(msg) + '</span><br>'
          + '可点上方「生成当前页」重试';
      }
    }
    return null;
  } finally {
    if (state.asm.gen[base] === g) delete state.asm.gen[base];
    // 排队页签：当前任务收尾后，如果用户还停在这个页签，自动接着生成。
    // force=true（用户点的是「重新生成当前页」）即使已有旧图也要执行，不能因为 asmLatest 有记录就丢掉。
    const pend = state.asm.pending;
    if (pend && pend.key === state.key) {
      state.asm.pending = null;
      const pbase = asmBaseView(pend.view);
      const sameView = asmBaseView(state.asm.view) === pbase;
      const shouldRun = sameView && (!!pend.force || !asmLatest(pbase));
      renderAsm();
      if (shouldRun) {
        setTimeout(() => {
          if (state.key === pend.key && !asmAnyGen()
              && (!!pend.force || !asmLatest(pbase))) {
            asmGenerate(pend.view, !!pend.force, true);
          }
        }, 0);
      }
    } else {
      renderAsm();
    }
  }
}
function openAsmDrawer() {
  if (!state.data) { toast('请先选择图纸或历史记录'); return; }
  if (state.asm.key !== state.key) {   // 换记录：先清旧视角缓存，避免闪一眼上一条的图
    state.asm.list = [];
  }
  $('#asmDrawer').classList.add('show');
  $('#asmFileName').textContent = state.key || '—';
  renderAsm();
  loadAsm(false).then(() => {
    if (!state.data || !state.key) return;
    const view = state.asm.view;
    const base = asmBaseView(view);
    if (!asmLatest(base) && !asmGenFor(base)) asmGenerate(view, false, true);
  });
}
function closeAsmDrawer() { $('#asmDrawer').classList.remove('show'); }
function setAsmView(view) {
  state.asm.view = view;
  renderAsm();
  if (state.asm.loading || !state.data || !state.key) return;
  const base = asmBaseView(view);
  if (!asmLatest(base) && !asmGenFor(base)) asmGenerate(view, false, true);
}

/* 浮窗宽度：左边缘竖向把手左右拖动（原型 .drawer-grip 口径），双击复位，本地记忆。 */
function asmClampWidth(w) {
  const vw = window.innerWidth || 1280;
  const max = Math.max(520, vw - 48);
  return Math.max(460, Math.min(w, max));
}
function asmApplyWidth(w) {
  const el = $('#asmDrawer');
  if (!el) return;
  if (!w) { el.style.width = ''; return; }
  el.style.width = asmClampWidth(w) + 'px';
}
function initAsmResize() {
  const el = $('#asmDrawer');
  const grip = $('#asmGrip');
  if (!el || !grip) return;
  let saved = 0;
  try { saved = Number(localStorage.getItem(ASM_W_KEY) || 0); } catch (e) { saved = 0; }
  if (saved && window.innerWidth > 1200) asmApplyWidth(saved);
  let dragging = false, startX = 0, startW = 0, pid = 0;
  grip.addEventListener('pointerdown', (e) => {
    if (e.button != null && e.button !== 0) return;
    dragging = true; startX = e.clientX; startW = el.getBoundingClientRect().width; pid = e.pointerId;
    try { grip.setPointerCapture(pid); } catch (err) { /* 老浏览器忽略 */ }
    document.body.classList.add('asm-resizing');
    e.preventDefault();
  });
  grip.addEventListener('pointermove', (e) => {
    if (!dragging) return;
    asmApplyWidth(startW + (startX - e.clientX));
  });
  const stop = (e) => {
    if (!dragging) return;
    dragging = false;
    document.body.classList.remove('asm-resizing');
    try { localStorage.setItem(ASM_W_KEY, String(Math.round(el.getBoundingClientRect().width))); } catch (err) { /* 忽略 */ }
    if (pid && grip.releasePointerCapture) { try { grip.releasePointerCapture(pid); } catch (err) { /* 忽略 */ } }
    pid = 0;
    if (e && e.type === 'pointercancel') renderAsm();
  };
  grip.addEventListener('pointerup', stop);
  grip.addEventListener('pointercancel', stop);
  grip.addEventListener('dblclick', () => {
    try { localStorage.removeItem(ASM_W_KEY); } catch (e) { /* 忽略 */ }
    el.style.width = '';
    toast('浮窗宽度已恢复默认');
  });
  window.addEventListener('resize', () => {
    if (!el.style.width) return;
    if (window.innerWidth <= 1200) { el.style.width = ''; return; }
    asmApplyWidth(el.getBoundingClientRect().width);
  });
}

/* --------------------------------------------------------------------------
   1) 上传 / 体检 / 解析（一次操作）
   -------------------------------------------------------------------------- */
function renderUploadModels(active) {
  const sel = $('#uploadModel');
  if (!sel) return;
  if (!UPLOAD_MODELS.length) {
    sel.innerHTML = '<option value="">（未配置模型，使用后端默认）</option>';
    sel.disabled = true;
    $('#uploadModelHint').textContent = '还没有模型配置；可到「基础数据 → 模型」新增。';
    return;
  }
  sel.disabled = false;
  sel.innerHTML = UPLOAD_MODELS.map((x) => '<option value="' + esc(x.id) + '">'
    + (x.is_default ? '★ ' : '') + esc(x.name || ('模型 ' + x.id))
    + ' · ' + esc(x.model || '') + '</option>').join('');
  const cur = UPLOAD_MODELS.find((x) => String(x.model) === String(active || ''))
    || UPLOAD_MODELS.find((x) => x.is_default) || UPLOAD_MODELS[0];
  sel.value = String(cur.id);
  // 2026-11-30：下拉宽度已放开；再挂完整标题，窄屏/悬浮时也能看到全名。
  sel.title = (cur.is_default ? '★ ' : '') + (cur.name || '') + ' · ' + (cur.model || '');
  $('#uploadModelHint').textContent = '当前生效：' + (cur.model || cur.name || '');
}

function renderSkillChips(box, items, kind, selected) {
  if (!box) return;
  const isExpert = kind === 'expert';
  const sel = isExpert ? selected : [selected];
  const defaultOn = isExpert ? !sel.length : !String(selected || '');
  const defaultChip = '<button type="button" class="skill-chip default' + (defaultOn ? ' on' : '') + '" data-id="">'
    + '<span>' + (isExpert ? '系统默认' : '不指定') + '</span>' + (defaultOn ? '<i>✓</i>' : '') + '</button>';
  box.innerHTML = defaultChip + items.map((x) => {
    const id = String(x.id || '');
    const on = sel.indexOf(id) >= 0;
    const label = ((x.avatar ? x.avatar + ' ' : '') + (x.name || id)).trim();
    return '<button type="button" class="skill-chip' + (on ? ' on' : '') + '" data-id="' + esc(id) + '" title="' + esc(label) + '">'
      + '<span>' + esc(label) + '</span>' + (on ? '<i>✓</i>' : '') + '</button>';
  }).join('');
  box.onclick = (e) => {
    const chip = e.target.closest('.skill-chip');
    if (!chip || !box.contains(chip)) return;
    const id = chip.getAttribute('data-id') || '';
    if (isExpert) {
      if (!id) {
        UPLOAD_SELECTED_EXPERTS = [];
      } else {
        const at = UPLOAD_SELECTED_EXPERTS.indexOf(id);
        if (at >= 0) UPLOAD_SELECTED_EXPERTS.splice(at, 1);
        else UPLOAD_SELECTED_EXPERTS.push(id);
      }
    } else {
      UPLOAD_SELECTED_STRATEGY = (!id || UPLOAD_SELECTED_STRATEGY === id) ? '' : id;
    }
    renderUploadSkills();
  };
}

function renderUploadAuto() {
  const box = $('#uploadExpertAuto');
  if (!box) return;
  const m = UPLOAD_MATCH;
  if (!m) {
    box.innerHTML = '<span class="upload-hint">选择文件后，按「设置 → 解析规则 → 专家匹配规则」自动匹配</span>';
    return;
  }
  const experts = m.experts || (m.expert_ids || []).map((id) => ({ id: id, name: id, avatar: '' }));
  box.innerHTML = experts.map((x) => {
    const label = ((x.avatar ? x.avatar + ' ' : '') + (x.name || x.id)).trim();
    return '<span class="skill-chip on" title="' + esc(m.rule_name || m.rule_id || '') + '">'
      + '<span>' + esc(label) + '</span><i>✓</i></span>';
  }).join('') || '<span class="upload-hint">本次没有匹配到专家</span>';
  const reason = (m.reason || '') + (m.rule_id ? ' · 规则 ' + m.rule_id : '')
    + (m.added && m.added.length ? ' · 自动补配套 ' + m.added.length + ' 位' : '');
  const hint = $('#uploadExpertHint');
  if (hint) hint.textContent = reason || '由后端按专家匹配规则自动选择';
}

async function refreshUploadAuto() {
  const file = state.uploadFile;
  if (!file) { UPLOAD_MATCH = null; renderUploadAuto(); return; }
  const seq = ++UPLOAD_MATCH_SEQ;
  const mode = resolveMode(file.name, $('#uploadMode') ? $('#uploadMode').value : 'auto');
  try {
    const m = await API.skillsMatch({ filename: file.name, mode: mode });
    if (seq !== UPLOAD_MATCH_SEQ) return;
    UPLOAD_MATCH = m || null;
    renderUploadAuto();
  } catch (e) {
    if (seq !== UPLOAD_MATCH_SEQ) return;
    UPLOAD_MATCH = null;
    const hint = $('#uploadExpertHint');
    if (hint) hint.textContent = '匹配预览失败；解析时后端仍会按规则自动选专家';
  }
}

function renderUploadSkills() {
  const strategyBox = $('#uploadStrategyChips');
  if (!strategyBox) return;
  const parseSkills = UPLOAD_SKILLS.filter((x) => x.applies === 'parse');
  const strategies = parseSkills.filter((x) => x.role === 'strategy');
  const validStrategies = new Set(strategies.map((x) => String(x.id || '')));
  if (!validStrategies.has(UPLOAD_SELECTED_STRATEGY)) UPLOAD_SELECTED_STRATEGY = '';
  renderSkillChips(strategyBox, strategies, 'strategy', UPLOAD_SELECTED_STRATEGY);
  $('#uploadStrategyHint').textContent = strategies.length
    ? ('单选 · 共 ' + strategies.length + ' 个策略；不指定 = 系统默认')
    : '暂无可用的解析策略';
  renderUploadAuto();
}

async function loadUploadOptions() {
  const modelSel = $('#uploadModel');
  const strategyBox = $('#uploadStrategyChips');
  if (!modelSel || !strategyBox) return;
  if (UPLOAD_LOADING) return UPLOAD_LOADING;
  modelSel.innerHTML = '<option value="">加载模型…</option>';
  strategyBox.innerHTML = '<div class="upload-hint">加载策略…</div>';
  UPLOAD_LOADING = (async () => {
    const [modelsRes, skillsRes] = await Promise.allSettled([API.vlmModels(), API.skills()]);
    if (modelsRes.status === 'fulfilled') {
      const r = modelsRes.value || {};
      UPLOAD_MODELS = r.items || [];
      UPLOAD_ACTIVE_MODEL = r.active_model || '';
      renderUploadModels(UPLOAD_ACTIVE_MODEL);
    } else {
      UPLOAD_MODELS = [];
      renderUploadModels('');
      $('#uploadModelHint').textContent = '模型读取失败：' + (modelsRes.reason && modelsRes.reason.message || '');
    }
    if (skillsRes.status === 'fulfilled') {
      UPLOAD_SKILLS = (skillsRes.value && skillsRes.value.skills) || [];
      // 解析模式 / 默认专家 / 解析策略已从上传面板隐藏：本面板不再继承手工选择，
      // 统一由后端按文件类型和专家匹配规则自动处理，避免隐藏控件继续生效。
      UPLOAD_SELECTED_EXPERTS = [];
      UPLOAD_SELECTED_STRATEGY = '';
      renderUploadSkills();
    } else {
      UPLOAD_SKILLS = [];
      renderUploadSkills();
      $('#uploadStrategyHint').textContent = '技能读取失败：' + (skillsRes.reason && skillsRes.reason.message || '');
    }
  })().finally(() => { UPLOAD_LOADING = null; });
  return UPLOAD_LOADING;
}

function uploadSkillPayload() {
  const strategy = UPLOAD_SELECTED_STRATEGY;
  // 专家不从前端提交：空 skills = 让后端按专家匹配规则自动选。
  return { skill: strategy || '', skills: strategy ? [strategy] : [] };
}

function resetUploadInline() {
  state.uploadFile = null;
  state.uploadPreviewUrl = '';
  UPLOAD_MATCH = null;
  UPLOAD_MATCH_SEQ += 1;
  const file = $('#uploadFile');
  if (file) file.value = '';
  const preview = $('#uploadPreview');
  if (preview) { preview.classList.remove('show'); preview.innerHTML = ''; }
  const confirm = $('#uploadConfirm');
  if (confirm) confirm.disabled = true;
  const mode = $('#uploadMode');
  if (mode) mode.value = 'auto';
}

function openUpload() {
  resetUploadInline();
  const panel = $('#uploadModal');
  if (panel) {
    panel.classList.add('show');
    // 上传入口已改成页内常驻面板：点「上传图纸」只把用户带到页首，不再弹遮罩。
    try { panel.scrollIntoView({ block: 'start', behavior: 'smooth' }); } catch (e) { /* ignore */ }
  }
  if (UPLOAD_MODELS.length && UPLOAD_SKILLS.length) {
    renderUploadModels(UPLOAD_ACTIVE_MODEL);
    renderUploadSkills();
  } else {
    loadUploadOptions();
  }
}
function closeUpload() {
  const panel = $('#uploadModal');
  if (panel) panel.classList.remove('show');
  resetUploadInline();
}

function fileExt(name) {
  const i = String(name || '').lastIndexOf('.');
  return i >= 0 ? String(name).slice(i).toLowerCase() : '';
}
function resolveMode(name, selected) {
  if (selected && selected !== 'auto') return selected;
  return IMAGE_EXT.includes(fileExt(name)) ? 'img' : 'cad';
}

function chooseUploadFile(file) {
  if (!file) return;
  if (file.size > MAX_UPLOAD) { toast('文件超过 50 MB'); return; }
  const ext = fileExt(file.name);
  if (!['.dwg', '.dxf', '.pdf'].includes(ext) && !IMAGE_EXT.includes(ext)) {
    toast('不支持的文件类型：' + (ext || '未知'));
    return;
  }
  state.uploadFile = file;
  const confirmBtn = $('#uploadConfirm');
  if (confirmBtn) confirmBtn.disabled = false;
  if (state.uploadPreviewUrl) { try { URL.revokeObjectURL(state.uploadPreviewUrl); } catch (e) { /* ignore */ } }
  state.uploadPreviewUrl = '';
  const size = (file.size / 1024 / 1024).toFixed(2) + ' MB';
  const kind = IMAGE_EXT.includes(ext) ? ('图片 · ' + ext.slice(1).toUpperCase())
    : (ext === '.pdf' ? 'PDF 图纸' : ('CAD 图纸 · ' + ext.slice(1).toUpperCase()));
  const flat = '<div class="upload-picked">'
    + '<div><small>文件</small><b title="' + esc(file.name) + '">' + esc(file.name) + '</b></div>'
    + '<div><small>大小</small><b>' + size + '</b></div>'
    + '<div><small>类型</small><b>' + esc(kind) + '</b></div>'
    + '</div>';
  if (IMAGE_EXT.includes(ext)) {
    state.uploadPreviewUrl = URL.createObjectURL(file);
    $('#uploadPreview').innerHTML = flat + '<img src="' + state.uploadPreviewUrl + '" alt="上传预览">';
  } else {
    $('#uploadPreview').innerHTML = flat;
  }
  $('#uploadPreview').classList.add('show');
  refreshUploadAuto();
  // 选完即传：给预览一帧展示时间，随后自动走 confirmUpload。
  // 用户若在 80ms 内换文件/清空，序号或 state.uploadFile 会变化，旧回调自动放弃。
  const autoSeq = ++UPLOAD_AUTO_SEQ;
  setTimeout(() => {
    if (autoSeq !== UPLOAD_AUTO_SEQ) return;
    if (state.uploadFile !== file) return;
    confirmUpload(autoSeq);
  }, 80);
}

async function confirmUpload(autoSeq) {
  if (!state.uploadFile) return;
  if (autoSeq && autoSeq !== UPLOAD_AUTO_SEQ) return;
  const file = state.uploadFile;
  const mode = resolveMode(file.name, $('#uploadMode').value);
  const picked = uploadSkillPayload();
  const confirmBtn = $('#uploadConfirm');
  if (confirmBtn) confirmBtn.disabled = true;
  closeUpload();
  busy('上传图纸…');
  try {
    const up = await API.upload(file);
    if (autoSeq && autoSeq !== UPLOAD_AUTO_SEQ) return;
    if (!up || !up.path) throw new Error((up && (up.msg || up.error)) || '上传接口未返回 path');
    const name = up.name || file.name;
    const nextKey = String(name).replace(/\.[^.]+$/, '');
    // 用户口径：同名文件重传必须清缓存和记录。先删旧解析（DB 7 表 + 磁盘产物），
    // 再走全新①检查；不能保旧 BOM，否则新旧两版图纸会串数据。
    const hadRecord = !!(
      (state.data && state.key === nextKey)
      || (Array.isArray(state.history) && state.history.some((r) => historyName(r) === nextKey))
    );
    if (hadRecord) {
      try {
        await API.deleteRecord(nextKey);
      } catch (e) {
        toast('旧解析记录清理失败：' + e.message);
      }
    }
    resetWorkbench();
    state.pendingUpload = {
      path: up.path, name: name, mode: mode,
      key: nextKey,
      skills: picked.skills, skill: picked.skill
    };
    state.qualityKey = nextKey;
    idle();
    await runDrawingCheck(state.pendingUpload);
    if (hadRecord) toast('同名图纸已重传：旧解析记录与缓存已清，请重新解析');
  } catch (e) {
    idle();
    const btn = $('#uploadConfirm');
    if (btn) btn.disabled = false;
    toast('上传失败：' + e.message);
  }
}

async function runDrawingCheck(p) {
  state.step = 1;
  state.pendingUpload = p;
  state.preflightDone = false;
  state.qualityLoading = true;
  state.quality = null;
  state.qualityData = null;
  state.qualityError = '';
  state.prepared = null;
  state.drawIdx = 0;
  setStep(1, true);
  renderTopContext();
  renderFlow();
  /* ★ 2026-11-29「第一步就得要快」：不等出图，先把快检结论弹出来。
     此刻还没有 VLM / 图纸身份，凭「已有解析记录 + 本地人工值」先报明确/不明；
     出图完成后再刷新一次带上新读到的图名/图号。重度校验仍留给③BOM 校验。 */
  const _hm0 = $('#healthModal');
  if (_hm0) {
    _hm0.classList.add('show');
    loadManualConfirm(p.key || state.key);
  }
  $('#preflightBox').dataset.uploading = '1';
  $('#preflightBox').innerHTML = '<div class="preflight-result"><h4>⏳ 正在检查并生成图纸：' + esc(p.name) + '</h4>'
    + '<ul><li>矢量层：读取图框、轮廓、文字层、属性块与尺寸标注…</li>'
    + '<li>几何层：检测全量图框并生成逐图框图纸（本地渲染，不调用 AI）…</li></ul></div>';
  $('#currentFile').textContent = p.name + '（已检查，待进入解析）';
  busy('图纸检查与出图…');
  let pf;
  try {
    pf = await API.checkDrawing(p.path, p.mode, p.key);
  } catch (e) {
    idle();
    delete $('#preflightBox').dataset.uploading;
    state.qualityLoading = false;
    state.preflightDone = true;
    state.qualityError = '检查失败：' + e.message;
    setStep(1, true);
    toast('图纸检查失败：' + e.message);
    if (state.healthNextQueued) {
      state.healthNextQueued = false;
      $('#healthModal').classList.remove('show');
      await startParse(p);
    }
    return;
  }
  idle();
  delete $('#preflightBox').dataset.uploading;
  state.qualityLoading = false;
  state.preflightDone = true;
  state.qualityData = pf || null;
  state.quality = pf && pf.quality ? pf.quality : null;
  state.qualityKey = p.key || p.name;
  state.qualityError = state.quality ? '' : ((pf && (pf.msg || pf.error || pf.text)) || '后端未返回检查报告');
  const prep = (pf && pf.prepare) || {};
  state.prepared = {
    images: (pf && pf.images) || prep.images || [],
    kind: (pf && pf.image_kind) || prep.kind || '',
    page_count: (pf && pf.page_count) || prep.page_count || 0,
    deferred: !!(pf && pf.preview_deferred) || !!prep.deferred,
    preview_mode: (pf && pf.preview_mode) || prep.preview_mode || '',
    error: prep.error || ''
  };
  renderPreflight(p, pf);
  // ★ 2026-11-29（用户口径「体检完得弹出来体检明细进行编辑，弹窗里能进入下一步」）：
  //   体检成功即自动弹出明细，并预载人工确认缺口；用户填完可直接点「进入下一步」。
  const _hm = $('#healthModal');
  if (_hm) {
    _hm.classList.add('show');
    // 强制刷新：把刚读到的图名 / 图号并入「明确」分类（开头那次还没有身份）
    loadManualConfirm(p.key || state.key, true);
  }
  setStep(1, true);
  // ★ 2026-11-30：用户在检查/出图期间就点了「进入下一步」→ 检查一结束立刻接着解析，
  //   不再让用户再点一次、也不停在「等待解析任务」。
  if (state.healthNextQueued) {
    state.healthNextQueued = false;
    $('#healthModal').classList.remove('show');
    await startParse(p);
    return;
  }
  if (state.prepared.images.length) {
    toast(state.prepared.deferred
      ? '检查完成：矢量/几何已解析，图纸图框已就绪；点「进入 AI 解析」做语义补全'
      : '检查完成：矢量/几何已解析并生成 ' + state.prepared.images.length + ' 张图纸；点「进入 AI 解析」做语义补全');
  } else if (state.prepared.error) {
    toast((state.prepared.deferred ? '检查结论已返回；' : '检查完成，但预览图未生成：')
      + state.prepared.error);
  } else {
    toast('检查完成；点「进入 AI 解析」开始解析');
  }
}

function renderStructure(st, key) {
  const box = $('#structureBox');
  if (!box) return;
  const comps = (st && st.components) || [];
  if (!st || !comps.length) {
    state.structureKey = '';
    box.style.display = 'none';
    box.innerHTML = '';
    return;
  }
  state.structureKey = key || (state.pendingUpload && state.pendingUpload.key) || state.key || '';
  const o = st.overall || {};
  const g = st.grid || {};
  const chips = [];
  if (o.w != null || o.h != null || o.d != null) {
    chips.push('总体 ' + esc(o.w) + '×' + esc(o.h) + '×' + esc(o.d));
  }
  if (g.bay_count != null && g.bay_w != null) {
    chips.push('开间 ' + esc(g.bay_count) + ' × ' + esc(g.bay_w));
  }
  if (g.box_w != null && g.box_h != null && g.box_d != null) {
    chips.push('展示仓 ' + esc(g.box_w) + '×' + esc(g.box_h) + '×' + esc(g.box_d));
  }
  if ((st.levels || []).length) chips.push('分层 ' + esc(st.levels.join(' / ')));
  chips.push('节点 ' + comps.length);
  if (st.confidence != null) chips.push('置信度 ' + esc(st.confidence));
  const rows = comps.map((c) => '<tr>'
    + '<td>' + esc(c.id || '') + '</td>'
    + '<td>' + esc(c.name || '') + '</td>'
    + '<td>' + esc(c.spec || '—') + '</td>'
    + '<td>' + esc(c.material || '—') + '</td>'
    + '<td>' + esc(c.qty == null ? '—' : c.qty) + '</td>'
    + '<td>' + esc(c.confidence == null ? '—' : c.confidence) + '</td>'
    + '</tr>').join('');
  const unresolved = (st.unresolved || []).map((x) => '<li>' + esc(x) + '</li>').join('');
  const buildBtn = state.structureKey
    ? '<button class="btn primary structure-build" id="structureToBom" type="button" title="以单柜为根节点生成 BOM">按单柜建 BOM</button>'
    : '';
  box.innerHTML = '<div class="structure-head"><b>结构骨架 · 家具多视图</b>'
    + '<div class="structure-head-right"><span class="structure-meta">后端几何提取 · 不是终版 BOM</span>'
    + buildBtn + '</div></div>'
    + '<div class="structure-chips">' + chips.map((x) => '<span>' + x + '</span>').join('') + '</div>'
    + '<table class="structure-table"><thead><tr>'
    + '<th>节点</th><th>名称</th><th>规格</th><th>材质</th><th>数量</th><th>置信度</th>'
    + '</tr></thead><tbody>' + rows + '</tbody></table>'
    + (unresolved ? '<div class="structure-unresolved"><b>未闭合项（需人工/大样复核）</b><ul>'
      + unresolved + '</ul></div>' : '');
  box.style.display = '';
}

async function buildStructureBom() {
  const key = state.structureKey || (state.pendingUpload && state.pendingUpload.key) || state.key;
  if (!key) { toast('先完成图纸检查，再建 BOM'); return; }
  const btn = $('#structureToBom');
  const rebuild = !!(state.data && state.key === key);
  if (rebuild && !window.confirm('将按结构骨架覆盖 ' + key + ' 的现有 BOM，继续？')) return;
  if (btn) { btn.disabled = true; btn.textContent = '建 BOM 中…'; }
  try {
    const r = await API.structureToBom(key, {
      product_name: key + ' 珠宝展示柜（单柜）',
      replace: rebuild
    });
    if (!r || r.ok === false) throw new Error((r && (r.msg || r.error)) || '建 BOM 失败');
    toast('已按单柜建 BOM：' + key + '（' + (r.parts || 0) + ' 行）');
    const ok = await loadRecord(key, { from: 'structure' });
    if (ok) setStep(3);
  } catch (e) {
    toast('建 BOM 失败：' + e.message);
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = '按单柜建 BOM'; }
  }
}

function renderPreflight(p, pf) {
  const blockers = pf.blockers || [];
  const warnings = pf.warnings || [];
  const hints = pf.hints || [];
  const details = pf.details || {};
  const bits = [];
  const cv = details.converters || {};
  const cvt = [cv.libredwg ? 'LibreDWG' : '', cv.oda ? 'ODA' : '', cv.ezdxf ? 'ezdxf' : ''].filter(Boolean);
  if (cvt.length) bits.push('转码器 ' + cvt.join(' / '));
  if (details.entities !== undefined) bits.push('实体 ' + details.entities);
  if (details.layers) bits.push('图层 ' + Object.keys(details.layers).length);
  if (details.pages) bits.push('PDF 页数 ' + details.pages.length);
  if (details.text_chars !== undefined) bits.push('文字字符 ' + details.text_chars);
  if (details.field_probe && details.field_probe.text_records !== undefined) bits.push('文字记录 ' + details.field_probe.text_records);
  const fam = details.drawing_family || null;
  if (fam && fam.family) {
    bits.push('图种 ' + (fam.family_cn || fam.family) + ' · ' + (fam.domain_cn || fam.domain || ''));
    if (fam.data_route && fam.data_route.label) bits.push('处理路线 ' + fam.data_route.label);
  }
  const prep = pf.prepare || {};
  const prepImgs = pf.images || prep.images || [];
  if (prepImgs.length) bits.push((prep.deferred ? '总览图 ' : '图纸 ') + prepImgs.length + ' 张');
  else if (prep.error) bits.push('图纸未生成');
  const pc = prep.precheck || {};
  if (pc.frames || pc.contours) {
    bits.push('矢量/几何 ' + (pc.frames || 0) + ' 框 / ' + (pc.contours || 0) + ' 轮廓');
    // ①检查完成后，结构卡先显示几何结果，不再只写「待 AI 解析」。
    if (!state.data) $('#checkParts').textContent =
      '矢量/几何已解析 · ' + (pc.frames || 0) + ' 框 / ' + (pc.contours || 0) + ' 轮廓';
  }
  const resultClass = pf.ok === true ? (pf.quality && pf.quality.status === 'fail' ? 'bad' : 'ok') : 'bad';
  const quality = pf.quality || null;
  const head = quality
    ? ('图纸体检：' + quality.label + '（' + quality.score + '/100）')
    : (pf.ok === true ? '文件读取条件通过' : '先解决阻断项再解析');
  $('#preflightBox').innerHTML = '<div class="preflight-result ' + resultClass + '">'
    + '<h4>' + esc(head) + '：' + esc(p.name) + '</h4>'
    + '<ul>' + blockers.map((x) => '<li class="blocker">' + esc(x) + '</li>').join('')
    + warnings.map((x) => '<li class="warning">' + esc(x) + '</li>').join('')
    + hints.map((x) => '<li>' + esc(x) + '</li>').join('')
    + (prep.error ? '<li class="warning">图纸预览：' + esc(prep.error) + '</li>' : '')
    + '</ul>'
    + (bits.length ? '<div class="preflight-meta">' + bits.map((x) => '<span>' + esc(x) + '</span>').join('') + '</div>' : '')
    + '</div>';
  renderStructure(pf.structure, p.key || state.key);
}

function recheckTarget() {
  if (state.pendingUpload && state.pendingUpload.path) return state.pendingUpload;
  const rp = (state.data && state.data.reparse) || {};
  if (rp.ready && rp.path) {
    return {
      path: rp.path,
      name: rp.name || (state.key ? state.key : ''),
      mode: rp.mode || 'cad',
      key: state.key || String(rp.name || '').replace(/\.[^.]+$/, ''),
      skills: (state.pendingUpload && state.pendingUpload.skills) || [],
      skill: (state.pendingUpload && state.pendingUpload.skill) || ''
    };
  }
  // 只有 key（记录在库、原路径失效/换了部署机器）：服务器自己回溯原图
  if (state.key) {
    return {
      key: state.key,
      name: (rp && rp.name) || state.key,
      mode: (rp && rp.mode) || '',
      skills: (state.pendingUpload && state.pendingUpload.skills) || [],
      skill: (state.pendingUpload && state.pendingUpload.skill) || ''
    };
  }
  return null;
}

async function recheckDrawing() {
  if (state.qualityLoading) { toast('正在检查，请稍候'); return; }
  const p = recheckTarget();
  if (!p) { toast('找不到原始图纸文件；请重新上传或选择历史记录'); return; }
  // 只重跑①体检/出图，不清该图已解析的 BOM/入库记录；要重算 BOM 仍走②「重新解析」。
  await runDrawingCheck(p);
}

async function startParse(p, force) {
  clearInterval(state.parseTimer);
  // ★ 2026-11-25：真正开始新一轮解析时才清下游会话态（回看步骤不再清，见 setStep）
  resetDownstreamState();
  state.parse.taskId = '';
  state.parse.running = true;
  state.parse.pct = 0;
  state.parse.logs = [];
  state.parse.error = '';
  state.parse.doneKey = '';
  state.parse.mode = p.mode;
  state.parse.elapsed = 0;
  state.parse.run = null;
  state.parse.logKey = '';
  $('#parseCurrentFile').textContent = p.name;
  $('#parseModeLabel').textContent = '解析模式：' + (p.mode === 'cad' ? '图纸模式识别' : p.mode === 'img' ? '以图识别 BOM' : 'VLM');
  setStep(2, true);
  renderParsePage();
  try {
    const user = state.user || {};
    const r = await API.parse({
      path: p.path || '',
      key: p.key || '',
      mode: p.mode || '',
      // ★ 2026-12-02：只有「重新解析」显式传 force=true 才清缓存/重跑 VLM。
      //   首次从检查进入解析必须复用检查阶段产物；旧实现一律 force=true，
      //   等于把体检刚算好的矢量/图框和同内容结果全部作废，白等 28～34s。
      force: !!force,
      force_off: false,
      zone_indices: null,
      user_code: String(user.user_code || state.operator || ''),
      user_name: String(user.user_name || state.operator || ''),
      skills: Array.isArray(p.skills) ? p.skills : [],
      skill: String(p.skill || '')
    });
    if (r && r.already_parsing && r.task_id) {
      // 同一张图已在别的窗口/别人那里解析：直接接入现有任务看进度，不再起第二个 worker。
      state.parse.taskId = r.task_id;
      state.parse.running = true;
      toast(r.message || '该图纸正在解析，已接入现有进度');
      pollParse();
      return;
    }
    if (!r || !r.task_id) throw new Error((r && (r.msg || r.error)) || '解析接口未返回 task_id');
    if (r.mode && r.mode !== p.mode) {
      // 只传 key 时模式由服务器按原图扩展名判定，界面标签跟服务器口径走
      state.parse.mode = r.mode;
      $('#parseModeLabel').textContent = '解析模式：' + (r.mode === 'cad' ? '图纸模式识别' : r.mode === 'img' ? '以图识别 BOM' : 'VLM');
    }
    state.parse.taskId = r.task_id;
    state.parse.running = true;
    pollParse();
  } catch (e) {
    state.parse.running = false;
    state.parse.error = e.message;
    renderParsePage();
    renderFlow();
    toast('启动解析失败：' + e.message);
  }
}

async function reparseCurrentRecord() {
  if (state.parse.running) {
    toast('解析进行中，先等本轮结束或取消');
    return;
  }
  // ★ 2026-11-26（用户实报「上传了PNG，重新解析也不行」）：解析出 0 部件时后端
  //   「不覆盖库内已有解析结果」，于是 state.key 一直为空 —— 旧实现在第一行就
  //   直接 toast 拒绝，用户连「再试一次」都点不动，只能回去重传。
  //   口径：有库记录走后端 reparse（路径回溯/模式判定都在后端）；没有库记录但手上
  //   还有刚上传的文件（pendingUpload）就按原文件原模式重跑；两者都没有才算没记录。
  const pend = state.pendingUpload;
  const info = (state.key && state.data && state.data.reparse) || {};
  let p = null;
  if (state.key) {
    // ★ 2026-12-03：重新解析只传 key，服务器自己回溯原图（原路径可能已失效/是别的机器）。
    p = { key: state.key, name: info.name || state.key, mode: info.mode || '' };
  } else if (pend && pend.path) {
    p = {
      path: pend.path,
      name: pend.name,
      key: pend.key || String(pend.name || '').replace(/\.[^.]+$/, ''),
      mode: pend.mode || 'img',
      skills: pend.skills,
      skill: pend.skill,
    };
  } else {
    toast('当前没有可重新解析的记录');
    return;
  }
  // 后端 force=true 会清空该图缓存、解析产物和 cad_parse_result；前端同步清掉旧 KPI，
  // 避免用户在新一轮进度里看到上一轮的解析结果。
  state.data = null;
  state.parts = [];
  state.assemblies = [];
  state.rows = [];
  state.edits.clear();
  state.structuralDirty = false;
  state.selectedRow = '';
  state.quality = null;
  state.qualityData = null;
  state.qualityKey = '';
  state.qualityError = '';
  state.pendingUpload = p;
  renderTopContext();
  renderBomSummary();
  renderBomTable();
  toast('已清空旧解析，开始重新解析…');
  await startParse(p, true);
}

function pollParse() {
  clearInterval(state.parseTimer);
  const gen = ++state.parseGen;
  state.parseTimer = setInterval(() => pollParseTick(gen), 1000);
  pollParseTick(gen);
}

async function pollParseTick(gen) {
  if (gen !== state.parseGen) return;
  const tid = state.parse.taskId;
  if (!tid) return;
  let s;
  try {
    s = await API.parseStatus(tid);
  } catch (e) {
    return;
  }
  if (gen !== state.parseGen) return;
  const logs = s.log || [];
  state.parse.logs = logs;
  state.parse.logKey = state.key || '';
  state.parse.stage = s.stage || '';
  state.parse.pct = typeof s.pct === 'number' ? s.pct : state.parse.pct;
  state.parse.elapsed = typeof s.elapsed === 'number' ? s.elapsed : state.parse.elapsed;
  renderParseProgress(s);
  const st2 = $('#stepState2');
  if (st2 && s.running) st2.textContent = '解析中 · ' + fmtSec(state.parse.elapsed);
  if (s.running) return;

  state.parse.running = false;
  clearInterval(state.parseTimer);
  state.parseTimer = null;
  if (s.error === '__CANCELLED__') {
    state.parse.error = '已取消';
    renderParsePage();
    renderFlow();
    return;
  }
  if (s.error) {
    state.parse.error = s.error;
    renderParsePage();
    renderFlow();
    toast('解析失败：' + s.error);
    return;
  }
  state.parse.doneKey = s.done_key || '';
  state.parse.pct = 100;
  renderParsePage();
  if (s.done_key) {
    await loadHistory();
    const loaded = await loadRecord(s.done_key, { from: 'parse' });
    if (loaded) {
      // ★ 2026-12-01（用户口径）：解析完成应直接落到第③步「BOM 校验」，
      //   不再停在第②步，也不能被 loadRecord 的旧 cur_step 推回第①步。
      try { await syncFlow(state.key); } catch (e) { /* 进度拉取失败按本地事实放行 */ }
      setStep(3);
    } else {
      state.step = 2;
      setStep(2);
    }
    $('#parseStatusTag').textContent = '已完成';
    $('#parseStatusTag').className = 'tag ok';
    toast('解析完成：' + s.done_key + '，可直接进入 BOM 校验');
  }
}

function parseLogText(logs) {
  return ((logs || []).slice(-400)).reverse().join('\n');
}

/* 终端日志更新：**别在每次轮询里无条件 scrollTop=0**。
   解析日志是「最新在上」，用户往下滚是在看旧日志；旧实现每秒重设 textContent + 回到顶部，
   于是滚下去就被拽回最上面。这里按用户当前位置决定：
     · 本来就在顶部 → 继续跟随最新（scrollTop=0）；
     · 已经滚下去 → 新日志从上方插入后按高度差补 scrollTop，让视口停在同一段旧日志。 */
function updateTerminalText(el, text) {
  if (!el) return;
  text = text == null ? '' : String(text);
  if (el.textContent === text) return;            // 文本没变：不重写 DOM，避免滚动位置被重置
  const prevTop = el.scrollTop;
  const prevHeight = el.scrollHeight;
  const atTop = prevTop <= 6;
  el.textContent = text;
  if (atTop) {
    el.scrollTop = 0;
    return;
  }
  const delta = Math.max(0, el.scrollHeight - prevHeight);
  const maxTop = Math.max(0, el.scrollHeight - el.clientHeight);
  el.scrollTop = Math.min(maxTop, Math.max(0, prevTop + delta));
}

function renderParseProgress(s) {
  $('#parsePct').textContent = Math.round(state.parse.pct || 0) + '%';
  $('#parseProgress').style.width = Math.max(2, Math.min(100, state.parse.pct || 0)) + '%';
  $('#parseSub').textContent = s.stage || '解析进行中';
  $('#parseStatusTag').textContent = s.running ? '解析中' : '处理中';
  $('#parseStatusTag').className = 'tag warn';
  updateTerminalText($('#parseLog'), parseLogText(state.parse.logs) || '等待解析日志…');
  $$('#parsePipeline .pipe-row').forEach((row) => {
    row.querySelector('.pipe-ic').className = 'pipe-ic run';
    row.querySelector('.pipe-title em').textContent = '运行中';
    row.querySelector('.pipe-title em').className = 'run';
  });
}

function renderParsePage() {
  const data = state.data;
  const running = state.parse.running;
  const s = data ? (data.summary || {}) : {};
  const run = currentParseRun();
  const totalTxt = (run && run.total_s) ? (' · 全程 ' + fmtSec(run.total_s)) : '';
  renderParseRun(run);
  $('#parseStatusTag').textContent = running ? '解析中' : state.parse.error ? '失败' : (data ? '已完成' : '待开始');
  $('#parseStatusTag').className = 'tag ' + (running ? 'warn' : state.parse.error ? 'bad' : data ? 'ok' : 'idle');
  $('#parsePct').textContent = (data && !running ? 100 : Math.round(state.parse.pct || 0)) + '%';
  $('#parseProgress').style.width = (data && !running ? 100 : Math.max(2, Math.min(100, state.parse.pct || 0))) + '%';
  $('#parseCurrentFile').textContent = state.key || (state.pendingUpload && state.pendingUpload.name) || '尚未选择图纸';
  $('#parseModeLabel').textContent = '解析模式：' + (state.parse.mode === 'cad' ? '图纸模式识别' : state.parse.mode === 'img' ? '以图识别 BOM' : state.parse.mode === 'vlm' ? 'VLM' : '历史记录（未记录模式）');
  $('#parseSub').textContent = running
    ? (state.parse.stage || '解析进行中') + (state.parse.elapsed ? (' · 已用 ' + fmtSec(state.parse.elapsed)) : '')
    : (state.parse.error || (data ? ('解析已完成，记录已落库' + totalTxt) : '等待解析任务'));
  $('#parseKpiParts').textContent = data ? fmtInt(s.parts) : '—';
  $('#parseKpiAsm').textContent = data ? fmtInt(s.assemblies) : '—';
  $('#parseKpiMat').textContent = data ? fmtInt(s.materials) : '—';
  $('#parseKpiGaps').textContent = data ? fmtInt(s.missing_price) : '—';
  const pn = $('#parseNotice');
  if (pn) {
    pn.innerHTML = data
      ? '<div class="notice-ic">i</div><div><b>解析结果已落库。</b><br>缺单价 ' + esc(s.missing_price || 0)
        + ' 行，缺 ERP 编码 ' + esc(s.missing_erp || 0) + ' 行，缺物料 ' + esc(s.missing_material || 0)
        + ' 行；去 ③ 页批量补，再进 ④ 页写入 ERP。</div>'
      : '<div class="notice-ic">i</div><div><b>解析完成后可直接进入 BOM 校验。</b><br>若缺口较多，先在 ③ 页批量补编码或补单价，再进入 ④ 页写入 ERP。</div>';
  }
  updateTerminalText($('#parseLog'), parseLogText(state.parse.logs) || (data ? '该记录已解析并落库；这里是历史日志（如有）。' : '等待解析任务…'));
  const rb = $('#btnReparse');
  if (rb) {
    rb.disabled = !!running;
    rb.textContent = running ? '解析中…' : '重新解析';
    rb.title = running ? '本轮解析完成后可再次重新解析'
      : '清空该图旧解析、缓存与入库记录，再用原文件重新解析';
  }
  if (running) {
    $$('#parsePipeline .pipe-row').forEach((row) => {
      row.querySelector('.pipe-ic').className = 'pipe-ic run';
      row.querySelector('.pipe-title em').textContent = '运行中';
      row.querySelector('.pipe-title em').className = 'run';
    });
  } else if (data) {
    $$('#parsePipeline .pipe-row').forEach((row) => {
      row.querySelector('.pipe-ic').className = 'pipe-ic';
      row.querySelector('.pipe-ic').style.background = 'var(--green-weak)';
      row.querySelector('.pipe-ic').style.color = 'var(--green)';
      row.querySelector('.pipe-title em').textContent = '完成';
      row.querySelector('.pipe-title em').className = '';
    });
  } else {
    $$('#parsePipeline .pipe-row').forEach((row) => {
      row.querySelector('.pipe-ic').className = 'pipe-ic run';
      row.querySelector('.pipe-title em').textContent = '等待';
      row.querySelector('.pipe-title em').className = 'run';
    });
  }
}

async function cancelParse() {
  if (!state.parse.taskId) { toast('当前没有正在解析的任务'); return; }
  try {
    await API.cancelParse(state.parse.taskId);
    toast('已发送取消请求');
  } catch (e) {
    toast('取消失败：' + e.message);
  }
}

/* --------------------------------------------------------------------------
   3) BOM 表
   -------------------------------------------------------------------------- */
/* 名称列只显示「基名」：剥掉树行显示名尾部的「(件号)」与「（外购）/（自制）」。
   后端 bom_tree._disp_name 拼的是「名称(件号)（外购）」，导出/ERP 对账依赖它；
   界面已经有独立的「件号」列，名称里再带编号就是同一个字段装两件事 —— 用户实报
   「名称被识别成了编号」。★ 必须拿该行的 part_no 精确比对，不能正则乱剥尾部括号：
   `clip(Spring)` 的 Spring 是名字的一部分，`套筒(LM6)` 的 LM6 才是件号。 */
function baseName(nm, partNo) {
  let s = String(nm == null ? '' : nm).trim();
  for (const tag of ['（外购）', '（自制）', '(外购)', '(自制)']) {
    if (s.endsWith(tag)) { s = s.slice(0, -tag.length).trim(); break; }
  }
  const pn = String(partNo == null ? '' : partNo).trim();
  if (pn && pn !== s) {
    for (const suf of ['(' + pn + ')', '（' + pn + '）']) {
      if (s.endsWith(suf) && s.length > suf.length) { s = s.slice(0, -suf.length).trim(); break; }
    }
  }
  return s;
}

const COLUMNS = [
  { key: 'name', label: '名称', width: 300, cls: 'name-col' },
  // ★ 2026-11-30（用户口径）：隐藏「件号」列，图号提到第二列；part_no 仍是树的行身份，仅不展示。
  { key: 'drawing_no', label: '图号', width: 120, edit: 'drawing_no' },
  // ★ 2026-12-04（用户口径「加工制程本阶、投料制程引用父阶」）：
  //   两列分开：加工制程 = 本阶 process_routes；投料制程 = 子件 feed_route，
  //   下拉候选只取父阶 process_routes，不能新增。
  { key: 'process_routes', label: '加工制程', width: 170 },
  { key: 'feed_route', label: '投料制程', width: 140 },
  { key: 'level', label: '层级', width: 70 },
  { key: 'spec', label: '规格', width: 140, cls: 'clip', edit: 'spec' },
  { key: 'qty', label: '数量', width: 76, num: true, edit: 'qty' },
  { key: 'usage', label: '用量', width: 84, num: true, edit: 'usage' },
  // ★ 2026-11-28（用户口径「列头和数据没对齐，都统一靠右」）：单位列跟着数量/用量一起右对齐。
  { key: 'usage_unit', label: '用量单位', width: 84, edit: 'usage_unit', cls: 'unit-col' },
  { key: 'net_l', label: '净长(mm)', width: 74, num: true, edit: 'net_l' },
  { key: 'net_w', label: '净宽(mm)', width: 74, num: true, edit: 'net_w' },
  { key: 'net_h', label: '净高(mm)', width: 74, num: true, edit: 'net_h' },
  // ★ 2026-11-28（用户实报「选材料有价格，没带回树表」）：单价列只读后端 mat_detail.price，
  //   材料费仍由后端算；物料库没录价的行单价显示 0.00，异常提示列照旧报「缺单价」。
  { key: 'mat_price', label: '单价', width: 90, money: true },
  { key: 'mat', label: '材料费', width: 88, money: true },
  { key: 'labor', label: '加工费', width: 88, money: true },
  { key: 'subtotal', label: '小计', width: 96, money: true },
  { key: 'gap', label: '异常提示', width: 210, cls: 'gap-col' },
  // ★ 2026-12-01（用户口径「类型和 ERP 类别一样，隐藏掉类型」）：
  //   sort_name 只是 sort_code 的中文名，单列展示等于同一个字段占两列；
  //   保留 ERP类别（可编辑/可校验），不再显示只读的「类型」。
  { key: 'sort_code', label: 'ERP类别', width: 92 },
  { key: 'bom_template_name', label: 'BOM模板', width: 130 },
  { key: 'material', label: '材质', width: 120, cls: 'clip' },
  { key: 'erp_material_code', label: 'ERP编码', width: 120, edit: 'erp_material_code' },
  { key: 'parent', label: '所属上级', width: 110 },
  { key: 'make_type', label: '自制/外购', width: 76, edit: 'make_type' },
  { key: 'tech_requirement', label: '技术要求', width: 130, cls: 'clip' },
  { key: 'process_requirement', label: '工艺要求', width: 120, cls: 'clip' },
  { key: 'note', label: '备注', width: 130, cls: 'clip', edit: 'note' },
  // ★ 2026-12-03（用户口径「树形表最后加两个字段：派生规则名称、判定规则名称，解析时登记命中的规则」）：
  //   只读，值由后端解析时写进行数据（material_rule_name / craft_rule_name），前端不做匹配。
  { key: 'material_rule_name', label: '派生规则名称', width: 150, cls: 'clip' },
  { key: 'craft_rule_name', label: '判定规则名称', width: 150, cls: 'clip' },
  { key: 'ops', label: '操作', width: 210, cls: 'op-col' }
];

function renderBomSummary() {
  const s = state.data ? (state.data.summary || {}) : {};
  const gapFields = state.data ? ((s.gap_fields_tree != null ? s.gap_fields_tree : s.gap_total) || 0) : 0;
  // ★ 2026-11-30（用户口径「红色框的统计看板删掉」）：
   //   缺口/ERP、材料费/人工费/期间费用/合计整条概览看板已移除；
   //   这里只保留工具栏缺口按钮的计数，BOM 明细本身不受影响。
  const gapBtn = $('#btnGapFix');
  if (gapBtn) {
    gapBtn.textContent = (state.data && gapFields > 0) ? ('处理全部缺口 (' + gapFields + ')') : '处理全部缺口';
  }
  // ★ 2026-11-27：第③步的重复文件栏已按用户口径删除，这里保留空值保护，
  //   文件信息只在顶部悬浮栏显示（#currentFile / #recordPill）。
  const _bf = $('#bomFileName');
  const _bs = $('#bomStatus');
  const _bm = $('#bomMeta');
  if (_bf) _bf.textContent = state.data ? state.key : '尚未选择图纸';
  if (_bs) {
    _bs.textContent = state.data ? (hasPendingChanges() ? '有修改' : '已读取') : '待校验';
    _bs.className = 'bc-status ' + (state.data && !hasPendingChanges() ? 'done' : '');
  }
  if (_bm) _bm.textContent = state.data ? ((state.data.product_name || '—') + ' · ' + (s.total || 0) + ' 行') : '—';
  // ★ 2026-11-27（用户口径「带待保存提示的空白条整块删除」）：不再写 #bomDirtyHint，
  //   保存状态由 updateEditBar 的计数与编辑条承担。
  // ★ 2026-11-27（用户口径「订单号不见了，放回筛选条右侧」）：订单号是图纸级必填，
  //   输入框常驻筛选条右端；正在输入时不覆盖用户键盘输入。
  // ★ 2026-12-03：值统一走 orderNoView（两处输入框同一个真值，见函数上方注释）
  orderNoView(undefined, {
    missing: !!state.data && !String((state.data.summary || {}).order_no || state.data.order_no || '').trim(),
    placeholder: state.data ? '未填 · 订单 BOM 会被拦' : '',
  });
}

/* ★ 2026-12-03 深夜（用户口径「这两个控件没有共用数据源，代码得做深，别重复造接口」）：
   订单号只有一个真值 —— 图纸主档 drawing_master（后端 load/save_drawing_order_no，
   树接口 18483 行也是拿主档值盖掉解析记录列）。
   界面上 #bomOrderNo（③步筛选条）和 #orderNo（④步订单 BOM 面板）不是两套数据，
   只是同一个值的两个视图：读只读一处、写只写一处、清空只清一处。
   下面三个就是全部入口，别再自己抓 .value。 */
function orderNoInputs() {
  return ['#bomOrderNo', '#orderNo'].map((s) => $(s)).filter(Boolean);
}
function orderNoValue() {
  const el = $('#bomOrderNo') || $('#orderNo');
  return String((el && el.value) || '').trim();
}
/* 把真值刷到两处输入框；v 不传就取 state.data（后端权威值） */
function orderNoView(v, opt) {
  opt = opt || {};
  const d = state.data || {};
  const val = v != null ? String(v)
    : String(d.order_no || ((d.summary || {}).order_no) || '');
  const missing = opt.missing != null ? !!opt.missing : (!!state.data && !val.trim());
  orderNoInputs().forEach((el) => {
    if (!opt.force && el === document.activeElement) return;   // 正在打字不打断
    el.value = val;
    el.classList.toggle('is-missing', missing);
    if (opt.placeholder != null) el.placeholder = opt.placeholder;
  });
}
/* 任一处改动立刻同步到另一处 —— 两个框永远同一个值 */
function orderNoEdit(src) {
  const v = String((src && src.value) || '');
  orderNoInputs().forEach((el) => { if (el !== src) el.value = v; });
}

async function saveBomOrderNo() {
  if (!state.data || !state.key) { toast('请先读取 BOM'); return; }
  const v = orderNoValue();
  try {
    const r = await API.setOrderNo(state.key, v);
    if (r && r.ok === false) throw new Error(r.msg || r.error || '保存失败');
    orderNoView(v, { force: true });
    toast(v ? ('✅ 订单号已保存：' + v) : '已清空订单号（订单 BOM 会被拦）');
    await loadRecord(state.key, { from: 'order-no', keepUi: true, silent: true });   // 重载拿后端 summary.order_no / missing_order_no
  } catch (e) {
    toast('订单号保存失败：' + (e.message || e));
  }
}

function isPurchasedLeafNode(n) {
  // 兼容未重解析的存量行：外购叶子件即使 category 还是「其他/五金」，
  // 名称列也按材料处理；有子行的外购装配件（kind=asm）不在此列。
  if (!n) return false;
  const k = String(n.kind || '').trim();
  if (k === 'asm' || k === 'product') return false;
  if (n.type === 'product' || n.type === 'project') return false;
  return String(n.make_type || '').trim() === '外购'
    || String(n.node_class || '').indexOf('外购') >= 0;
}

function isMaterialNode(n) {
  return !!n && (n.kind === 'mat' || n.is_material === true || n._selfmat === true
    || String(n.category || '').trim() === '材料'
    || isPurchasedLeafNode(n));
}

/* 缺口弹窗里的行身份：以后端 gap_group 为准（渲染分组同一口径），
   避免外购叶子件被 isMaterialNode 判成材料而把部件行的「选历史」带进物料库。 */
function isGapMaterialRow(n) {
  if (!n) return false;
  const g = String(n.gap_group || '').trim();
  if (g) return g === '材料';
  return isMaterialNode(n);
}

/* ★ 2026-11-28（用户实报「我新增的部件，咋选择出来又是材料」）：
   缺口弹窗里 material 字段有两种身份：
   · 材料行 / 外购件 → 「物料」，弹物料库选择器（采购物料键）；
   · 自制部件/板件 → 「材质」，是普通文本框（如 刨花板 t=18），不能弹物料库。
   后端 gap_fields 已按身份给出 kind（text/material），前端不能再一刀切。 */
function gapMaterialIsPicker(n) {
  if (!n) return false;
  return isGapMaterialRow(n) || isPurchasedLeafNode(n)
    || String(n.make_type || '').trim() === '外购';
}

/* 采购叶子件（拉手/底脚/铰链/门吸等）的材质是可选信息，不是缺口：
   空着就显示「—」，不挂「待补充物料」红字、不产生材质缺口。 */
function materialOptional(n) {
  return isPurchasedLeafNode(n);
}

/* ★ 2026-11-25：BOM 表的类别下拉按行身份过滤 —— 产品只看 fgoodstype=1，
   部件看 3（并把 A 部件分类库保留为可选），材料看 2；后端没给 type 时退回全量。 */
function categoryOptionsFor(n) {
  const all = ((state.data && state.data.sort_options) || []).filter((x) => !isPickerPlaceholderSort(x));
  const want = isMaterialNode(n) ? '2'
    : ((n && (n.type === 'product' || n.kind === 'product')) ? '1' : '3');
  const typed = all.filter((x) => !!String(x.type || '').trim());
  if (!typed.length) return all;
  const out = all.filter((x) => {
    const t = String(x.type || '').trim();
    return !t || t === want || (want === '3' && t === 'A');
  });
  return out.length ? out : all;
}

function rowClass(row) {
  const n = row.node || {};
  if (n.type === 'product' || n.kind === 'product') return 'product-row';
  // 后端的叶子件/材料 type 也是 assembly，视觉分行必须先看 kind
  if (isMaterialNode(n)) return 'mat-row';
  if (n.kind === 'asm' || n.kind === 'part' || (n.kind == null && n.type === 'assembly')) return 'asm-row';
  return '';
}

function page_input(rid) {
  return document.querySelector('#bomTbody input[data-edit][data-rid="' + String(rid).replace(/"/g, '\\"') + '"]');
}
function startDrawingEdit(rid) {
  const row = state.rows.find((r) => r.rid === rid);
  const cell = Array.from(document.querySelectorAll('#bomTbody td.drawing-cell'))
    .find((td) => td.closest('tr') && td.closest('tr').dataset.rid === rid);
  if (!row || !cell) return;
  const ed = state.edits.get(rid);
  const changed = !!(ed && Object.prototype.hasOwnProperty.call(ed.fields, 'drawing_no'));
  cell.innerHTML = '';
  const inp = document.createElement('input');
  inp.className = 'cell-input' + (changed ? ' changed' : '');
  inp.type = 'text';
  inp.dataset.edit = 'drawing_no';
  inp.dataset.rid = rid;
  inp.value = drawingNoOfRow(row);
  inp.placeholder = '—';
  inp.autocomplete = 'off';
  inp.addEventListener('blur', () => renderBomTable(), { once: true });
  cell.appendChild(inp);
  inp.focus();
  inp.select();
}

function rowOps(row) {
  const n = row.node || {};
  // ★ 2026-11-25：类型判定改看 kind —— 后端 type 统一为 assembly 后，叶子件仍按 kind
  //   走到「叶子件」这一支（保留 ＋工序 / 删除），但界面上不再出现「部件」二字。
  const isProduct = n.type === 'product' || n.kind === 'product';
  const isAsm = n.kind === 'asm' || (n.kind == null && n.type === 'assembly');
  const isMat = isMaterialNode(n);
  const ops = [];
  const link = (op, label, extra) => '<button class="row-op row-link' + (extra ? ' ' + extra : '')
    + '" type="button" data-op="' + op + '" data-rid="' + row.rid + '">' + label + '</button>';
  /* ★ 2026-12-05（用户口径「少了添加加工制程和投料制程的按钮」）：
     · ＋制程 = 本阶加工制程。加工制程与工序的唯一编辑地是 BOR 台账，所以这里不另造弹窗，
       点了直接切到 BOR 卡页、选中这一行的货品、按下那边的「＋加工制程」——一条链路一个入口。
     · ＋投料 = 子件引用父阶哪道加工制程（feed_route）。候选只取父阶 process_routes，
       父阶一道制程都没有时按钮置灰（点了也没东西可选）。
     · 产品根没有父阶，不给 ＋投料；材料是采购件，两样都不给。 */
  const feedOk = parentProcRoutesOf(row).length > 0;
  if (isProduct) {
    ops.push(link('addProc', '＋制程'), link('addAsm', '＋部件'), link('addMat', '＋材料'), link('del', '✕', 'danger'));
  } else if (isAsm) {
    ops.push(link('addProc', '＋制程'), link('addFeed', '＋投料', feedOk ? '' : 'is-disabled'));
    ops.push(link('addMat', '＋材料'), link('addPart', '＋部件'));
    ops.push(link('del', '✕', 'danger'));
  } else if (!isMat) {
    const self = String(n.make_type || '').trim() !== '外购';
    if (self) {
      ops.push(link('addProc', '＋制程'), link('addFeed', '＋投料', feedOk ? '' : 'is-disabled'));
      ops.push(link('addMat', '＋材料'), link('addPart', '＋部件'));
    }
    ops.push(link('del', '✕', 'danger'));
  } else {
    // ★ 2026-11-27（用户实报「材料删除按钮没有了」）：材料行同样允许删除；
    //   之前只给「＋工序」，材料选错/派生多余时用户没有入口清理。
    ops.push(link('del', '✕', 'danger'));
  }
  return '<div class="row-ops">' + ops.join('') + '</div>';
}

function editFieldCount() {
  let n = 0;
  state.edits.forEach((e) => { n += Object.keys(e.fields).length; });
  return n;
}

function hasPendingChanges() {
  return state.edits.size > 0 || !!state.structuralDirty || !!state.productDirty;
}

function editedValue(row, field) {
  const e = state.edits.get(row.rid);
  if (e && Object.prototype.hasOwnProperty.call(e.fields, field)) return e.fields[field];
  return row.node[field] == null ? '' : row.node[field];
}
/* 图号列的显示值：优先用户当前编辑值，否则用库里的源值；
   n.drawing_no 可能是单产品图框的展示归一值，不能冒充这一行真实图号。 */
function drawingNoOfRow(row) {
  const n = row.node || {};
  const ed = state.edits.get(row.rid);
  if (ed && Object.prototype.hasOwnProperty.call(ed.fields, 'drawing_no')) {
    return String(ed.fields.drawing_no || '');
  }
  return String(n.drawing_no_db != null ? n.drawing_no_db : (n.drawing_no || ''));
}

function findPart(row) {
  const n = row.node || {};
  if (n.i != null) {
    const bySeq = state.parts.find((p) => String(p.seq) === String(n.i));
    if (bySeq) return bySeq;
  }
  /* ★ 2026-11-28（用户实报「选分类库会把历史部件改掉」）：
     先按 node_key / part_no 精确命中；只有这两个行身份都没有时，才允许按名称兜底。
     旧逻辑把 name 和 node_key 平权，新增行一旦和旧部件同名，findPart 可能先命中
     数组里更早的旧部件 → 分类/改名落到旧树上。 */
  const nk = String(n.node_key || '').trim();
  if (nk) {
    const byKey = state.parts.find((p) => String(p.node_key || '').trim() === nk);
    if (byKey) return byKey;
  }
  const pn = String(n.part_no || '').trim();
  if (pn) {
    const byNo = state.parts.find((p) => String(p.part_no || '').trim() === pn
      || String(p.node_key || '').trim() === pn);
    if (byNo) return byNo;
  }
  const dn = String(n.drawing_no || '').trim();
  if (dn) {
    const byDrawing = state.parts.find((p) => String(p.drawing_no || '').trim() === dn);
    if (byDrawing) return byDrawing;
  }
  const nm = String(n.name || '').trim();
  if (!nm) return null;
  return state.parts.find((p) => String(p.name || '').trim() === nm) || null;
}

function findAsm(row) {
  const n = row.node || {};
  if (n.i != null) {
    const byIdx = state.assemblies[n.i];
    if (byIdx) return byIdx;
  }
  const nk = String(n.node_key || '').trim();
  if (nk) {
    const byKey = state.assemblies.find((a) => String(a.node_key || '').trim() === nk);
    if (byKey) return byKey;
  }
  const pn = String(n.part_no || n.code || '').trim();
  if (pn) {
    const byNo = state.assemblies.find((a) => [a.part_no, a.code, a.node_key]
      .some((v) => String(v || '').trim() === pn));
    if (byNo) return byNo;
  }
  const nm = String(n.name || '').trim();
  if (!nm) return null;
  return state.assemblies.find((a) => String(a.name || '').trim() === nm) || null;
}

function objectKey(o) {
  if (!o) return '';
  return String(o.node_key || o.part_no || o.code || o.name || '').trim();
}

function nextPartNo() {
  const used = new Set();
  state.parts.forEach((p) => { used.add(String(p.part_no || '')); used.add(String(p.node_key || '')); });
  state.assemblies.forEach((a) => { used.add(String(a.part_no || '')); used.add(String(a.node_key || '')); });
  let n = 1;
  while (used.has('NEW' + n)) n++;
  return 'NEW' + n;
}

function nextAsmName() {
  let n = state.assemblies.length + 1;
  const used = new Set(state.assemblies.map((a) => String(a.name || '')));
  while (used.has('新部件' + n)) n++;
  return '新部件' + n;
}

function nextAsmKey() {
  /* ★ 2026-11-28：不能用 assemblies.length+1 —— 删除/刷新后长度回退，
     会和历史 NEWA2/NEWA3 撞键，保存时按 node_key 归并 → 新部件被旧行吞掉。 */
  const used = new Set();
  [state.parts, state.assemblies, state.rows.map((r) => r.node)].forEach((arr) => {
    (arr || []).forEach((o) => {
      const k = objectKey(o);
      if (k) used.add(k);
    });
  });
  let n = 1;
  while (used.has('NEWA' + n)) n++;
  return 'NEWA' + n;
}

async function persistStructure(msg) {
  state.structuralDirty = true;
  renderBomSummary();
  renderBomTable();
  renderFlow();
  updateEditBar();
  toast(msg + '；确认后点「一次性保存」落库');
}

function insertLocalNode(node, parentRow, firstChild) {
  const parent = parentRow && parentRow.rid
    ? parentRow
    : state.rows.find((r) => r.node && r.node.type === 'product');
  const rid = 'n' + Date.now() + '_' + Math.floor(Math.random() * 1000);
  const row = {
    rid: rid, node: node, depth: parent ? parent.depth + 1 : 0,
    parentName: parent ? (parent.node.name || '') : '',
    ancestors: parent ? (parent.ancestors || []).concat(parent.rid) : [],
    productName: parent ? (parent.productName || parent.node.name || '') : String(node.name || ''),
    hasChildren: false, childrenCount: 0,
    // ★ 2026-11-28（用户实报「新增的部件/材料没有编辑背景色，找不到数据」）：
    //   这是尚未落库的新行；renderRow 用它给整行和可编辑控件上底色，直到保存/丢弃重载。
    isNew: true
  };
  if (!parent) { state.rows.push(row); return row; }
  let i = state.rows.indexOf(parent) + 1;
  // firstChild=true：紧贴宿主行插入（成为第一个子行）；false：插到宿主整棵子树之后。
  if (!firstChild) {
    while (i < state.rows.length && state.rows[i].ancestors.includes(parent.rid)) i++;
  }
  state.rows.splice(i, 0, row);
  return row;
}

function removeLocalRows(row) {
  if (!row) return;
  const isProduct = row.node && row.node.type === 'product';
  state.rows = state.rows.filter((r) => {
    if (r.rid === row.rid) return false;
    if (r.ancestors.includes(row.rid)) return false;
    if (isProduct && r.productName === row.node.name) return false;
    return true;
  });
}

function dupUnderHost(hostRow, keys) {
  /* ★ 2026-12-04（用户口径「重复得在前端页面限制，不允许加重复数据」）：
     ERP 标准 BOM 的主键是 (父货品, 子货品, 制程) —— 同一父下同一子件只能有一行，
     多一行推过去就报 PK_t_BOMD_BOMItem 重复键，整批回滚。原来是推到 ERP 才发现，
     现在挪到「加行/改名」当场拦。返回命中的已有行，没重复返回 null。 */
  const host = (hostRow && hostRow.node) || {};
  const hostName = String(host.name || '').trim();
  if (!hostName) return null;
  const want = new Set((keys || []).map((k) => String(k || '').trim()).filter(Boolean));
  if (!want.size) return null;
  return state.rows.find((r) => {
    const n = r.node || {};
    if (String(n.parent || '').trim() !== hostName) return false;
    return [n.code, n.part_no, n.node_key, n.name]
      .some((v) => want.has(String(v || '').trim()));
  }) || null;
}

function childHost(row) {
  /* ★ 2026-11-27（用户口径「在那一行加，就是那一行的父件，而不是跳到下面」）：
     新增行的父件 = 被点的那一行本身（产品行则挂产品、父名留空保持一级子件口径）。
     旧实现用 parentTarget(row) 取的是「上一级」，新材料被挂到祖父上，保存后整行
     掉到表尾 —— 这里统一改成以点击行为宿主。 */
  const n = (row && row.node) || {};
  const p = row ? findPart(row) : null;
  const isProduct = n.type === 'product' || n.kind === 'product';
  const lvl = Number(n.level || (p && p.level) || 1) || 1;
  return {
    isProduct: isProduct,
    parent: isProduct ? '' : String(n.name || (p && p.name) || ''),
    parent_key: isProduct ? null : (objectKey(n) || objectKey(p) || ''),
    level: lvl,
    product_prefix: String(n.product_prefix || (p && p.product_prefix) || ''),
    /* ★ 2026-11-28（用户实报「手工新增的部件/材料保存后看不到」）：
       这里**不能**回落到 state.data.product_name —— 那是「解析记录名/文件名」，
       而 build_tree 的分组键是 `product_prefix or product_name or __NOPREFIX__`：
       新增行带了这个记录名 → 自成一组 → 树里凭空多出一个同名的第二个「产品」，
       新增行躲在那里面，看起来就是「保存后不见了」。
       宿主本身没产品名时保持空串，与同组其他行一致，建树时自然归到同一个产品下。 */
    product_name: String(n.product_name || (p && p.product_name) || ''),
    label: (isProduct ? '产品' : '部件') + '「' + (n.name || '') + '」'
  };
}

function insertPartAtHost(node, hostRow) {
  /* 新行紧跟宿主插入（成为宿主的第一个子行），而不是追加到数组末尾 ——
     落库 seq 按数组顺序生成，位置对了刷新后就不会「跳下面」。 */
  const hostPart = hostRow ? (findPart(hostRow) || hostRow.node) : null;
  const idx = hostPart ? state.parts.indexOf(hostPart) : -1;
  if (idx >= 0) state.parts.splice(idx + 1, 0, node);
  else state.parts.push(node);
}

function flashNewRow(nodeKey) {
  /* 新加的行高亮 + 滚到视野中间，2.4s 后淡出；找不到行也不报错。 */
  if (!nodeKey) return;
  const row = state.rows.find((r) => r.node
    && String(r.node.node_key || '') === String(nodeKey));
  if (!row) return;
  const tr = document.querySelector('#bomTbody tr[data-rid="'
    + String(row.rid).replace(/"/g, '\\"') + '"]');
  if (!tr) return;
  tr.classList.add('row-new');
  try { tr.scrollIntoView({ block: 'center', behavior: 'smooth' }); } catch (e) { /* 老浏览器 */ }
  setTimeout(() => {
    /* ★ 2026-11-28：新增部件后把焦点落到「ERP类别」下拉，用户不用再找列。 */
    const sel = tr.querySelector('select[data-edit="sort_code"]');
    if (sel) { try { sel.focus({ preventScroll: true }); } catch (e2) { /* 老浏览器 */ } }
  }, 60);
  setTimeout(() => tr.classList.remove('row-new'), 2400);
}

async function addPartUnderRow(row, kind) {
  if (!row) return;
  const host = childHost(row);
  const no = nextPartNo();
  const isMat = kind === 'mat';
  /* ★ 2026-11-25（用户实报「新增材料名称/分类改不了」）：新增时就要按 kind 落身份，
     不能一律写成 kind:'part'。材料行要有 category='材料' + _selfmat，后端 _kind 才会
     认成 mat，材质列的「搜索物料库」也才会出现；否则它会是一条伪装成材料的部件。 */
  const name = isMat ? ('新增材料' + (state.parts.length + 1))
    : ('新增部件' + (state.parts.length + 1));
  const dup = dupUnderHost(row, [name]);
  if (dup) {
    toast('❌「' + host.label + '」下已有同名行「' + String((dup.node && dup.node.name) || name) + '」，不允许重复添加');
    return;
  }
  const node = {
    part_no: no, node_key: no, name: name, spec: '', material: '', qty: 1, usage: 0,
    usage_unit: isMat ? 'm2' : 'piece', make_type: isMat ? '外购' : '自制',
    type: 'assembly', kind: isMat ? 'mat' : 'part',
    category: isMat ? '材料' : '部件', _selfmat: isMat, is_material: isMat,
    /* ★ 2026-11-28（用户实报「手工新增的材料保存后看不到」）：
       后端 biz_selfmat_clean._is_auto_row 把「category=材料 且 _selfmat=True」当成
       上一轮自动派生的材质行，保存时整行剥离重派生 → 手工新增的空行被吃掉。
       人工新增行必须带 _manual_added 标记，派生层据此跳过剥离（见 biz_selfmat_clean）。 */
    _manual_added: true,
    parent: host.parent, parent_key: host.parent_key,
    _mat_of: isMat ? host.parent : '', _host_key: isMat ? host.parent_key : '',
    product_prefix: host.product_prefix, product_name: host.product_name,
    level: host.level + 1,
    note: '', processes: [], procs: [], processes_json: '[]'
  };
  insertPartAtHost(node, row);
  state.collapsed.delete(row.rid);      // 宿主被折叠时先展开，否则新行看不见
  insertLocalNode(node, row, true);
  await persistStructure('已在' + host.label + '下新增' + (isMat ? '材料' : '部件') + '「' + name + '」');
  flashNewRow(node.node_key);
}

async function addAsmUnderRow(row, payload) {
  if (!row) return;
  const host = childHost(row);
  const p = payload || {};
  const name = String(p.name || '').trim() || nextAsmName();
  const dup = dupUnderHost(row, [p.code, name]);
  if (dup) {
    toast('❌「' + host.label + '」下已有「' + String((dup.node && dup.node.name) || name)
      + '」，同一父件下不允许重复添加（ERP 标准 BOM 主键 = 父货品 + 子货品 + 制程）');
    return;
  }
  const sortCode = String(p.sort_code || p.sort_code_db || '').trim();
  const node = {
    code: String(p.code || name), name: name,
    node_key: nextAsmKey(), type: 'assembly',
    parent: host.parent, parent_key: host.parent_key,
    product_prefix: host.product_prefix, product_name: host.product_name,
    level: host.level + 1,
    qty: p.qty != null ? p.qty : 1,
    sort_code: sortCode,
    sort_code_db: sortCode,
    spec: String(p.spec || ''),
    net_l: p.net_l != null ? p.net_l : null,
    net_w: p.net_w != null ? p.net_w : null,
    net_h: p.net_h != null ? p.net_h : null,
    drawing_no: String(p.drawing_no || ''),
    make_type: String(p.make_type || '自制'),
    category: String(p.category || '部件'),
    note: String(p.note || ''),
    processes: [],
    /* ★ 2026-11-28：与新增材料同一口径 —— 人工新增行带标记，任何清理/派生层都要保留 */
    _manual_added: true
  };
  state.assemblies.push(node);
  state.collapsed.delete(row.rid);
  insertLocalNode(node, row, true);
  await persistStructure('已在' + host.label + '下新增部件「' + name + '」；请在「ERP类别」列选择分类，再点一次性保存落库');
  flashNewRow(node.node_key);
}

function processOwner(row) {
  const n = (row && row.node) || {};
  if (n.type === 'product' || n.type === 'project' || n.kind === 'product') return null;
  if (n.kind === 'asm' || (n.kind == null && n.type === 'assembly')) {
    const a = findAsm(row);
    if (a) return { kind: 'asm', obj: a, label: '部件' };
  }
  const p = findPart(row);
  if (p) return { kind: 'part', obj: p, label: isMaterialNode(n) ? '材料' : '部件' };
  return null;
}

function processNamePool() {
  const out = [];
  const push = (v) => {
    const s = String(v || '').trim();
    if (s && out.indexOf(s) < 0) out.push(s);
  };
  (state.parts || []).forEach((p) => procArrayOf(p).forEach((x) => push(x.name)));
  (state.assemblies || []).forEach((a) => procArrayOf(a).forEach((x) => push(x.name)));
  (state.rows || []).forEach((r) => procArrayOf(r.node).forEach((x) => push(x.name)));
  const d = state.data || {};
  (d.gap_processes || []).forEach(push);
  Object.keys(d.proc_prices || {}).forEach(push);
  return out.sort((a, b) => a.localeCompare(b, 'zh-CN'));
}

/* ★ 2026-11-25（用户实报「工序那也没法修改价格」）：工序单价现在能在弹窗里直接改。
   取价只认后端下发的 proc_prices（建树计价用的同一张价目表），前端不做任何换算。 */
function procPriceOf(name) {
  const pm = (state.data && state.data.proc_prices) || {};
  const k = String(name || '').trim();
  const hit = k ? pm[k] : null;
  const v = hit ? Number(hit.price) : 0;
  return Number.isFinite(v) && v > 0 ? v : 0;
}

// ★ 2026-11-30（用户口径「制程名称加一列」）：＋制程弹窗只按后端下发的
// process_routes（工序名 → routing_detail.process_category）显示，前端不推。
/* ★ 2026-12-04（用户口径「加工制程本阶、投料制程选父阶」）：
   树表两列各读各的：process_routes 是本阶加工制程；feed_route 是子件引用
   父阶哪道加工制程。投料下拉只能取父阶 process_routes，前端不提供新增。 */
function procRoutesOf(node) {
  const n = node || {};
  /* ★ 2026-12-04（用户口径「材料不会有加工制程也不能有」）：材料是采购件，
     本阶没有加工制程。后端已不下发，这里再兜一层：老缓存/老落库行也不会
     把制程画到材料行上；投料制程走 feed_route，不受影响。 */
  if (n.is_material || n.type === 'material' || String(n.category || '').trim() === '材料') return [];
  const raw = Array.isArray(n.process_routes) && n.process_routes.length
    ? n.process_routes : (Array.isArray(n.process_categories) ? n.process_categories : []);
  const out = [];
  raw.forEach((x) => {
    const v = String(x || '').trim();
    if (v && !out.includes(v)) out.push(v);
  });
  return out;
}

/* ★ 2026-12-06（用户口径「BOM 的加工制程和 BOR 加工制程不一样，两边得一致，
   BOM 的加工制程是对的」）：BOM 页「加工制程」列显示**本地规则制程名**
   （包装/焊接/五金落料+加工/管材落料/管材加工 = process_routes 原值），
   BOR 页「加工制程名」也直接落这个名字（bor_structure.mr_name），两边逐行同名。
   ERP 的工段名（深加工工段 = BLN06）只在推送时用，不再出现在页面列上。 */

function parentRowOf(row) {
  const ids = (row && row.ancestors) || [];
  const pid = ids[ids.length - 1];
  return pid ? (state.rows.find((r) => r.rid === pid) || null) : null;
}

function parentProcRoutesOf(row) {
  const p = parentRowOf(row);
  return p ? procRoutesOf(p.node) : [];
}

function procCategoryOf(name) {
  const map = (state.data && state.data.process_routes) || {};
  const k = String(name || '').trim();
  return k ? String(map[k] || '').trim() : '';
}

/* ★ 2026-12-04（加工制程 / 投料制程拆分）：
   弹窗从「投料制程选择器」只写 feed_route；候选只能取**父阶 process_routes**，
   不读全厂 route map，更不新增制程。保留弹窗只为兼容旧入口，主表格已用行内下拉。 */
function procRouteNames() {
  return parentProcRoutesOf((state.procModal && state.procModal.row) || null);
}

function procFeedOf(n) {
  return String((n || {}).feed_route || '').trim();
}

function renderProcModal() {
  const pm = state.procModal;
  if (!pm) return;
  const n = pm.row.node || {};
  const cur = procFeedOf(n);
  $('#procTitle').textContent = '投料制程 · ' + (n.name || '当前行');
  $('#procSub').textContent = (pm.owner.label || '部件')
    + (cur ? ' · 当前投料制程：' + cur : ' · 当前还没设投料制程')
    + (pm.readonly ? '；产品根只读' : '；只能选父阶已有加工制程');
  const sel = $('#procFeed');
  if (sel) {
    sel.innerHTML = ['<option value="">— 不设置 —</option>'].concat(procRouteNames().map((v) =>
      '<option value="' + esc(v) + '"' + (v === cur ? ' selected' : '') + '>' + esc(v) + '</option>'))
      .join('');
    sel.value = cur;
    sel.disabled = !!pm.readonly;
  }
  $('#procHint').textContent = pm.readonly
    ? '产品根投料制程只读' : '投料制程只能选父阶已有的加工制程，不能新增；保存后点底部「一次性保存」落库';
  const saveBtn = $('#procSave');
  if (saveBtn) saveBtn.textContent = pm.readonly ? '关闭' : '保存投料制程';
  const cancelBtn = $('#procCancel');
  if (cancelBtn) cancelBtn.style.display = pm.readonly ? 'none' : '';
}

function openProcessModal(row, add) {
  let owner = processOwner(row);
  let readonly = false;
  const n = row.node || {};
  if (!owner) {
    // 产品/项目根没有可回写的部件载体，但 packaging 工序仍应可点开查看
    if ((n.type === 'product' || n.type === 'project' || n.kind === 'product') && procArrayOf(n).length) {
      owner = { kind: 'readonly', obj: { procs: procArrayOf(n) }, label: '产品' };
      readonly = true;
    } else {
      toast('该行没有可编辑工序的部件记录');
      return;
    }
  }
  const oldProcs = procArrayOf(owner.obj).map((x) => ({ name: x.name, times: x.times }));
  const drafts = oldProcs.map((x) => ({ name: x.name, times: x.times }));
  if (add && !readonly) drafts.push({ name: '', times: 1 });
  state.procModal = { row: row, owner: owner, oldProcs: oldProcs, drafts: drafts, add: !!add && !readonly, readonly: readonly };
  renderProcModal();
  $('#procModal').classList.add('show');
  setTimeout(() => {
    const sel = $('#procFeed');
    if (sel && !readonly) sel.focus();
  }, 30);
}

function closeProcModal() {
  $('#procModal').classList.remove('show');
  state.procModal = null;
}

async function saveProcessModal() {
  const pm = state.procModal;
  if (!pm) return;
  if (pm.readonly) { closeProcModal(); return; }
  const sel = $('#procFeed');
  const feed = String((sel && sel.value) || '').trim();
  const n = pm.row.node || {};
  const owner = pm.owner.obj || {};
  const old = procFeedOf(n);
  if (feed === old) { closeProcModal(); toast('投料制程未变化'); return; }
  if (feed && !parentProcRoutesOf(pm.row).includes(feed)) {
    toast('投料制程只能从父阶已有的加工制程里选，不能新增');
    return;
  }
  n.feed_route = feed;
  owner.feed_route = feed;
  const mark = (o) => {
    if (!o) return;
    const set = new Set(o._edited_fields || []);
    set.add('feed_route');
    o._edited_fields = Array.from(set);
  };
  mark(n); mark(owner);
  renderBomSummary();
  renderBomTable();
  renderFlow();
  updateEditBar();
  closeProcModal();
  toast(feed ? '已选投料制程；点底部「一次性保存」落库'
    : '已清空投料制程；点底部「一次性保存」落库');
}

/* BOM 行 → BOR 货品键：BOR 的 g 就是 BOM 树的 node_key（取不到才退件号/编码/名称）。
   两边同一把键，「在 BOM 这一行加制程」才能落到 BOR 台账的同一个货品上。 */
function borGoodsKeyForRow(row) {
  const n = (row && row.node) || {};
  const wants = [n.node_key, n.part_no, n.erp_material_code, n.code, n.name]
    .map((v) => String(v || '').trim()).filter(Boolean);
  if (!wants.length) return '';
  const list = [];
  const walk = (g) => { list.push(g); (g.kids || []).forEach(walk); };
  ((state.bor.data && state.bor.data.tree) || []).forEach(walk);
  for (let i = 0; i < wants.length; i += 1) {
    const c = wants[i];
    const hit = list.find((g) => String(g.goods || '') === c
      || String(g.part_no || '') === c || String(g.code || '') === c
      || String(g.goods_name || '') === c);
    if (hit) return String(hit.goods || '');
  }
  return '';
}

/* ＋制程：切到 BOR 卡页 → 选中该货品 → 按下那边的「＋加工制程」。
   加工制程与工序只在 BOR 台账里编辑（2026-12-03 口径「加工制程和工序只能在 BOR 添加」），
   这里不重复造第二个弹窗。 */
async function gotoBorAddMr(row) {
  const n = (row && row.node) || {};
  if (isMaterialNode(n)) { toast('材料行不挂加工制程'); return; }
  if (state.bomView !== 'bor') setBomView('bor');
  await loadBorStructure(false);
  const gk = borGoodsKeyForRow(row);
  if (!gk) { toast('BOR 里没有这一行的货品，先在 BOR 页确认结构'); return; }
  state.bor.selG = gk;
  state.bor.selM = '';
  state.bor.collapsed.delete('g:' + gk);
  renderBorStructure(state.bor.data);
  // ★ 2026-12-05 晚：BOR 页的加行入口收敛成一个操作栏（选工序 → 带出制程），
  //   这里只把操作栏定位好、把焦点放到工序下拉，不再代点某个按钮。
  const sel = $('#borProcSel');
  if (sel) sel.focus();
  toast('已定位到「' + (n.name || gk) + '」：在工序下拉选一道，制程会自动带出');
}

/* ＋投料：只写 feed_route；候选严格取父阶已有的加工制程（弹窗内还会再拦一次）。 */
function addFeedToRow(row) {
  const n = (row && row.node) || {};
  const isAsm = n.kind === 'asm' || (n.kind == null && n.type === 'assembly');
  if (isAsm && !findAsm(row)) ensureAsmTargetForRow(row);
  if (!parentProcRoutesOf(row).length) {
    toast('父阶还没有加工制程，先在父阶加一道，再来选投料制程');
    return;
  }
  openProcessModal(row, false);
}

function subtreeFor(row) {
  const n = row.node || {};
  const kill = new Set();
  const addKey = (o) => { const k = objectKey(o); if (k) kill.add(k); };
  if (n.type === 'product') {
    const pf = String(n.product_prefix || '');
    return {
      parts: state.parts.filter((p) => String(p.product_prefix || '') === pf),
      asms: state.assemblies.filter((a) => String(a.product_prefix || '') === pf),
      productName: String(n.name || pf || '当前产品')
    };
  }
  const _isAsmNode = n.kind === 'asm' || (n.kind == null && n.type === 'assembly');
  const start = _isAsmNode ? findAsm(row) : findPart(row);
  if (!start) return null;
  addKey(start);
  if (start.name) kill.add(String(start.name));
  let changed = true;
  while (changed) {
    changed = false;
    state.assemblies.forEach((a) => {
      const k = objectKey(a);
      if (k && kill.has(k)) return;
      const pk = String(a.parent_key || a.parent || '');
      if (!pk || !kill.has(pk)) return;
      addKey(a);
      if (a.name) kill.add(String(a.name));
      changed = true;
    });
  }
  const parts = state.parts.filter((p) => {
    const k = objectKey(p);
    const pk = String(p.parent_key || p.parent || '');
    return (k && kill.has(k)) || (pk && kill.has(pk));
  });
  const asms = state.assemblies.filter((a) => {
    const k = objectKey(a);
    return (k && kill.has(k)) || (a === start);
  });
  return { parts, asms, productName: String(start.name || '') };
}

async function deleteRow(row) {
  const n = row.node || {};
  if (n.type === 'product') {
    const s = subtreeFor(row);
    if (!s || !s.parts.length) { toast('该产品下没有可删除的行'); return; }
    if (!window.confirm('删除产品「' + s.productName + '」？将一并删除该产品下 ' + s.parts.length + ' 行部件、' + s.asms.length + ' 行装配部件；保存后才落库。')) return;
    const ids = new Set(s.parts);
    const aid = new Set(s.asms);
    state.parts = state.parts.filter((p) => !ids.has(p));
    state.assemblies = state.assemblies.filter((a) => !aid.has(a));
    removeLocalRows(row);
    await persistStructure('已删除产品「' + s.productName + '」及其下级');
    return;
  }
  if (n.kind === 'asm' || (n.kind == null && n.type === 'assembly')) {
    const s = subtreeFor(row);
    if (!s) return;
    if (!window.confirm('删除部件「' + (n.name || '') + '」？将级联删除 ' + s.parts.length + ' 行下级部件、' + s.asms.length + ' 行装配部件；保存后才落库。')) return;
    const ids = new Set(s.parts);
    const aid = new Set(s.asms);
    state.parts = state.parts.filter((p) => !ids.has(p));
    state.assemblies = state.assemblies.filter((a) => !aid.has(a));
    removeLocalRows(row);
    await persistStructure('已删除部件「' + (n.name || '') + '」及其下级');
    return;
  }
  const part = findPart(row);
  if (!part) return;
  const s = subtreeFor(row);
  if (!window.confirm('删除部件「' + (part.name || '') + '」？' + (s && s.parts.length > 1 ? '将连带删除 ' + (s.parts.length - 1) + ' 个下级；' : '') + '保存后才落库。')) return;
  if (s) {
    const ids = new Set(s.parts);
    const aid = new Set(s.asms);
    state.parts = state.parts.filter((p) => !ids.has(p));
    state.assemblies = state.assemblies.filter((a) => !aid.has(a));
  } else {
    state.parts = state.parts.filter((p) => p !== part);
  }
  removeLocalRows(row);
  await persistStructure('已删除部件「' + (part.name || '') + '」');
}


function editTarget(row) {
  const n = (row && row.node) || {};
  if (n.kind === 'asm' || (n.kind == null && n.type === 'assembly' && n.type !== 'product')) {
    return findAsm(row);
  }
  return findPart(row);
}

/* 树上的部件行也必须有可回写的真实 assembly 记录；首次编辑时补一条结构记录，
   不复制子件、不改层级，之后名称/分类/编码/工序都落在该部件自己身上。 */
function ensureAsmTargetForRow(row) {
  const existing = findAsm(row);
  if (existing) return existing;
  const n = (row && row.node) || {};
  const asmRow = n.kind === 'asm'
    || (n.kind == null && n.type === 'assembly' && n.type !== 'product');
  if (!asmRow || n.type === 'product' || n.kind === 'product') return null;
  if (isMaterialNode(n)) return null;
  const name = String(n.name || '').trim();
  if (!name) return null;
  const key = String(n.node_key || n.part_no || name).trim();
  // 显式部件必须有非空 part_no：group_parts_by_assembly 会清理「空图号占位部件」，
  // 否则保存后这个部件又会被折叠回产品、编码消失。
  const stableNo = String(n.part_no || '').trim() || key;
  const asm = {
    name: name,
    part_no: stableNo,
    code: String(n.code || n.part_no || name).trim(),
    node_key: key,
    type: 'assembly',
    parent: String(n.parent || '').trim(),
    parent_key: n.parent_key || null,
    // 部件属于当前产品；不要写 product_name/product_prefix，
    // 否则建树会把它当第二个产品，原产品和部件被拆成两棵树。
    product_prefix: '',
    product_name: '',
    level: Number(n.level || (row.depth + 1) || 1),
    qty: Number(n.qty || 1),
    spec: String(n.spec || '').trim(),
    material: String(n.material || '').trim(),
    part_type: String(n.part_type || '').trim(),
    make_type: String(n.make_type || '自制').trim(),
    erp_material_code: '',
    erp_match_status: '',
    sort_code: String(n.sort_code || '').trim(),
    note: String(n.note || '').trim(),
    processes: []
  };
  state.assemblies.push(asm);
  state.structuralDirty = true;
  n.kind = 'asm';
  n.node_key = key;
  return asm;
}

/* 名称是树里的父级引用键：改名必须同步下级 parent / parent_key / 产品名，
   否则保存后树会按旧名字找不到父级。node_key 不改，保留行身份。 */
function renameReferences(target, oldName, newName) {
  const oldKey = objectKey(target);
  const oldCode = String(target.code || '');
  target.name = newName;
  if (oldCode && oldCode === oldName) target.code = newName;
  const newKey = objectKey(target);
  const isProduct = String(target.type || '') === 'product' || String(target.kind || '') === 'product';
  if (isProduct) target.product_name = newName;

  const all = [...(state.parts || []), ...(state.assemblies || [])];
  all.forEach((x) => {
    if (x === target) return;
    if (String(x.parent || '') === oldName) x.parent = newName;
    if (String(x._mat_of || '') === oldName) x._mat_of = newName;
    if (oldKey && String(x.parent_key || '') === oldKey) x.parent_key = newKey;
    if (oldKey && String(x._host_key || '') === oldKey) x._host_key = newKey;
    if (isProduct && String(x.product_name || '') === oldName) x.product_name = newName;
  });
  (state.rows || []).forEach((r) => {
    const n = r.node || {};
    if (String(n.parent || '') === oldName) n.parent = newName;
    if (String(n._mat_of || '') === oldName) n._mat_of = newName;
    if (oldKey && String(n.parent_key || '') === oldKey) n.parent_key = newKey;
    if (oldKey && String(n._host_key || '') === oldKey) n._host_key = newKey;
    if (String(r.parentName || '') === oldName) r.parentName = newName;
    if (isProduct && String(n.product_name || '') === oldName) n.product_name = newName;
  });
  if (isProduct && state.data) state.data.product_name = newName;
}

function setEdit(row, field, value) {
  let target = editTarget(row);
  // 部件行第一次编辑时补真实 assembly 记录；否则改编码/名称永远落不了库。
  if (!target) target = ensureAsmTargetForRow(row);
  const n0 = (row && row.node) || {};
  const isProductRow = n0.type === 'product' || n0.kind === 'product';
  if (!target && isProductRow && field === 'erp_material_code') {
    // ★ 2026-11-28（用户口径「ERP编号如果我手工输入，就按我手工输入的编号新增」）：
    //   合成产品节点没有 parts 行，不能走下面的部件记录；编码只存产品节点 +
    //   state.data.product_code，保存时由 saveBom 的 product 字段写 erp_bom_link。
    const val = value == null ? '' : String(value).trim();
    n0.erp_material_code = val;
    if (state.data) state.data.product_code = val;
    state.productDirty = true;
    state.structuralDirty = true;
    renderBomSummary();
    renderFlow();
    updateEditBar();
    return true;
  }
  if (!target) {
    toast('该行没有可落库的部件记录，不能修改：' + (row.node.name || ''));
    return false;
  }
  const val = value == null ? '' : String(value).trim();
  if (field === 'feed_route') {
    const allowed = parentProcRoutesOf(row);
    if (val && !allowed.includes(val)) {
      toast('投料制程只能从父阶已有的加工制程里选，不能新增');
      return false;
    }
  }
  const oldName = String(target.name || '');
  const oldValue = field === 'name' ? oldName
    : String(target[field] == null ? '' : target[field]).trim();
  if (field === 'name') {
    if (!val) {
      toast('名称不能为空');
      return false;
    }
    /* ★ 2026-12-04（用户口径「重复得在前端页面限制」）：改名也要查重 ——
       改成同一父件下已有子件的名字，推 ERP 一样撞 PK_t_BOMD_BOMItem。 */
    const _pname = String((row.node && row.node.parent) || target.parent || '').trim();
    if (_pname) {
      const _dup = state.parts.find((p) => p !== target
        && String(p.parent || '').trim() === _pname
        && String(p.name || '').trim() === val);
      if (_dup) {
        toast('❌ 父件「' + _pname + '」下已有同名「' + val + '」，不允许重名');
        return false;
      }
    }
    renameReferences(target, oldName, val);
    row.node.name = val;
  } else {
    target[field] = val;
    row.node[field] = val;
  }
  if (field === 'erp_material_code' && val) {
    /* ★ 2026-12-04（用户口径「重复得在前端页面限制」）：同一父件下两个子件填同一个
       ERP 号 → 推 ERP 必撞 PK_t_BOMD_BOMItem（主键 = 父货品 + 子货品 + 制程），
       整批回滚。BTT1174 那 6 组重复（不同部件落到同一材料档）就是在这里先拦。 */
    const _pn = String((row.node && row.node.parent) || target.parent || '').trim();
    const _dup = state.parts.find((p) => p !== target
      && String(p.parent || '').trim() === _pn
      && String(p.erp_material_code || '').trim() === val);
    if (_dup) {
      toast('❌ 父件「' + _pn + '」下「' + String(_dup.name || '') + '」已用 ERP 编号 ' + val
        + '，同一父件下同一子件只能有一行');
      return false;
    }
  }
  if (field === 'sort_code') {
    const opt = categoryOptionsFor(row.node).find((x) => String(x.code) === val);
    const nm = opt ? (opt.name || opt.code) : '';
    target.sort_name = nm;
    row.node.sort_name = nm;
    // 分类列只认 sort_code_db（库值）；手工改分类/分类库回填后必须同步，
    // 否则渲染仍读旧库值，用户看到的是“改了没反应”。
    target.sort_code_db = val;
    row.node.sort_code_db = val;
  }
  const base = oldValue;
  let e = state.edits.get(row.rid);
  if (!e) { e = { part: target, fields: {}, base: {} }; state.edits.set(row.rid, e); }
  if (!e.base) e.base = {};
  if (!Object.prototype.hasOwnProperty.call(e.base, field)) e.base[field] = base;
  if (e.base[field] === val) delete e.fields[field];
  else e.fields[field] = val;
  if (!Object.keys(e.fields).length) state.edits.delete(row.rid);
  renderBomSummary();
  renderFlow();
  updateEditBar();
  return true;
}

function updateEditBar() {
  const n = editFieldCount();
  const struct = !!state.structuralDirty;
  $('#bomEditCount').textContent = String(n + (struct ? 1 : 0));
  $('#bomEditBar').classList.toggle('show', n > 0 || struct);
  syncBomTableHeight();
  const bs = $('#bomStatus');
  if (bs) bs.textContent = state.data ? (n || struct ? '有修改' : '已读取') : '待校验';
}

/* ★ 2026-11-28（用户口径「树形表格的列头得冻结」）：表格滚动区高度按视口余量算。
   固定 max-height 在页面滚动时才生效，表头会先跟着页面滚走；这里让滚动发生在
   #bomTableScroll 内部（thead sticky 才有意义），并给上方编辑条留出实际高度。 */
function syncBomTableHeight() {
  const sc = $('#bomTableScroll');
  if (!sc || sc.hidden) return;
  if (state.bomView === 'bor') return;   // BOR 卡页藏了树表，量不到真实行高
  /* ★ 2026-11-28（用户口径「树形表格最少得显示二十条数据」）：按真实行高算出
     20 行 + 表头的高度作为下限；视口更高就再放大。高度不足时页面滚动，
     表格内部滚动时表头由 thead 的 sticky 冻结。 */
  const thead = $('#bomThead');
  const firstRow = sc.querySelector('#bomTbody tr');
  const headH = thead ? thead.getBoundingClientRect().height : 28;
  const rowH = firstRow ? firstRow.getBoundingClientRect().height : 30;
  const need20 = Math.round(headH + Math.max(24, rowH) * 20);
  const docTop = sc.getBoundingClientRect().top + (window.scrollY || 0);
  const avail = window.innerHeight - docTop - 16;
  sc.style.minHeight = need20 + 'px';
  sc.style.maxHeight = Math.max(need20, Math.round(avail)) + 'px';
}

function filteredRows() {
  let rows = state.rows;
  const q = state.query.trim().toLowerCase();
  if (q) {
    rows = rows.filter((r) => {
      const n = r.node || {};
      const hay = [n.name, n.drawing_no, n.part_no, n.spec, n.material, n.erp_material_code, n.sort_name, n.note, r.parentName]
        .join(' ').toLowerCase();
      return hay.includes(q);
    });
  }
  if (state.filter === 'gap') rows = rows.filter((r) => hasGap(r.node));
  else if (state.filter === 'product') rows = rows.filter((r) => (r.node.type || '') === 'product');
  else if (state.filter === 'assembly') rows = rows.filter((r) => (r.node.type || '') === 'assembly');
  else if (state.filter === 'material') rows = rows.filter((r) => isMaterialNode(r.node));
  else if (state.filter === 'proc') rows = rows.filter((r) => procArrayOf(r.node).length > 0);
  else if (state.filter === 'erp') rows = rows.filter((r) => ((r.node.gap_fields || []).some(
    (it) => it.field === 'erp_material_code' || it.field === 'sort_code')));
  else if (state.filter === 'price') rows = rows.filter((r) => ((r.node.gap_fields || []).some(
    (it) => it.kind === 'price') || !!((r.node.gap_flags || {}).missing_price)));
  if (!q && state.filter === 'all' && state.collapsed.size) {
    rows = rows.filter((r) => !r.ancestors.some((a) => state.collapsed.has(a)));
  }
  return rows;
}

function hasGap(node) {
  if (node && (node.gap_fields || []).length) return true;
  // ★ 2026-12-01：后端 decision 协议的 withheld/ambiguous/missing 也算未决，
  //   前端只读 withheld，不在本地推断状态。
  if (node && (node.withheld || []).length) return true;
  // 同物料合并后，被并入的那几行自身 gap_fields 清空了，但物料本身仍缺
  if (node && node.gap_merge_of) return true;
  const g = (node && node.gap_flags) || {};
  return !!(g.missing_erp || g.missing_price || g.cost_missing);
}

/* 同物料合并行：一次填写要落到该物料的所有行（后端 gap_merge.keys 是 node_key） */
function gapMergeRows(row) {
  const n = (row && row.node) || {};
  const mg = n.gap_merge || null;
  if (!mg || !(mg.keys || []).length) return [row];
  const keys = new Set((mg.keys || []).map((k) => String(k || '').trim()).filter(Boolean));
  const hits = (state.rows || []).filter((r) => keys.has(String((r.node || {}).node_key || '').trim()));
  return hits.length ? hits : [row];
}

function gapCell(row) {
  const n = row.node || {};
  const g = n.gap_flags || {};
  const items = n.gap_fields || [];
  /* ★ 2026-11-25：同一物料的多条材料行已按物料合并，被并入的那几行只标「并入 X」，
     不再各自挂一遍「缺 ERP 编码」—— 否则一张图上同一个物料能列十几条缺口。 */
  if (!items.length && n.gap_merge_of) {
    return '<span class="muted-cell">并入 ' + esc(n.gap_merge_of_name || n.gap_merge_of) + '</span>';
  }
  const labels = [];
  /* ★ 2026-12-01：先展示后端 decision 协议的 withheld/ambiguous/missing；
     这些不是“缺字段”，而是“读到了但证据不足/多候选/图纸没给”，语义不同。 */
  const holds = (n.withheld || []).filter((it) => it && it.status && it.status !== 'accepted');
  if (holds.length) {
    holds.slice(0, 2).forEach((it) => {
      const why = [it.reason, (it.candidates || []).slice(0, 3)
        .map((c) => c.template_id || c.name || c.text || '').filter(Boolean).join('、')]
        .filter(Boolean).join('；');
      labels.push('<span class="tag hold"' + (why ? ' title="' + esc(why) + '"' : '')
        + '>待确认 ' + esc(it.field || '行') + '</span>');
    });
    if (holds.length > 2) {
      labels.push('<span class="tag hold">+' + (holds.length - 2) + '</span>');
    }
    if (items.length) {
      const gapTip = items.map((it) => '缺' + (it.short || it.label)).join('、');
      labels.push('<span class="tag miss" title="' + esc(gapTip) + '">缺' + items.length + '</span>');
    }
  } else {
    /* ★ 2026-11-25（用户实报「异常提示列太宽，缩进、只显示一两项」）：
       旧实现最多列 4 个 chip + 「等 N 项」+ 完整 gap_reason，同一行能堆成 8~9 个，
       竖着把这一列撑到三行高、横向也吃满列宽。改为**只显示前 2 项 + 剩余计数**，
       剩余明细与 gap_reason 全部收进 title（悬停可看全文），行内保持单行高度。 */
    items.slice(0, 2).forEach((it) => {
      labels.push('<span class="tag miss">缺' + esc(it.short || it.label) + '</span>');
    });
    if (items.length > 2) {
      const restTip = items.slice(2).map((it) => '缺' + (it.short || it.label)).join('、');
      labels.push('<span class="tag miss" title="' + esc(restTip) + '">+' + (items.length - 2) + '</span>');
    }
  }
  const mg = n.gap_merge || null;
  if (!items.length && !holds.length) {
    if (g.missing_erp) labels.push('<span class="tag miss">缺ERP</span>');
    if (g.missing_price) labels.push('<span class="tag miss">缺单价</span>');
    if (g.cost_missing) labels.push('<span class="tag miss">缺成本</span>');
  }
  if (!labels.length) return '<span class="muted-cell">—</span>';
  const tipParts = [];
  if (holds.length) {
    tipParts.push('待确认：' + holds.map((it) => {
      const cands = (it.candidates || []).slice(0, 3).map(
        (c) => c.template_id || c.name || c.text || '').filter(Boolean);
      return (it.field || '行') + (it.reason ? '（' + it.reason + '）' : '')
        + (cands.length ? ' 候选：' + cands.join('、') : '');
    }).join('；'));
  }
  if (mg && mg.count > 1) tipParts.push('同物料 ' + (mg.count || 0) + ' 行（一次填写落到全部）');
  if (n.gap_reason) tipParts.push(String(n.gap_reason));
  const ev = (n.source_evidence || []).slice(0, 2).map((it) => {
    if (!it) return '';
    const txt = it.text || it.quote || it.block_name || '';
    const bb = Array.isArray(it.bbox) && it.bbox.length === 4
      ? ' [' + it.bbox.map((v) => Number(v).toFixed(0)).join(',') + ']' : '';
    return (txt || it.source || '证据') + bb;
  }).filter(Boolean);
  if (ev.length) tipParts.push('证据：' + ev.join('；'));
  if (items.length > 2 && !holds.length) tipParts.unshift(items.map((it) => '缺' + (it.short || it.label)).join('、'));
  const tip = tipParts.length ? ' title="' + esc(tipParts.join('｜')) + '"' : '';
  return '<div class="bom-gap-cell"' + tip + '>' + labels.join(' ')
    + '<a class="gap-link" data-fix="all">处理</a></div>';
}

function normalizeProcList(src) {
  let arr = [];
  if (Array.isArray(src)) arr = src;
  else if (typeof src === 'string') {
    const s = src.trim();
    if (s.startsWith('[')) {
      try { arr = JSON.parse(s) || []; } catch (e) { arr = []; }
    } else if (s) {
      arr = s.split(/[·、,，/|;；\n]+/).map((x) => x.trim()).filter(Boolean);
    }
  }
  return arr.map((it) => {
    const name = typeof it === 'string' ? it : String((it && it.name) || '').trim();
    let times = typeof it === 'object' && it ? Number(it.times) : 1;
    if (!Number.isFinite(times) || times < 1) times = 1;
    return { name: name, times: Math.max(1, Math.round(times)) };
  }).filter((it) => it.name);
}

function procArrayOf(node) {
  const n = node || {};
  let arr = normalizeProcList(n.procs);
  if (!arr.length) arr = normalizeProcList(n.processes);
  if (!arr.length) arr = normalizeProcList(n.processes_json);
  /* ★ 2026-11-25：派生材料行的工序只在 display_procs（后端渲染好的）里，procs 是空的。
     不兜这一层，「补缺口」会把每条封边条都当成「没填工序」再列一遍。 */
  if (!arr.length) arr = normalizeProcList(n.display_procs);
  return arr;
}

function procTextFrom(procs) {
  return (procs || []).map((p) => p.name + '×' + p.times).join(' / ');
}

function procText(node) {
  const ps = procArrayOf(node);
  return ps.length ? procTextFrom(ps) : '—';
}

/* ★ 2026-11-25（用户口径「我在列头支持调整和拖动宽度即可」）：
   BOM 表列宽拖动 —— 表头右边缘一条 9px 热区，按住左右拖即改该列宽度；
   宽度存 localStorage（wb_bom_colw:v1），重开页面/切记录都保留。
   口径：仅前端渲染宽度，不参与任何业务计算。 */
const COL_W_STORE = 'wb_bom_colw:v1';

function colWidths() {
  if (!state.colWidths) {
    try { state.colWidths = JSON.parse(localStorage.getItem(COL_W_STORE) || '{}') || {}; }
    catch (e) { state.colWidths = {}; }
  }
  return state.colWidths;
}

function colW(c) {
  const w = Number(colWidths()[c.key]);
  return (Number.isFinite(w) && w >= 44) ? Math.round(w) : c.width;
}

function applyBomTableWidth() {
  const tbl = $('#bomTable');
  if (!tbl) return;
  const total = COLUMNS.reduce((a, c) => a + colW(c), 0);
  tbl.style.width = total + 'px';
  tbl.style.minWidth = total + 'px';
  applyBomFullBtn();
}

/* ★ 2026-12-05 晚（用户口径「100%改成全屏，这个是放大全屏，不是放大字体，理解冲突了」）：
   上一版做成了 CSS zoom（字和格子一起放大），理解错了。要的是**表格铺满屏幕**：
   给当前卡页的表格滚动容器挂 `.wb-table-full`（fixed + inset:0），字号 / 列宽 / 行高一律不动。
   两张表各管各的 —— BOM 页 #bomTableScroll，BOR 页 #borSheetScroll，同时只允许一张占满。 */
const BOM_FULL_SELS = ['#bomTableScroll', '#borSheetScroll'];

function bomFullTarget() {
  return state.bomView === 'bor' ? $('#borSheetScroll') : $('#bomTableScroll');
}

function bomIsFull() {
  const t = bomFullTarget();
  return !!(t && t.classList.contains('wb-table-full'));
}

function applyBomFullBtn() {
  const btn = $('#btnTreeFull');
  const on = bomIsFull();
  if (btn) {
    btn.textContent = on ? '⛶ 退出全屏' : '⛶ 全屏';
    btn.classList.toggle('on', on);
    btn.title = on ? '退出全屏（Esc 同效）' : '表格全屏 / 退出全屏（不改字号与列宽）';
  }
  // 全屏后工具栏被表格盖住，退出入口只剩这颗浮层按钮
  const exit = $('#btnBomFullExit');
  if (exit) exit.hidden = !on;
}

function closeBomFull() {
  BOM_FULL_SELS.forEach((sel) => { const el = $(sel); if (el) el.classList.remove('wb-table-full'); });
  document.body.classList.remove('wb-table-full-on');
  applyBomFullBtn();
}

function toggleBomFull() {
  const t = bomFullTarget();
  if (!t) return;
  const on = !t.classList.contains('wb-table-full');
  // 同一时刻只允许一张表占满：先收掉另一张，再给当前这张挂上
  BOM_FULL_SELS.forEach((sel) => { const el = $(sel); if (el && el !== t) el.classList.remove('wb-table-full'); });
  t.classList.toggle('wb-table-full', on);
  document.body.classList.toggle('wb-table-full-on', on);
  applyBomFullBtn();
}

document.addEventListener('keydown', (e) => {
  if (e.key === 'Escape' && bomIsFull()) closeBomFull();
});

/* 表头列宽拖拽：pointerdown 命中 .col-rz → 跟手改 col/th 宽度，松手落 localStorage */
let _colDrag = null;
document.addEventListener('pointerdown', (e) => {
  const h = (e.target && e.target.closest) ? e.target.closest('.col-rz') : null;
  if (!h) return;
  const key = h.getAttribute('data-col');
  const th = h.closest('th');
  const cg = $('#bomColgroup');
  if (!key || !th || !cg) return;
  const idx = Array.prototype.indexOf.call($('#bomThead').children, th);
  e.preventDefault();
  e.stopPropagation();
  _colDrag = { key: key, th: th, col: cg.children[idx], startX: e.clientX,
               startW: th.getBoundingClientRect().width };
  document.body.style.cursor = 'col-resize';
  document.body.style.userSelect = 'none';
}, true);

document.addEventListener('pointermove', (e) => {
  if (!_colDrag) return;
  e.preventDefault();
  const w = Math.max(44, Math.min(1400, Math.round(_colDrag.startW + (e.clientX - _colDrag.startX))));
  _colDrag.th.style.width = w + 'px';
  if (_colDrag.col) _colDrag.col.style.width = w + 'px';
  colWidths()[_colDrag.key] = w;
  applyBomTableWidth();
}, true);

document.addEventListener('pointerup', () => {
  if (!_colDrag) return;
  _colDrag = null;
  document.body.style.cursor = '';
  document.body.style.userSelect = '';
  try { localStorage.setItem(COL_W_STORE, JSON.stringify(colWidths())); } catch (e) {}
}, true);

/* --------------------------------------------------------------------------
   ★ 2026-12-03（用户口径「BOM结构确认和BOR结构确认分两个卡页」）
   ③页结构确认拆两个卡页：'bom' = 产品→部件→材料（原树表，可编辑）；
   'bor' = 父阶货品→制程/工序（只读）。BOR 数据由后端 /api/erp/bor_structure
   按 push_std_bor 同一条构造链算好，前端只渲染；每父阶只有第一条制程会真的
   推上 ERP（后端 push 标记），其余行只供确认。
   -------------------------------------------------------------------------- */
function setBomView(v, opt) {
  state.bomView = v === 'bor' ? 'bor' : 'bom';
  // 切卡页先退出全屏：占满屏幕的是上一张表，留着会挡住新卡页
  closeBomFull();
  if (state.bomView === 'bom') closeBomStats();
  applyBomView();
  if (state.bomView === 'bor') loadBorStructure(!!(opt && opt.force));
  applyBomFullBtn();
}

// 隐藏/恢复用 inline display，与 showBomStatsPanel 同一套做法：
// `.bor-panel[hidden]` 会被页面其它 display 规则压住（实测汇总面板踩过）。
function applyBomView() {
  const bor = state.bomView === 'bor';
  // 分类汇总面板打开时也算「树表不可见」，否则 renderAll 会把树表重新显示出来、和面板叠在一起
  const stats = $('#bomStatsModal');
  const hideTree = bor || !!(stats && stats.classList.contains('on'));
  $$('[data-bom-view]').forEach((b) => b.classList.toggle('on', b.dataset.bomView === state.bomView));
  ['#bomTableScroll', '#bomEditBar', '#bomTableFoot', '#bomAiDropBar'].forEach((sel) => {
    const el = $(sel);
    if (el) el.style.display = hideTree ? 'none' : '';
  });
  const panel = $('#borPanel');
  if (panel) {
    panel.hidden = !bor;
    panel.style.display = bor ? 'flex' : 'none';
  }
  // BOR 那组按钮和 BOM 按钮占同一行工具栏，按页签切换
  const _borAct = $('#borActions');
  if (_borAct) _borAct.style.display = bor ? 'flex' : 'none';
  // BOM 专属操作（折叠/列序/新增材料/新增部件/搜索）在 BOR 卡页没有意义
  ['#btnTreeCollapse', '#btnTreeFoldSel', '#btnTreeResetCols', '#treeSearchBox',
    '#btnTreeAddMat', '#btnTreeAddAsm'].forEach((sel) => {
    const el = $(sel);
    if (el) el.style.display = bor ? 'none' : '';
  });
  // ★ 2026-12-05 晚（用户口径「点 BOR 结构确认，截图红框位置隐藏」）：
  //   红框那条是整条 BOM 工具栏（搜索 / 筛选 / 缺口 / 导出 / 版本 / 订单号）。
  //   订单号与版本都是 BOM 侧的事，BOR 页把它们整条收起，不再逐块遮 —— 逐块遮会留下空条。
  const bomTb = document.querySelector('.bom-toolbar');
  if (bomTb) bomTb.style.display = bor ? 'none' : '';
}

/* ★ 2026-12-04（用户口径「选图纸少了读取 BOR」）：只填 BOR 缓存，不碰表格/不弹遮罩。
   之后 loadBorStructure 命中 state.bor.key+data 直接渲染，BOR 卡页等于零等待。 */
async function warmBor(key) {
  if (!key || (state.bor.key === key && state.bor.data)) return;
  try {
    const r = await API.borStructure(key);
    if (state.key !== key) return;
    if (r && r.ok !== false) {
      if (state.bor.key !== key) { state.bor.del = new Set(); state.bor.selG = ''; state.bor.selM = ''; }
      state.bor.data = r;
      state.bor.key = key;
      state.bor.error = '';
      if (state.bomView === 'bor') renderBorStructure(r);
    }
  } catch (e) { /* 预热失败不提示：进 BOR 卡页时还会按正常路径请求一次 */ }
}

async function loadBorStructure(force) {
  const key = state.key;
  const tbody = $('#borTbody');
  if (!key) {
    state.bor.data = null;
    state.bor.key = '';
    state.bor.del = new Set();
    if (tbody) tbody.innerHTML = '<tr><td colspan="16" class="gap-fix-empty">请先选择并读取一张图纸</td></tr>';
    return;
  }
  if (!force && state.bor.key === key && state.bor.data) { renderBorStructure(state.bor.data); return; }
  const seq = ++state.bor.seq;
  state.bor.key = key;
  state.bor.error = '';
  state.bor.data = null;
  state.bor.del = new Set();
  state.bor.selG = '';
  state.bor.selM = '';
  state.bor.foldedOnce = false;     // 换图/刷新：折叠一次重来一遍
  if (tbody) tbody.innerHTML = '<tr><td colspan="16" class="gap-fix-empty">正在读 BOR 台账…</td></tr>';
  // ★ 2026-12-03 晚（用户实报「工序没法下拉搜索」）：工序候选来自规则页同一份基础资料
  //   （工序库 items + process_routes），首次进 BOR 拉一次，之后复用缓存；失败则退化为手输。
  // ★ 2026-12-04：抽成 ensureBorRefs —— 下拉要用的制程/工序主数据可能在这一步失败，
  //   点「＋制程 / ＋工序」时还能再补拉一次，不至于第一次没拉到就永远是输入框。
  await ensureBorRefs();
  try {
    const r = await API.borStructure(key);
    if (seq !== state.bor.seq) return;
    state.bor.data = r || null;
    if (r && r.ok === false) state.bor.error = r.msg || r.error || '读取 BOR 结构失败';
  } catch (e) {
    if (seq !== state.bor.seq) return;
    state.bor.error = (e && e.message) || String(e);
  }
  if (seq !== state.bor.seq) return;
  renderBorStructure(state.bor.data);
}

/* ★ 2026-12-05（用户口径「BOR 三分屏改成多维树形表格、相同内容合并、Excel 格式、
   补加工顺序号」）：一张表三层维度 —— 货品（名称/规格/数量）→ 加工制程（码/名/流程单价）
   → 工序（顺序号/工序号/工序名/次数/单价/金额/说明）。
   · 展平与顺序号由后端 flat 下发，前端不排序、不乘价、不汇总；
   · 前端只做两件布局事：按 g / m 把连续同值的行纵向合并、折叠后重算合并；
   · 行身份用后端挂的 m._mk / p._pk（新增行 id=0 也不会撞），DOM 靠它回写 tree。
   · 2026-12-04 的三分屏（pane1 树 / pane2 制程 / pane3 工序）实现已整体下线。 */
function borNodeIndex() {
  const byMk = {};
  const byPk = {};
  const byG = {};
  /* 加工顺序号：按「制程 children 数组位置」现算，不看后端下发的 seq。
     本地增/删工序后 children 会增删，数组次序就是唯一口径 → 序号永远 1..n 连续，
     不会出现删中间一行后 1/3/4 跳号（后端 seq 也是按 children 枚举的，两边同源）。 */
  const seqOf = {};
  const walk = (g) => {
    byG[String(g.goods || '')] = g;
    (g.children || []).forEach((m) => {
      if (m._mk) byMk[m._mk] = m;
      (m.children || []).forEach((p, i) => {
        if (p._pk) { byPk[p._pk] = p; seqOf[p._pk] = i + 1; }
      });
    });
    (g.kids || []).forEach(walk);
  };
  ((state.bor.data && state.bor.data.tree) || []).forEach(walk);
  return { byMk: byMk, byPk: byPk, byG: byG, seqOf: seqOf };
}

/* 折叠后可见的行：折叠货品只留它第一行，折叠制程只留它的首行（标题行留着，
   否则整块消失、看不出这里还有一道制程）。 */
function borVisibleRows() {
  const rows = (state.bor.data && state.bor.data.flat) || [];
  const seen = {};
  const out = [];
  rows.forEach((r) => {
    const gk = String(r.g || '');
    const first = !seen[gk];
    if (first) seen[gk] = 1;
    if (!first && state.bor.collapsed.has('g:' + gk)) return;
    if (r.m && state.bor.collapsed.has('m:' + r.m)) {
      const isHead = r.kind === 'mr' || Number(r.seq) === 1;
      if (!isHead) return;
    }
    out.push(r);
  });
  return out;
}

/* 合并跨度：只对「当前可见」的连续行计数，折叠后自动收缩。 */
function borSpanPlan(rows) {
  const gSpan = {};
  const mSpan = {};
  const gFirst = {};
  const mFirst = {};
  rows.forEach((r, i) => {
    const gk = String(r.g || '');
    gSpan[gk] = (gSpan[gk] || 0) + 1;
    if (gFirst[gk] === undefined) gFirst[gk] = i;
    if (r.m) {
      mSpan[r.m] = (mSpan[r.m] || 0) + 1;
      if (mFirst[r.m] === undefined) mFirst[r.m] = i;
    }
  });
  return { gSpan: gSpan, mSpan: mSpan, gFirst: gFirst, mFirst: mFirst };
}

/* 制程/工序候选共用的主数据：进程内只拉一次，失败不写死缓存（下次点按钮还能重试）。
   ★ 2026-12-04：原来只在 openBor 里拉一次、失败静默吞掉，结果下拉永远空着只剩手输。 */
let _borRefsP = null;
function ensureBorRefs() {
  if ((rulesState.refs.procs || []).length) return Promise.resolve();
  if (_borRefsP) return _borRefsP;
  _borRefsP = API.craftRuleOptions().then((d) => {
    rulesState.refs.procs = (d && d.items) || [];
    rulesState.refs.routes = (d && d.routes) || [];
    rulesState.refs.processRoutes = (d && d.process_routes) || {};
    rulesState.refs.prices = (d && d.prices) || {};
  }).catch(() => { /* 下一次调用再试 */ }).then(() => { _borRefsP = null; });
  return _borRefsP;
}

/* 制程下拉候选：①本台账里已经用过的制程（带 ERP 码，选它就能复用同一个 BLN 码）
   ②规则页那份制程主数据（没码，选了就是新增待建码）。同名只留一条，有码的优先。
   ★ 2026-12-04（用户口径「新增的加工制程无法下拉选择」）：BOR 之前只有手打输入框，
     连本图已有的「包装工段/深加工工段」都选不到；这里把两份来源合起来当选项。 */
function borMrCands() {
  const out = [];
  const at = {};
  const put = (name, code) => {
    const n = String(name || '').trim();
    if (!n) return;
    const c = String(code || '').trim();
    const i = at[n];
    if (i === undefined) { at[n] = out.length; out.push([n, c]); return; }
    if (c && !out[i][1]) out[i][1] = c;
  };
  const walk = (list) => {
    (list || []).forEach((g) => {
      (g.children || []).forEach((m) => put(m.mr_name || m.mr, m.mr));
      walk(g.kids);
    });
  };
  walk((state.bor.data && state.bor.data.tree) || []);
  try {
    (ruleRouteOptions('') || []).forEach((o) => put(o[0], ''));
  } catch (e) { /* 规则页主数据没加载：只用台账里已有的 */ }
  return out;
}

/* ★ 2026-12-05 晚（用户口径「新增加工制程同时可以加工序，本质是选工序带出来制程」）：
   三级反查 —— 工序 → 工序类别 → 加工制程名。
   BOR 的制程名是 ERP 口径「深加工工段 / 包装工段」，工序库的类别是「深加工 / 包装」，
   比对前先削掉「工段 / 制程」后缀；这道映射跟规则页 2026-11-30 的口径是同一套。 */
function borMrTail(name) {
  return String(name || '').trim().replace(/(工段|制程)$/, '');
}

/* 工序属于哪个类别：规则主数据里一道工序可能归多个类别，取第一个当主制程。
   主数据没这条时退到台账反查 —— 这道工序在本图里已经挂在某道制程下，那就是它的类别。
   （否则选一道已有工序会被判成「未归制程」，落到默认制程里，跟表格里的既有结构打架。） */
function borProcCatOf(procName) {
  const nm = String(procName || '').trim();
  if (!nm) return '';
  const hit = (rulesState.refs.procs || []).find((x) => String(x.name || '').trim() === nm);
  if (hit) {
    const list = (Array.isArray(hit.categories) ? hit.categories : [])
      .concat(hit.category ? [hit.category] : [])
      .map((c) => String(c || '').trim()).filter(Boolean);
    if (list.length) return list[0];
  }
  let cat = '';
  const walk = (g) => {
    (g.children || []).forEach((m) => {
      if ((m.children || []).some((p) => String(p.proc || '').trim() === nm)) {
        cat = borMrTail(m.mr_name) || cat;
      }
    });
    (g.kids || []).forEach(walk);
  };
  ((state.bor.data && state.bor.data.tree) || []).forEach(walk);
  return cat;
}

/* 工序下拉按制程分组：label 用台账里真实的制程名，没建过码的退类别名。
   这样「选哪道工序」本身就说明了「会落到哪道制程」，不用先选制程。
   两份来源：① 规则主数据（全量工序库）② 台账里已经用过的工序 ——
   ② 是兜底：主数据没拉到时，至少能把已有工序复用到别的货品上。 */
function borProcGroups() {
  const cands = borMrCands();
  const labelOf = (cat) => {
    const hit = cands.find((c) => borMrTail(c[0]) === cat);
    return hit ? hit[0] : (cat || '未归制程');
  };
  const groups = {};
  const used = {};
  const put = (nm, key) => {
    const n = String(nm || '').trim();
    if (!n || used[n]) return;
    used[n] = 1;
    (groups[key] = groups[key] || []).push(n);
  };
  (rulesState.refs.procs || []).forEach((x) => put(x.name, labelOf(borProcCatOf(x.name))));
  const walk = (g) => {
    (g.children || []).forEach((m) => (m.children || []).forEach((p) => put(p.proc, m.mr_name || '未归制程')));
    (g.kids || []).forEach(walk);
  };
  ((state.bor.data && state.bor.data.tree) || []).forEach(walk);
  return groups;
}

/* 操作栏：货品下拉（按树顺序、层级缩进）+ 工序下拉（按制程分组）。
   每次重渲染都调它，保证下拉永远等于当前树，而不是开页那一刻的快照。 */
function borFillOps() {
  const gsel = $('#borGoodsSel');
  const psel = $('#borProcSel');
  if (!gsel || !psel) return;
  const list = [];
  const walk = (g, d) => { list.push([String(g.goods || ''), g, d]); (g.kids || []).forEach((k) => walk(k, d + 1)); };
  ((state.bor.data && state.bor.data.tree) || []).forEach((g) => walk(g, 0));
  const curG = String(state.bor.selG || '');
  gsel.innerHTML = list.map(([k, g, d]) => {
    const tag = g.is_product ? '产品 · ' : (g.material ? '材料 · ' : '部件 · ');
    return '<option value="' + esc(k) + '"' + (k === curG ? ' selected' : '') + '>'
      + new Array(d + 1).join('　') + esc(tag + (g.goods_name || k)) + '</option>';
  }).join('');
  if (!list.length) gsel.innerHTML = '<option value="">（先读 BOR 台账）</option>';
  const groups = borProcGroups();
  const keys = Object.keys(groups);
  const curP = String(psel.value || '');
  // 选项签名没变就不重建：点行/折叠会频繁重渲染，重建会把正在展开的下拉打断
  const sig = keys.map((k) => k + ':' + groups[k].join(',')).join('|');
  if (psel.dataset.sig !== sig) {
    psel.innerHTML = '<option value="">选工序…</option>' + keys.map((k) => '<optgroup label="' + esc(k) + '">'
      + groups[k].map((n) => '<option value="' + esc(n) + '">' + esc(n) + '</option>').join('') + '</optgroup>').join('');
    psel.dataset.sig = sig;
  }
  if (curP && Array.prototype.some.call(psel.options, (o) => o.value === curP)) psel.value = curP;
  else psel.value = '';
  const btn = $('#btnBorAddByProc');
  if (btn) btn.disabled = !curG || !psel.value;
}

/* ② 加工制程行：一行一道制程（名称/顺序/单价/加工价/启用/状态）。
   ★ 2026-12-04（用户口径「加工制程没有次数，最多统计工序次数」）：
     次数只在工序上，制程行不再有这一格；制程加工价 = 该制程下 Σ(工序次数 × 单价)，后端算。
   ★ 2026-12-04（用户口径「新增的加工制程无法下拉选择」）：新增行改成制程下拉。 */
function borMrSelect(m) {
  const cur = String(m.mr_name || '').trim();
  const cands = borMrCands();
  if (!cands.length) {
    // 一份候选都没有（台账空 + 规则主数据没加载）：退化成可输入，不能把新增入口堵死
    return '<input class="gap-input" data-bor-f="mr_name" placeholder="制程名"'
      + ' value="' + esc(cur) + '" style="width:100%">';
  }
  if (cur && !cands.some((c) => c[0] === cur)) cands.push([cur, String(m.mr || '')]);
  return '<select class="gap-input bor-mr-sel" data-bor-f="mr_name" style="width:100%">'
    + '<option value="">选制程…</option>'
    + cands.map((c) => '<option value="' + esc(c[0]) + '" data-mr="' + esc(c[1]) + '"'
      + (c[0] === cur ? ' selected' : '') + '>' + esc(c[0]) + (c[1] ? '' : '（未建码）') + '</option>').join('')
    + '</select>';
}

/* 加工制程那 3 格（制程码 / 制程名 / 流程单价），纵向合并到该制程的所有工序行。
   ★ Excel 口径：这三格一个制程只有一份值，所以只在制程首行输出、带 rowspan。
   ★ 新增制程（id=0）制程名给下拉（borMrSelect，候选取台账已有 + 规则主数据）。 */
function borMrCells(m, span, mk) {
  const isNew = Number(m.id || 0) <= 0;
  const code = String(m.mr || '').trim();
  const codeCell = code && !code.startsWith('M:')
    ? '<span class="bor-code" title="ERP 制程码">' + esc(code) + '</span>'
    : '<span class="cell-readonly" title="这道制程还没建 ERP 码">' + (isNew ? '待建码' : '—') + '</span>';
  const nameCell = isNew
    ? borMrSelect(m)
    : '<b title="' + esc(m.mr_name || m.mr || '') + '">' + esc(m.mr_name || m.mr || '—') + '</b>';
  const fold = '<button class="level-toggle bor-toggle" type="button" data-bor-toggle="m:' + esc(mk) + '"'
    + ' title="收起/展开这道制程的工序">'
    + (state.bor.collapsed.has('m:' + mk) ? '＋' : '−') + '</button>';
  return '<td rowspan="' + span + '" class="bor-mr-code">' + codeCell + '</td>'
    + '<td rowspan="' + span + '" class="bor-mr-name">' + fold + nameCell + '</td>'
    + '<td rowspan="' + span + '" class="num">'
    + '<input class="gap-input" type="number" step="0.01" data-bor-f="unit_price" data-mk="' + esc(mk) + '"'
    + ' value="' + Number(m.unit_price || 0).toFixed(2) + '" style="width:100%"'
    + ' title="这道制程的流程单价"></td>';
}

/* 工序候选：直接复用规则页那套按加工制程过滤的逻辑（工序库 categories +
   process_routes 别名），不另造一份。
   ★ 2026-12-03 晚（用户实报「工序没法下拉搜索且得按加工制程过滤」）：
     · BOR 的制程名是 ERP 口径「包装工段 / 试装工段」，工序类别是「包装 / 试装」，
       先把「工段 / 制程」后缀削掉再比；
     · 有归本制程的工序时，只给这些候选，别把「未归制程」的一堆混进来；
       一条都没归（主数据稀疏）才退回全量，否则直接选不到。
   ★ 2026-12-04（用户口径「新增的工序无法下拉选择」）：datalist 在窄格子里点不出来，
     改成原生 select（选项带名字），候选仍由所属制程决定。 */
function borProcList(selected, route) {
  const r = String(route || '').trim().replace(/(工段|制程)$/, '');
  let list = [];
  try { list = ruleProcessOptionsMulti(selected ? [selected] : [], r) || []; } catch (e) { list = []; }
  if (r) {
    const hit = list.filter((x) => x[2] !== 1);
    if (hit.length) list = hit;
  }
  return list;
}

function borProcOptions(selected, route) {
  // label 只用工序名：「（未归制程）」这类后缀在 20px 高的下拉里会被截成半句
  return borProcList(selected, route)
    .map((x) => '<option value="' + esc(x[0]) + '"'
      + (x[2] === 1 ? ' title="主数据里没归制程"' : '')
      + (String(x[0]) === String(selected || '') ? ' selected' : '') + '>' + esc(x[0]) + '</option>')
    .join('');
}

/* ③ 工序行：工序 / 加工说明 / 顺序 / 次数 / 单价 / 金额 / 启用 / 删除。
   新增行用原生 select（候选按所属加工制程过滤，没归制的排末尾标「未归制程」）；金额由后端算好下发。 */
/* 工序那 10 格：顺序号 / 工序号 / 工序名 / 次数 / 工序单价 / 金额 / 加工说明 / 启用 / 状态 / 删除。
   ★ 顺序号（Excel「序號」）由后端按制程内先后算好（1..n），前端只显示，不给改 ——
     改顺序靠增删行与台账 seq，页面不制造第二套排序口径。
   ★ 新增工序（id=0）工序名给下拉，候选按所属加工制程过滤（borProcOptions）。 */
function borProcCells(p, r, idx) {
  const isNew = Number(p.id || 0) <= 0;
  const route = String(((idx.byMk || {})[r.mk] || {}).mr_name || '');
  // ★ 2026-12-05 晚：从操作栏「选工序带出制程」建的行已经带着 p.proc，
  //   下拉要预选中它，否则刚加完看着像没选上。
  const list = isNew ? borProcList(p.proc || '', route) : [];
  const nameCell = isNew
    ? (list.length
      ? '<select class="gap-input bor-proc-sel" data-bor-f="proc_name" data-pk="' + esc(r.pk) + '" style="width:100%">'
        + '<option value="">选工序…</option>' + borProcOptions(p.proc || '', route) + '</select>'
      : '<input class="gap-input" data-bor-f="proc_name" data-pk="' + esc(r.pk) + '" placeholder="工序名" style="width:100%">')
    : '<span title="' + esc(p.proc || p.prc || '') + '">' + esc(p.proc || p.prc || '—') + '</span>'
      + (p.status === 'ERP无码'
        ? ' <span class="bor-nocode" title="ERP 工序基础资料里没有这个码：在 config/erp_process_map.json 的 proc_map 补一行，或在 ERP 建码">缺码</span>'
        : '');
  return '<td class="num bor-seq" title="这道制程内的加工顺序">'
    + (((idx && idx.seqOf) || {})[r.pk] || '') + '</td>'
    + '<td class="bor-prc">' + (r.prc
      ? '<span class="bor-code">' + esc(r.prc) + '</span>'
      : '<span class="cell-readonly">' + (isNew ? '待建码' : '—') + '</span>') + '</td>'
    + '<td>' + nameCell + '</td>'
    + '<td class="num"><input class="gap-input" type="number" min="1" data-bor-f="times" data-pk="' + esc(r.pk) + '" value="'
      + (p.times || 1) + '" style="width:100%"></td>'
    + '<td class="num"><input class="gap-input" type="number" step="0.01" data-bor-f="unit_price" data-pk="' + esc(r.pk) + '" value="'
      + Number(p.unit_price || 0).toFixed(2) + '" style="width:100%"></td>'
    + '<td class="num bor-amt">' + Number(r.amount || 0).toFixed(2) + '</td>'
    + '<td><input class="gap-input" data-bor-f="note" data-pk="' + esc(r.pk) + '"'
      + ' value="' + esc(p.note || '') + '" placeholder="加工说明"'
      + ' title="' + esc(p.note || '该工序的加工要求（图纸備註）') + '" style="width:100%"></td>'
    + '<td class="bor-c-en"><input type="checkbox" data-bor-f="enabled" data-pk="' + esc(r.pk) + '"' + (p.enabled ? ' checked' : '') + '></td>'
    + '<td class="bor-c-st"><span class="bor-tag">' + esc(r.status || '—') + '</span></td>'
    // ★ 2026-12-05（用户口径「右边冻结操作栏+工序的按钮，与 BOM 表格一致」）：
    //   操作列改成 BOM 那套 .row-ops 按钮排 —— 一行里就能接着「＋工序」，不用回顶部操作栏。
    + '<td class="bor-c-op"><div class="row-ops">'
    + '<button class="row-op row-link" type="button" data-bor-add-proc="' + esc(r.mk) + '"'
    + ' title="在这道制程的最后追加一道工序">＋工序</button>'
    + '<button class="row-op row-link danger" type="button" data-bor-del="' + esc(r.pk) + '"'
    + ' title="删除这道工序">✕</button>'
    + '</div></td>';
}

/* 折叠：纵向合并的跨度要跟着可见行重算，所以折叠必须重渲染整表
   （先把输入值写回数据，重渲染不丢未保存的编辑）。 */
function borApplyFold() {
  borSyncDom();
  renderBorStructure(state.bor.data);
}

/* 当前选中的货品 / 制程：点行时记下来，给「＋加工制程 / ＋工序」当落点。
   selG = 货品码；selM = 制程行键 m._mk（新增制程 id=0 也不会撞）。 */
function borCurGoods() {
  const k = state.bor.selG;
  if (!k) return null;
  return borNodeIndex().byG[k] || null;
}

function borCurProc() {
  const mk = state.bor.selM;
  if (!mk) return null;
  return borNodeIndex().byMk[mk] || null;
}

/* ★ 2026-12-05（用户口径「BOR 三分屏改成多维树形表格」）：三分屏的中栏/右栏独立渲染
   整段下线 —— 现在由 renderBorStructure 一次渲染整张 Excel 多维树表，
   制程格与工序格分别由 borMrCells / borProcCells 生成。 */

/* 制程名是否已定（决定「＋工序」能不能点）：新增制程必须先把名字选上。 */
function borMrName(m) { return String((m && (m.mr_name || m.mr)) || '').trim(); }

/* 把整表输入值写回 tree：每个控件带 data-mk（制程键）或 data-pk（工序键），
   靠后端挂的 m._mk / p._pk 定位节点，新增行 id=0 也能唯一命中。
   只回写人可以改的字段（制程名/流程单价/次数/工序名/工序单价/加工说明/启用）；
   金额、金额合计、加工顺序号一律不回写 —— 它们由后端算。 */
function borSyncDom() {
  const idx = borNodeIndex();
  $$('#borTbody [data-bor-f]').forEach((el) => {
    const f = el.getAttribute('data-bor-f');
    const pk = el.getAttribute('data-pk') || '';
    const mk = el.getAttribute('data-mk') || '';
    const node = pk ? idx.byPk[pk] : idx.byMk[mk];
    if (!node) return;
    if (f === 'enabled') { node.enabled = !!el.checked; return; }
    const v = el.value;
    if (f === 'mr_name') {
      node.mr_name = String(v || '').trim();
      const op = el.selectedOptions && el.selectedOptions[0];
      if (op && op.dataset) node.mr = String(v ? (op.dataset.mr || '') : '');
      return;
    }
    if (f === 'proc_name') { if (String(v || '').trim()) node.proc = String(v).trim(); return; }
    if (f === 'note') { node.note = String(v || ''); return; }
    node[f] = Number(v || 0);
  });
}

/* 整张 BOR 表的唯一渲染入口：按当前可见行算合并跨度，一次吐完 tbody。
   数据来自后端 flat（顺序、顺序号、金额都已算好），前端不排序、不汇总。 */
function renderBorStructure(data) {
  const tbody = $('#borTbody');
  if (!tbody) return;
  const footStats = $('#borFootStats');
  const footWarn = $('#borFootWarn');
  if (data && state.bor.data !== data) state.bor.data = data;
  if (state.bor.error) {
    tbody.innerHTML = '<tr><td colspan="16" class="gap-fix-empty">' + esc(state.bor.error) + '</td></tr>';
    if (footStats) footStats.textContent = '—';
    if (footWarn) footWarn.textContent = '—';
    return;
  }
  const tree = (data && data.tree) || [];
  const st = (data && data.stats) || {};
  // ★ 2026-12-05：首屏折叠必须在算可见行**之前**填好。
  //   原来放在 else 分支里，首次渲染用的是「折叠前」的全量行，等下一次重渲染
  //   （点折叠、点行内「＋工序」）才突然折回去 —— 表现就是「点一下行数少一半」。
  if (!state.bor.foldedOnce) {
    const fold = (g) => {
      if ((g.kids || []).length) state.bor.collapsed.add('g:' + (g.goods || ''));
      (g.kids || []).forEach(fold);
    };
    tree.forEach((g) => (g.kids || []).forEach(fold));
    state.bor.foldedOnce = true;
  }
  const rows = borVisibleRows();
  if (!rows.length) {
    tbody.innerHTML = '<tr><td colspan="16" class="gap-fix-empty">没有 BOR 行：'
      + esc(((data && data.warnings) || []).join('；') || '未取到父阶货品或工序') + '</td></tr>';
  } else {
    if (!state.bor.selG || !borCurGoods()) state.bor.selG = (tree[0] && tree[0].goods) || '';
    const idx = borNodeIndex();
    const plan = borSpanPlan(rows);
    tbody.innerHTML = rows.map((r, i) => borSheetRow(r, i, plan, idx)).join('');
  }
  if (state.bor.selM && !borCurProc()) state.bor.selM = '';
  // 操作栏已并入表格右上那排按钮，选中状态由两个下拉自己表达（不再有独立提示行）
  borFillOps();
  if (footStats) {
    footStats.textContent = '父阶 ' + (st.parents || 0) + ' / 制程 ' + (st.groups || 0)
      + ' / 工序 ' + (st.procs || 0) + ' / 实推 ' + (st.push_rows || 0)
      + ' / 材料 ' + (st.materials || 0) + '（仅台账）'
      + ' / 失效 ' + (st.stale || 0) + ' / 加工价合计 ' + Number(st.amount || 0).toFixed(2);
  }
  if (footWarn) {
    const warn = ((data && data.warnings) || []).map(String).filter(Boolean);
    footWarn.textContent = warn.slice(0, 2).join('；');
  }
}

/* 一行 = 一道工序（或空壳制程 / 空壳货品）。
   货品那 3 列只在货品组首行输出（rowspan=该组可见行数），制程那 3 列只在制程首行输出 ——
   这就是 Excel 里「相同内容合并显示」的等价物，跨度随折叠实时重算。 */
function borSheetRow(r, i, plan, idx) {
  const gk = String(r.g || '');
  const gFirst = plan.gFirst[gk] === i;
  const mFirst = r.m ? plan.mFirst[r.m] === i : false;
  const cls = ['bor-row', 'bor-' + r.kind];
  if (r.stale) cls.push('bor-stale');
  if (r.push) cls.push('bor-push');
  if (r.kind === 'proc' && Number(r.id || 0) <= 0) cls.push('bor-new');
  let tds = '';
  if (gFirst) {
    const gfold = state.bor.collapsed.has('g:' + gk);
    const badge = r.is_product
      ? '<span class="row-badge product">产品</span>'
      : '<span class="row-badge asm">部件</span>';
    const ind = 6 + Math.max(0, Number(r.level || 0)) * 12;
    tds += '<td rowspan="' + plan.gSpan[gk] + '" class="bor-g-cell" style="padding-left:' + ind + 'px">'
      + '<button class="level-toggle bor-toggle" type="button" data-bor-toggle="g:' + esc(gk) + '"'
      + ' title="收起/展开这个货品的下级">' + (gfold ? '＋' : '−') + '</button>'
      + badge + '<b title="' + esc(r.goods_name || gk) + '">' + esc(r.goods_name || gk) + '</b></td>'
      + '<td rowspan="' + plan.gSpan[gk] + '" class="bor-spec" title="'
      + esc(r.spec || '') + '">' + esc(r.spec || '—') + '</td>'
      + '<td rowspan="' + plan.gSpan[gk] + '" class="num">'
      + (r.qty == null || r.qty === '' ? '—' : Number(r.qty)) + '</td>';
  }
  if (r.kind === 'goods') {
    tds += '<td><span class="cell-readonly">—</span></td>'
      + '<td><span class="cell-readonly">—</span></td>'
      + '<td class="num"><span class="cell-readonly">—</span></td>'
      + '<td colspan="7" class="bor-empty-cell">这道货品还没有加工制程，点右边「＋制程」加一道</td>'
      + '<td class="bor-c-en"></td>'
      + '<td class="bor-c-st"></td>'
      + '<td class="bor-c-op"><div class="row-ops">'
      + '<button class="row-op row-link" type="button" data-bor-add-mr="' + esc(gk) + '"'
      + ' title="在这个货品下加一道加工制程">＋制程</button>'
      + '</div></td>';
  } else if (mFirst) {
    tds += borMrCells((idx.byMk || {})[r.mk] || {}, plan.mSpan[r.m] || 1, r.mk);
  }
  if (r.kind === 'mr') {
    tds += '<td></td><td></td><td></td><td></td><td></td><td></td><td></td>'
      + '<td class="bor-c-en"><input type="checkbox" data-bor-f="enabled" data-mk="' + esc(r.mk) + '"'
      + (r.enabled ? ' checked' : '') + '></td>'
      + '<td class="bor-c-st"><span class="bor-tag">' + esc(r.status || '—') + '</span></td>'
      // ★ 2026-12-05：与 BOM 操作栏一致 —— 制程行直接挂「＋工序」，不用回顶部操作栏。
      + '<td class="bor-c-op"><div class="row-ops">'
      + '<button class="row-op row-link" type="button" data-bor-add-proc="' + esc(r.mk) + '"'
      + ' title="在这道制程下加一道工序">＋工序</button>'
      + '<button class="row-op row-link danger" type="button" data-bor-del-mr="' + esc(r.mk) + '"'
      + ' title="删除这道加工制程">✕</button>'
      + '</div></td>';
  } else if (r.kind === 'proc') {
    tds += borProcCells((idx.byPk || {})[r.pk] || {}, r, idx);
  }
  return '<tr class="' + cls.join(' ') + '" data-g="' + esc(gk) + '" data-m="' + esc(r.m || '') + '"'
    + ' data-mk="' + esc(r.mk || '') + '" data-pk="' + esc(r.pk || '') + '"'
    + ' data-kind="' + esc(r.kind) + '">' + tds + '</tr>';
}

/* 收集 BOR 行：制程行 + 工序行（都是加工制程，同一套字段）。
   ★ 前端只搬运：金额由后端按「次数 × 价目表单价」统一算，页面不乘不加。
   新增行 id=0：制程行带 mr_name，工序行带 proc_name，后端落 manual 行并给本地码。
   ★ 2026-12-03 晚：点 × 删掉的行标 data-bor-del，这里收进 deleted 交后端真删；
     新加还没落库的行（id=0）直接跳过（DOM 已被摘掉，本来也不会进 rows）。 */
function borCollect() {
  borSyncDom();
  const rows = [];
  // ★ 2026-12-04：BOR 表只渲染折叠后的一部分行，所以不能从 DOM 收表 —— 改成把数据里
  //   所有部件的制程/工序全量收上（编辑值已由 borSyncDom 写回），未改的行后端按原值存。
  const _mrSeen = {};
  const walk = (g) => {
    (g.children || []).forEach((m) => {
      const id = Number(m.id || 0);
      const goods = g.goods || '';
      const mrName = String(m.mr_name || '').trim();
      if (mrName) {
        const _gk = goods + '|' + mrName;
        if (_mrSeen[_gk]) {
          throw new Error('同一部件的加工制程「' + mrName + '」重复，请删掉其中一行再保存。');
        }
        _mrSeen[_gk] = 1;
      }
      const rec = {
        id: id,
        goods_key: goods,
        goods_code: goods,
        kind: 'process',
        mr_seq: Number(m.mr_seq || 1),
        // 顺序：制程行的「顺序」是制程号，工序序号归每道工序自己那行 —— 制程行
        // 不再塞 seq=1，否则同一行会被两条记录先后写（第一条把工序序号冲成 1，
        // save 判成人工改动，整表自动行越保存越僵）。
        mr_code: m.mr || '',
        mr_name: mrName,
        // ★ 2026-12-04（用户口径「加工制程没有次数」）：制程行不带 times，
        //   后端按「键没传=不改」保留原值；次数只挂在工序行上。
        unit_price: Number(m.unit_price || 0),
        enabled: m.enabled !== false
      };
      if (id > 0) rec.proc_code = ((m.children || [])[0] || {}).prc || '';
      if (id > 0 || mrName) rows.push(rec);
      (m.children || []).forEach((c) => {
        const cid = Number(c.id || 0);
        const procName = String(c.proc || '').trim();
        const pc = {
          id: cid,
          goods_key: goods,
          goods_code: goods,
          kind: 'process',
          mr_seq: Number(m.mr_seq || 1),
          seq: Number(c.seq || 1),
          mr_code: m.mr || '',
          mr_name: mrName,
          note: String(c.note || '').trim(),
          times: Number(c.times || 1),
          unit_price: Number(c.unit_price || 0),
          enabled: c.enabled !== false
        };
        // 老工序名是只读文本（没有输入框），空串会被后端当成「改成空名」→ 整行翻人工。
        // 只有真给了名字（新增行）才提交这一格。
        if (cid <= 0 && procName) pc.proc_name = procName;
        if (cid > 0) pc.proc_code = c.prc || '';
        if (cid > 0 || procName) rows.push(pc);
      });
    });
    (g.kids || []).forEach(walk);
  };
  ((state.bor.data && state.bor.data.tree) || []).forEach(walk);
  // ★ 2026-12-05（用户实报「没办法添加加工制程」）：新建的**制程行**只有 mr_name，
  //   既没有 proc_code 也没有 proc_name —— 旧过滤把它们全丢在提交前，后端根本没收到，
  //   保存后页面回落成原样。制程行也是有效行，mr_name 有值就必须提交。
  return { rows: rows.filter((r) => r.id > 0 || r.proc_code || r.proc_name || r.mr_name), deleted: Array.from(state.bor.del || []) };
}

async function borSave() {
  if (!state.key) { toast('请先读取一张图纸'); return; }
  if (state.bor.saving) return;
  const btn = $('#btnBorSave');
  state.bor.saving = true;
  if (btn) btn.disabled = true;
  try {
    let picked;
  try { picked = borCollect(); }
  catch (e) { toast(String((e && e.message) || e)); state.bor.saving = false; return; }
    const rows = picked.rows;
    const deleted = picked.deleted;
    if (!rows.length && !deleted.length) throw new Error('当前没有可保存的制程行');
    const r = await API.borSave(state.key, { rows, deleted });
    if (!r || r.ok === false) throw new Error((r && r.msg) || '保存失败');
    state.bor.data = r;
    state.bor.del.clear();
    if (state.bor.key !== state.key) state.bor.key = state.key;
    renderBorStructure(r);
    const d = r.diff || {};
    toast('BOR 已保存：' + (r.saved || 0) + ' 行'
      + (r.removed ? ' / 删除 ' + r.removed + ' 行' : '')
      + '（已按 BOM 对齐：新增 ' + (d.added || 0) + ' / 失效 ' + (d.staled || 0) + '）');
  } catch (e) {
    toast('保存 BOR 失败：' + ((e && e.message) || e));
  } finally {
    state.bor.saving = false;
    if (btn) btn.disabled = false;
  }
}

/* ★ 2026-12-03 晚（用户口径「与BOM同步删除，我点保存BOR就同步了」）：
   「⟳ 与BOM同步」按钮与 borSync() 一并删掉 —— 保存即按 BOM 对齐（后端 bor_save 里做）。 */

/* ★ 2026-12-04 晚（用户口径「表格上方的滚动条得删除」）：自绘横滚条整条下线，
   退回表格自身滚动条（样式见 #bomTableScroll 的 scrollbar-* 规则）。 */

function renderBomTable() {
  renderBomSummary();
  const thead = $('#bomThead');
  const colgroup = $('#bomColgroup');
  const tbody = $('#bomTbody');
  if (!thead || !tbody) return;
  if (!state.data) {
    thead.innerHTML = '';
    colgroup.innerHTML = '';
    tbody.innerHTML = '';
    $('#bomEmpty').style.display = '';
    $('#bomShown').textContent = '0';
    $('#bomTotal').textContent = '0';
    updateEditBar();
    return;
  }
  const widths = COLUMNS.map(colW);
  applyBomTableWidth();
  colgroup.innerHTML = COLUMNS.map((c, i) => '<col style="width:' + widths[i] + 'px">').join('');
  thead.innerHTML = COLUMNS.map((c, i) => '<th class="' + (c.num || c.money ? 'num' : '')
    + (c.money ? ' money' : '') + ' ' + (c.cls || '')
    + '" data-col="' + c.key + '" style="width:' + widths[i] + 'px">' + esc(c.label)
    + (i < COLUMNS.length - 1 ? '<span class="col-rz" data-col="' + c.key + '" title="拖动调整列宽"></span>' : '')
    + '</th>').join('');
  const rows = filteredRows();
  $('#bomEmpty').style.display = rows.length ? 'none' : '';
  $('#bomShown').textContent = String(rows.length);
  $('#bomTotal').textContent = String(state.rows.length);
  tbody.innerHTML = rows.map((row) => renderRow(row)).join('');
  updateEditBar();
  // 步骤切换/首次渲染时区块可能还没完成布局，等一帧后再按真实位置算滚动区高度。
  setTimeout(syncBomTableHeight, 80);
}

function renderRow(row) {
  const n = row.node || {};
  const cls = rowClass(row) + (row.isNew ? ' row-new-pending' : '')
    + (state.selectedRow === row.rid ? ' selected' : '');
  const depthPad = Math.max(0, row.depth) * 14;
  const isAsmRow = n.kind === 'asm' || (n.kind == null && n.type === 'assembly');
  const cells = COLUMNS.map((c) => {
    const tdCls = (c.num ? 'num-cell ' : '') + (c.money ? 'money-cell ' : '') + (c.cls || '');
    if (c.key === 'name') {
      const toggle = row.hasChildren
        ? '<button class="level-toggle" type="button" data-toggle="' + row.rid + '">' + (state.collapsed.has(row.rid) ? '＋' : '−') + '</button>'
        : '<span class="level-toggle blank">·</span>';
      // ★ 2026-11-26（用户口径「外购材料得改成叫材料，不是选部件而是选材料」）：
      //   采购叶子件在解析/读树层已经统一按材料，这里只保留「材料 / 部件 / 产品」
      //   三档；不再出现「外购材料」这个第四档，前端不再用 make_type 猜。
      const isProdRow = n.type === 'product' || n.kind === 'product';
      const isProjRow = n.type === 'project';      // 图纸/项目根行不带「部件」徽标
      const isMatRow = isMaterialNode(n);
      const canEditName = !isProjRow;
      const badge = isProdRow ? 'product' : (isMatRow ? 'mat' : 'asm');
      const badgeText = isProdRow ? '产品' : (isMatRow ? '材料' : '部件');
      const badgeHtml = isProjRow ? '' : ('<span class="row-badge ' + badge + '">' + badgeText + '</span>');
      // ★ 2026-12-01：饰面清单同样走产品树，但语义不是“产品 BOM”；后端给事实，前端只加徽标。
      const finishTag = n.finish_takeoff ? '<span class="row-badge finish">饰面</span>' : '';
      const newTag = row.isNew ? '<span class="row-new-tag">新增</span>' : '';
      // 备注右侧独立料别列（S料/R料）：只在有值时显示，空标签不留占位
      const matTagVal = String(n.material_tag || '').trim();
      const matTagHtml = matTagVal
        ? '<span class="row-badge mtag" title="料别">' + esc(matTagVal) + '</span>' : '';
      // ★ 2026-11-27（用户实报「名称被识别成编号」）：名称列只放基名，件号归「件号」列。
      const nameVal = baseName(editedValue(row, 'name'), n.part_no || n.node_key);
      const nameHtml = canEditName
        ? '<input class="cell-input name-input" data-edit="name" data-rid="' + row.rid
          + '" value="' + esc(nameVal) + '" placeholder="名称" autocomplete="off">'
        : '<span class="name-text">' + esc(n.name || '—') + '</span>';
      const pickPart = canEditName && !isMatRow && (n.kind === 'part' || isAsmRow)
        ? '<button class="name-pick" type="button" data-part-open="' + esc(row.rid)
          + '" title="从部件库选择并替换名称/编码/规格">选部件</button>'
        : '';
      // ★ 2026-11-28（用户实报「产品那一行少了个选产品按钮」）：
      //   产品行走独立入口，数据源是 erp_goods_product，不再借着「选部件」猜。
      const pickProduct = isProdRow && canEditName
        ? '<button class="name-pick product-name-pick" type="button" data-part-open="' + esc(row.rid)
          + '" title="从产品资料库选择并替换名称/编码/规格">选产品</button>'
        : '';
      /* 材料列在宽表最右侧，横向滚动前看不到；名称列再给一个同入口的「选材料」。 */
      const pickMaterial = canEditName && isMatRow
        ? '<button class="name-pick mat-name-pick" type="button" data-mat-open="' + esc(row.rid)
          + '" title="从物料库选择并替换">选材料</button>'
        : '';
      return '<td class="' + tdCls + '" style="padding-left:' + (7 + depthPad) + 'px"><div class="name-cell">'
        + toggle + badgeHtml + finishTag + newTag + nameHtml + matTagHtml + pickMaterial + pickPart + pickProduct
        + '</div></td>';
    }
    if (c.key === 'process_routes') {
      // 加工制程只读：属于本阶路线，维护入口在 BOR / 判定规则，不在 BOM 表新增。
      // ★ 2026-12-06（用户口径「两边加工制程得一致，BOM 的加工制程是对的」）：
      //   这一列就显示**本地规则制程名**（包装/焊接/五金落料+加工/管材落料/管材加工），
      //   与 BOR 页「加工制程名」同一个字段、同一份产出；不再翻成 ERP 工段名
      //   （焊接 → 深加工工段），否则同一道制程两边名字不一样。
      const cats = procRoutesOf(n);
      if (!cats.length) {
        return '<td class="' + tdCls + ' proc-cell"><span class="cell-readonly">—</span></td>';
      }
      const chips = cats.map((cat) => (
        '<span class="proc-chip route-chip" title="本阶加工制程">' + esc(cat) + '</span>'
      )).join('');
      return '<td class="' + tdCls + ' proc-cell"><div class="proc-chips">' + chips + '</div></td>';
    }
    if (c.key === 'feed_route') {
      // 投料制程：只能从**父阶加工制程**里选，没有候选就只读空值，绝不新增。
      // ★ 2026-12-06：显示名与「加工制程」列同为本地制程名，value 也是它，口径不变。
      const cur = procFeedOf(n);
      const seenLb = new Set();
      const opts = [];
      parentProcRoutesOf(row).forEach((v) => {
        const lb = String(v || '').trim();
        if (v === cur || !seenLb.has(lb)) { seenLb.add(lb); opts.push({ v, lb }); }
      });
      if (!opts.length) {
        return '<td class="' + tdCls + '"><span class="cell-readonly"'
          + ' title="父阶没有加工制程；投料制程只能引用父阶已有制程">—</span></td>';
      }
      const ed = state.edits.get(row.rid);
      const changed = !!(ed && Object.prototype.hasOwnProperty.call(ed.fields, 'feed_route'));
      const html = opts.map((o) => '<option value="' + esc(o.v) + '"'
        + (o.v === cur ? ' selected' : '') + '>'
        + esc(o.lb === o.v ? o.v : o.lb) + '</option>').join('');
      return '<td class="' + tdCls + '"><select class="cell-select feed-select'
        + (changed ? ' changed' : '') + '" data-edit="feed_route" data-rid="' + row.rid
        + '" title="只能选父阶已有的加工制程">' + html + '</select></td>';
    }
    if (c.key === 'part_no') {
      // 件号只读：它是树的关系键（父子归组按它走），界面上改它没有落库对象。
      const pn = String(n.part_no || n.node_key || '').trim();
      return '<td class="' + tdCls + '"><span class="cell-readonly"'
        + (pn ? ' title="' + esc(pn) + '"' : '') + '>' + esc(pn || '—') + '</span></td>';
    }
    if (c.key === 'level') return '<td class="' + tdCls + '"><span class="level-badge">' + esc(n.level_path || n.level || '—') + '</span></td>';
    if (c.key === 'tech_requirement') return '<td class="' + tdCls + '"><span class="cell-readonly">' + esc(n.tech_requirement || n.detail || '—') + '</span></td>';
    if (c.key === 'process_requirement') return '<td class="' + tdCls + '"><span class="cell-readonly">' + esc(n.process_requirement || '—') + '</span></td>';
    if (c.key === 'ops') return '<td class="' + tdCls + '">' + rowOps(row) + '</td>';
    if (c.key === 'gap') return '<td class="' + tdCls + '">' + gapCell(row) + '</td>';
    if (c.key === 'erp_material_code') {
      const v = editedValue(row, 'erp_material_code');
      const changed = state.edits.get(row.rid) && Object.prototype.hasOwnProperty.call(state.edits.get(row.rid).fields, 'erp_material_code');
      return '<td class="' + tdCls + '"><input class="cell-input' + (changed ? ' changed' : '') + '" data-edit="erp_material_code" data-rid="' + row.rid
        + '" value="' + esc(v) + '" placeholder="补 ERP 编码" autocomplete="off"></td>';
    }
    if (c.key === 'sort_code') {
      // ★ 2026-11-25（用户实报「树形表格少了类别的字段」）：ERP 分类编号单独成列。
      //   只认后端带的 sort_code_db（库里真值）—— sort_code 可能是解析期「类型根兜底」
      //   的推断值（CP001/BCP01），没落库，拿它显示会让用户以为已经补好了。
      //   产品/部件/外购件/材料缺分类（含解析占位值）→ 选择类别；只有项目根显示 —。
      // ★ 2026-12-01（用户口径「隐藏类型，ERP类别不能没有」）：原先材料行被强制
      //   返回「—」，隐藏类型列后材料就彻底看不到分类。材料也有自己的 ERP 类别
      //   （板材类/封边带等），这里只让项目根行留空，其它行都走同一个下拉。
      const raw = String(n.sort_code_db || n.sort_code || '').trim();
      if (n.type === 'project') return '<td class="' + tdCls + '"><span class="cell-readonly">—</span></td>';
      const v = isPseudoSort(raw) ? '' : raw;
      const opts = categoryOptionsFor(n);
      const hasV = opts.some((x) => String(x.code) === v);
      const ed = state.edits.get(row.rid);
      const changed = !!(ed && Object.prototype.hasOwnProperty.call(ed.fields, 'sort_code'));
      let optHtml = '<option value="">— 选择类别 —</option>';
      if (v && !hasV) optHtml += '<option value="' + esc(v) + '" selected>' + esc(v) + '</option>';
      optHtml += opts.map((x) => '<option value="' + esc(x.code) + '"'
        + (String(x.code) === v ? ' selected' : '') + '>' + esc(x.name || x.code) + '</option>').join('');
      return '<td class="' + tdCls + '"><select class="cell-select' + (changed ? ' changed' : '')
        + '" data-edit="sort_code" data-rid="' + row.rid + '">' + optHtml + '</select></td>';
    }
    if (c.key === 'mat_price') {
      /* ★ 2026-11-28：单价 = 物料库价（后端 mat_detail.price），带采购/用量单位。
         刚选完物料还没保存时，显示选中的物料库价并标「待保存」（值来自后端搜索接口）；
         汇总行没有统一单价，显示 —。前端不推导、不按材料费反算。 */
      const pk = n._mat_pick;
      if (pk && pk.price != null && Number.isFinite(Number(pk.price))) {
        const pku = String(pk.unit || '');
        return '<td class="' + tdCls + '" title="选中物料的物料库单价，保存后写入并重算材料费">'
          + '<span class="pending-amt">¥' + fmt(pk.price) + (pku ? '/' + esc(pku) : '') + '</span></td>';
      }
      const md = n.mat_detail || {};
      const p = md.price;
      if (p == null || p === '') return '<td class="' + tdCls + '"><span class="cell-readonly">—</span></td>';
      const pu = unitNameOf(md.purchase_unit || md.usage_unit || '');
      const txt = '¥' + fmt(p) + (pu ? '/' + pu : '');
      return '<td class="' + tdCls + '" title="物料库单价（材料费由后端按它计算）">'
        + esc(txt) + '</td>';
    }
    if (c.key === 'mat' || c.key === 'labor' || c.key === 'subtotal') {
      if (n._mat_pick && (c.key === 'mat' || c.key === 'subtotal')) {
        return '<td class="' + tdCls + '"><span class="pending-amt" title="保存后由后端按物料库单价重算">待保存</span></td>';
      }
      const v = n[c.key];
      return '<td class="' + tdCls + '">' + (v == null || v === '' ? '—' : '¥' + fmt(v)) + '</td>';
    }
    if (c.key === 'drawing_no') {
      const v = drawingNoOfRow(row);
      const ed = state.edits.get(row.rid);
      const changed = !!(ed && Object.prototype.hasOwnProperty.call(ed.fields, 'drawing_no'));
      const hasFrame = drawingIndexByNo(v) >= 0;
      return '<td class="' + tdCls + ' drawing-cell">'
        + '<button class="drawing-jump' + (changed ? ' changed' : '') + (hasFrame ? '' : ' is-off')
        + '" type="button" data-drawing-jump="' + esc(v) + '" title="'
        + (hasFrame ? '点击定位到对应图框' : '没有对应图框，点右侧笔修改') + '">'
        + esc(v || '—') + '</button>'
        + '<button class="drawing-edit" type="button" data-drawing-edit="' + row.rid
        + '" title="修改这一行图号">✎</button></td>';
    }
    if (c.edit) {
      let v = editedValue(row, c.edit);
      // 图号列显示源值：n.drawing_no 是单产品图框的展示归一值，不能拿它冒充
      // 这一行的真实图号（异常提示列会同时报「缺图号」，两列必须同源）。
      if (c.edit === 'drawing_no' && n.drawing_no_db != null) {
        const ed0 = state.edits.get(row.rid);
        if (!(ed0 && Object.prototype.hasOwnProperty.call(ed0.fields, 'drawing_no'))) {
          v = n.drawing_no_db;
        }
      }
      const ed = state.edits.get(row.rid);
      const changed = !!(ed && Object.prototype.hasOwnProperty.call(ed.fields, c.edit));
      if (c.edit === 'make_type') {
        const mt = String(v || '');
        return '<td class="' + tdCls + '"><select class="cell-select' + (changed ? ' changed' : '')
          + '" data-edit="make_type" data-rid="' + row.rid + '">'
          + '<option value=""' + (!mt ? ' selected' : '') + '>—</option>'
          + '<option value="自制"' + (mt === '自制' ? ' selected' : '') + '>自制</option>'
          + '<option value="外购"' + (mt === '外购' ? ' selected' : '') + '>外购</option>'
          + '</select></td>';
      }
      if (c.edit === 'usage_unit') {
        // 2026-11-28：库里存编码，表格里也是下拉；option.value=编码、显示单位名称
        if (!unitOptions().length) {
          const plain = unitNameOf(v);
          return '<td class="' + tdCls + '">' + (plain == null || plain === '' ? '—' : esc(plain)) + '</td>';
        }
        return '<td class="' + tdCls + '"><div class="unit-cell">'
          + '<select class="cell-select' + (changed ? ' changed' : '')
          + '" data-edit="usage_unit" data-rid="' + row.rid + '" title="选择用量单位；保存写单位编码">'
          + unitOptionsHtml(v, '—') + '</select>'
          + '<span class="unit-caret" aria-hidden="true">▾</span></div></td>';
      }
      const inputType = c.num ? 'number' : 'text';
      const step = c.num ? ' step="any"' : '';
      return '<td class="' + tdCls + '"><input class="cell-input' + (changed ? ' changed' : '') + '"'
        + ' type="' + inputType + '"' + step + ' data-edit="' + c.edit + '" data-rid="' + row.rid
        + '" value="' + esc(v) + '" placeholder="—" autocomplete="off"></td>';
    }
    if (c.key === 'qty' || c.key === 'usage' || c.key === 'net_l' || c.key === 'net_w' || c.key === 'net_h') {
      const v = c.key === 'qty' ? (n.qty_display != null ? n.qty_display : n.qty)
        : c.key === 'usage' ? (n.usage_display != null ? n.usage_display : n.usage)
          : n[c.key];
      const est = n.net_src === 'ai_est' && c.key.indexOf('net_') === 0 && v != null && v !== '' ? ' 估' : '';
      return '<td class="' + tdCls + '">' + (v == null || v === '' ? '—' : esc(v) + est) + '</td>';
    }
    if (c.key === 'material') {
      // ★ 2026-11-25：材质列显示后端 _mat_disp（物料库中文名（库键））；
      //   计价键 material 不动，纯品号另有「ERP编码」列 —— 名称列不再被编码占位。
      //   材料行提供「搜索物料库」下拉入口；缺材质显示「待补充物料」，不再由后端
      //   自动挑默认板材顶包。
      const isMatRow = isMaterialNode(n);
      // ★ 2026-11-25（用户实报「外购定不了材质和材料」）：外购件也要能点「选材料」——
      //   外购件靠物料键取采购单价（按件计价），旧实现只有材料行才有选择器，
      //   外购五金只能干看着「—」且缺口里也没有入口。
      const isBuyRow2 = !isMatRow && (String(n.make_type || '').indexOf('外购') >= 0
        || String(n.node_class || '').indexOf('外购') >= 0);
      const dv = n._mat_disp || n.material;
      const missing = !String(dv == null ? '' : dv).trim();
      // 采购叶子件的材质不是必填项：空着显示「—」，不引导补材质、不挂红。
      const optional = materialOptional(n);
      const missingRequired = missing && !optional;
      const show = missing
        ? (optional ? '—' : (isMatRow || n._selfmat_decomposed ? '待补充物料'
          : (isBuyRow2 ? '待选物料' : '—')))
        : dv;
      if (isMatRow || isBuyRow2) {
        const btnCls = 'mat-cell-btn' + (missingRequired ? ' is-empty' : '');
        return '<td class="' + tdCls + '"><button class="' + btnCls + '" type="button"'
          + ' data-mat-open="' + esc(row.rid) + '" title="搜索并选择物料库">'
          + '<span class="mat-cell-text">' + esc(show) + '</span><span class="mat-cell-caret">▾</span></button></td>';
      }
      return '<td class="' + tdCls + '"><span class="cell-readonly' + (missingRequired && n._selfmat_decomposed ? ' mat-missing-text' : '')
        + '">' + esc(show) + '</span></td>';
    }
    const v = n[c.key];
    return '<td class="' + tdCls + '"><span class="cell-readonly">' + esc(v == null || v === '' ? '—' : v) + '</span></td>';
  }).join('');
  return '<tr class="' + cls + '" data-rid="' + row.rid + '">' + cells + '</tr>';
}

function toggleCollapse(rid) {
  if (state.collapsed.has(rid)) state.collapsed.delete(rid);
  else state.collapsed.add(rid);
  renderBomTable();
}

function clearEdits() {
  if (!state.edits.size && !state.structuralDirty && !state.productDirty) return;
  state.edits.clear();
  state.procChanges.clear();
  state.structuralDirty = false;
  state.productDirty = false;
  // 重新读取，保证表格显示回到后端值
  loadRecord(state.key, { from: 'discard' });
}

function applyEditsToParts() {
  state.edits.forEach((e) => {
    Object.assign(e.part, e.fields);
    /* ★ 2026-11-28（用户实报「一键保存有逻辑bug」）：只上报「用户真的改过的字段」。
       读接口为了界面能看，会把展示推断值一起下发（qty 空时回落 usage、净尺寸 None→0、
       part_type/模板由判定规则补空…）。前端整份回传时，后端会把这些推断值当人工值
       写库 → 保存一次数量变 3.066、单位变 m2、金额跳、两次保存还在漂移。
       _edited_fields 就是这一行「哪些格子是人改的」的唯一声明，后端据此决定写不写。 */
    const keys = Object.keys(e.fields || {});
    if (keys.length) {
      const set = new Set(e.part._edited_fields || []);
      keys.forEach((k) => set.add(k));
      e.part._edited_fields = Array.from(set);
    }
    // 人工选中真实物料后，旧的占位/缺料标记不再成立；价格按新 material 重算。
    // 有没有单价仍由后端物料库决定，前端不补价。
    if (e.fields.material) {
      delete e.part._mat_placeholder;
      delete e.part._mat_gap;
    }
  });
}

async function exportBomExcel() {
  const key = state.key;
  if (!key || !state.data) { toast('请先加载 BOM'); return; }
  const btn = $('#btnExportBom');
  if (!btn || btn.disabled) return;
  const label = btn.innerHTML;
  btn.disabled = true;
  btn.textContent = '⏳ 导出中…';
  try {
    const r = await API.bomExport(key);
    if (!r || !r.ok) throw new Error((r && (r.error || r.msg)) || '导出失败');
    const name = r.name || 'BOM.xlsx';
    const a = document.createElement('a');
    a.href = r.url;
    a.download = name;
    document.body.appendChild(a);
    a.click();
    a.remove();
    toast('✅ 已导出：' + name);
  } catch (e) {
    toast('❌ 导出失败：' + (e && e.message ? e.message : e));
  } finally {
    btn.disabled = false;
    btn.innerHTML = label;
  }
}

/* ★ 2026-11-30（用户实报「材料部件 ERP 编号都保存了，订单 BOM 还是报空」）：
   树表单元格显示的是 row.node 的值，落库发的是 state.parts；两者不是同一个对象。
   历史/分类库回填只改了 row.node 时，保存链路会漏掉这一格。保存前把当前显示的
   erp_material_code 逐行同步回 parts（只同步非空且与 parts 不同的值），并登记到
   state.edits，走正常 _edited_fields 落库；不碰名称/分类/尺寸。 */
function syncTreeCodesToParts() {
  let n = 0;
  (state.rows || []).forEach((row) => {
    const node = (row && row.node) || {};
    if (!node || node.type === 'product' || node.kind === 'product') return;
    if (node.kind === 'asm' || node.kind === 'assembly') return;
    const code = String(node.erp_material_code || '').trim();
    if (!code) return;
    const part = findPart(row);
    if (!part) return;
    if (String(part.erp_material_code || '').trim() === code) return;
    if (setEdit(row, 'erp_material_code', code)) n += 1;
  });
  return n;
}

async function saveBom(auto, opts) {
  opts = opts || {};
  if (!state.data) { toast('请先选择图纸'); return false; }
  syncTreeCodesToParts();
  if (!state.edits.size && !state.structuralDirty && !state.productDirty) {
    if (!auto) toast('没有待保存的修改');
    return true;
  }
  /* ★ 2026-11-28（用户口径「新增是部件，而且得需要分类」）：
     新增部件先落本地行、不弹窗；但没选 ERP 类别就不允许**把这条新行**落库，
     直接提示到表格「ERP类别」列选择，避免保存后再回缺口弹窗补分类。
     ★ 2026-11-28（用户实报「换了材料保存没有更新刷新」）：只拦**本次新加、
     还没落库**的空部件行（row.isNew）—— 库里早就存在的旧行（哪怕当年没填分类）
     不能再拖住整次保存，否则改材料永远存不进去。 */
  const _newAsmMissingSort = (state.assemblies || []).filter((a) => {
    if (!a || !a._manual_added || a.kind === 'mat' || a._selfmat) return false;
    const row = (state.rows || []).find((r) => r.isNew && r.node
      && (String(r.node.node_key || '') === String(a.node_key || '')
          || String(r.node.part_no || '') === String(a.part_no || '')));
    if (!row) return false;                    // 不是本次新增 → 不拦
    const sc = String(a.sort_code_db != null ? a.sort_code_db : a.sort_code || '').trim();
    return !sc || isPickerPlaceholderSort({ code: sc });
  });
  if (_newAsmMissingSort.length) {
    const nm = String((_newAsmMissingSort[0] || {}).name || '新增部件');
    const row = (state.rows || []).find((r) => r.isNew && r.node
      && String(r.node.name || '') === nm);
    if (row) {
      const tr = document.querySelector('tr[data-rid="' + row.rid + '"]');
      if (tr) {
        tr.scrollIntoView({ block: 'center', behavior: 'smooth' });
        tr.classList.add('row-flash');
        setTimeout(() => tr.classList.remove('row-flash'), 2600);
      }
    }
    toast('未保存：新增部件「' + nm + '」还没选 ERP类别，已定位到该行，请选完分类再点保存');
    return false;
  }
  const key = state.key;
  /* 非缺口弹窗路径（表格内改字段 / 底部一次性保存）也要留补缺口记录：
     先把状态里的 gap 字段变更抄成审计明细，再保存；confirmGapFix 走 skipGapAudit，
     由它自己写带单价的完整记录，避免重复。 */
  const gapAudit = opts.skipGapAudit ? { rows: [] } : collectBomGapAudit();
  /* ★ 2026-11-28（用户实报「换了材料保存没有更新刷新」）：
     保存后必须停在**刷新后的树表**上，并保持原来的滚动位置 ——
     旧实现保存成功会直接切到「BOM 分类汇总」面板，用户看不到树表已更新，
     以为保存没生效。汇总面板改为用户自己点筛选条时才出现。 */
  const _scroller = $('#bomTableScroll');
  const _keepScroll = _scroller
    ? { l: _scroller.scrollLeft, t: _scroller.scrollTop } : null;
  let saved = false;
  let saveErr = '';
  busy('保存校验结果并重算报价…');
  try {
    applyEditsToParts();
    const assemblies = state.assemblies.map((a) => ({
      code: a.code || a.part_no || a.node_key || '',
      name: a.name || '',
      parent: a.parent || '',
      parent_key: a.parent_key || '',
      part_no: a.part_no || a.node_key || a.code || '',
      node_key: a.node_key || a.part_no || '',
      _manual_added: a._manual_added ? true : undefined,
      level: a.level || 1,
      qty: a.qty,
      usage: a.usage,
      usage_unit: a.usage_unit,
      net_l: a.net_l,
      net_w: a.net_w,
      net_h: a.net_h,
      net_src: a.net_src || '',
      note: a.note || '',
      spec: a.spec || '',
      material: a.material || '',
      erp_material_code: a.erp_material_code || '',
      sort_code: a.sort_code || '',
      sort_name: a.sort_name || '',
      category: a.category || '',
      make_type: a.make_type || '',
      drawing_no: a.drawing_no || '',
      _drawing_no_src: a._drawing_no_src || '',
      part_type: a.part_type || '',
      bom_template_code: a.bom_template_code || '',
      processes: a.processes || [],
      process_routes: a.process_routes || [],
      feed_route: a.feed_route || '',
      _edited_fields: a._edited_fields || undefined
    }));
    const prodRow = (state.rows || []).find((r) => r.node && r.node.type === 'product');
    const product = (state.productDirty && prodRow) ? {
      name: String(prodRow.node.name || (state.data && state.data.product_name) || '').trim(),
      code: String(prodRow.node.erp_material_code
        || (state.data && state.data.product_code) || '').trim(),
      prefix: String(prodRow.node.product_prefix || '').trim()
    } : null;
    const r = await API.saveRecord(state.key, {
      /* ★ 2026-11-28：每一行都带「改动声明」——没改的行显式写空数组。
         后端只在这份声明存在时才拦下展示推断字段（qty/净尺寸/分类/工序…）的回写；
         缺声明 = 老页面，后端退回旧行为，绝不静默吞掉人工改动。 */
      rows: (state.parts || []).map((p) => (p && Object.prototype.hasOwnProperty.call(p, '_edited_fields')
        ? p : Object.assign({}, p, { _edited_fields: [] }))),
      assemblies: assemblies, product: product, by: state.operator
    });
    if (r && r.ok === false) throw new Error(r.error || r.msg || '后端保存返回失败');
    saved = true;
    state.edits.clear();
    state.structuralDirty = false;
    state.productDirty = false;
    state.procChanges.clear();
    const msgs = [];
    if (r) {
      msgs.push('修改 ' + (r.changed || 0) + ' · 新增 ' + (r.added || 0) + ' · 删除 ' + (r.deleted || 0));
      if (r.quote_msg) msgs.push(r.quote_msg);
      if (r.prov_msg) msgs.push(r.prov_msg);
      if (r.product_msg) msgs.push(r.product_msg);
      if (r.tree_msg) msgs.push(r.tree_msg);
      if (r.warns && r.warns.length) msgs.push(r.warns.join('；'));
    }
    /* ★ 2026-11-28：保存回执统一放到「刷新完成」后再弹一次，避免先报成功、
       用户还在等树表更新时看到两条重叠 toast。 */
    /* ★ 2026-11-28（用户口径「ERP 新增只能在处理全部缺口里触发」）：
       树形表格的「一次性保存」只落 BOM，不调 gap_process_all / 不碰 ERP。
       ERP 取号与建档统一由缺口弹窗的「一次性保存全部」触发。 */
    await loadRecord(state.key, { from: 'save', keepUi: true, silent: true });
    setStep(state.step, true);
    /* 回到保存前的位置：树已换成后端最新数据，滚动位置不能跳回表头，
       否则用户会以为「这一行没更新」。 */
    if (_keepScroll && _scroller) {
      _scroller.scrollLeft = _keepScroll.l;
      _scroller.scrollTop = _keepScroll.t;
    }
    if (!auto) toast('✅ 已保存并刷新：' + msgs.join(' · '));
    return true;
  } catch (e) {
    saveErr = e.message || String(e);
    toast('保存失败：' + saveErr);
    return false;
  } finally {
    idle();
    if (gapAudit.rows.length) {
      try {
        const ar = await API.gapFillLog(key, {
          by: state.operator,
          rows: gapAudit.rows,
          prices: [],
          success: saved,
          error: saveErr
        });
        if (!ar || !ar.ok) toast('补缺口记录写入失败：' + ((ar && ar.error) || '接口返回失败'));
      } catch (e) {
        toast('补缺口记录写入失败：' + (e.message || e));
      }
    }
  }
}

async function saveBeforeWrite() {
  if (!hasPendingChanges()) return true;
  return await saveBom(true);
}

/* ===================== BOM 版本管理 / 版本差异（2026-11-24） =====================
   版本由后端按 cad_parse_parts 生成；页面只负责选择版本和渲染后端算好的差异。 */
function bvTime(s) {
  s = String(s || '');
  return s ? s.replace('T', ' ').slice(0, 19) : '—';
}
function bvLabel(v) { return 'V' + String((v && v.version_no) || ''); }
function bvSummary(v) {
  const s = (v && v.summary) || {};
  return (s.total != null ? s.total : (v.row_count || 0)) + ' 行'
    + (s.materials != null ? ' · 材料 ' + s.materials : '')
    + (s.assemblies ? ' · 部件 ' + s.assemblies : '');
}
function bvValue(v) {
  return (v === null || v === undefined || String(v) === '') ? '（空）' : String(v);
}
function bvMarkActive() {
  $$('#bvList .bv-item').forEach((el) => {
    el.classList.toggle('active', Number(el.dataset.v || 0) === Number(state.versionB || 0));
  });
}
function bvSyncSelects() {
  const a = $('#bvA'), b = $('#bvB');
  if (!a || !b) return;
  const opts = state.versions.map((v) => '<option value="' + v.version_no + '">'
    + esc(bvLabel(v)) + ' · ' + esc(bvTime(v.created_at)) + ' · '
    + esc(v.source_label || v.source || '') + ' · ' + (v.row_count || 0) + ' 行'
    + (v.is_current ? '（当前）' : '') + '</option>').join('');
  a.innerHTML = opts;
  b.innerHTML = opts;
  const nums = state.versions.map((v) => Number(v.version_no));
  let bn = Number(state.versionB || 0);
  if (nums.indexOf(bn) < 0) bn = nums[0] || 0;
  const bi = nums.indexOf(bn);
  const an = nums[bi + 1] || nums[bi] || 0;   // 列表倒序：下一项 = 更老的版本
  a.value = String(an);
  b.value = String(bn);
  state.versionB = bn;
  bvMarkActive();
}
function bvRenderList() {
  const box = $('#bvList');
  if (!box) return;
  if (!state.versions.length) {
    box.innerHTML = '<div class="bv-empty">还没有版本记录。<br>保存一次 BOM 后自动生成 V1。</div>';
    return;
  }
  box.innerHTML = state.versions.map((v) => '<div class="bv-item" data-v="' + v.version_no
    + '" onclick="pickBomVersion(' + v.version_no + ')">'
    + '<div class="bv-vno">' + esc(bvLabel(v))
    + (v.is_current ? '<span class="bv-now">当前</span>' : '') + '</div>'
    + '<div class="bv-vmeta">' + esc(bvTime(v.created_at)) + ' · '
    + esc(v.source_label || v.source || '') + '</div>'
    + '<div class="bv-vmeta">' + esc(bvSummary(v))
    + (v.created_by_name ? ' · ' + esc(v.created_by_name) : '') + '</div>'
    + (v.note ? '<div class="bv-vmeta">' + esc(v.note) + '</div>' : '')
    + '</div>').join('');
  bvMarkActive();
}
function bvFieldLine(label, oldV, newV) {
  return '<div class="bv-field"><b>' + esc(label) + '</b>'
    + '<span class="bv-old">' + esc(bvValue(oldV)) + '</span><span>→</span>'
    + '<span class="bv-new">' + esc(bvValue(newV)) + '</span></div>';
}
function bvBrief(row) {
  const bits = [];
  if (row.part_no) bits.push('图号 ' + row.part_no);
  if (row.qty !== undefined && row.qty !== '') bits.push('数量 ' + row.qty);
  if (row.usage !== undefined && row.usage !== '') bits.push('用量 ' + row.usage
    + (row.usage_unit ? ' ' + unitNameOf(row.usage_unit) : ''));
  if (row.parent) bits.push('所属部件 ' + row.parent);
  return bits.length ? bits.map(esc).join(' · ') : '—';
}
function bvRowHead(row) {
  return '<div class="bv-row-head"><span class="bv-name">' + esc(row.name || '（未命名）')
    + '</span><span class="bv-key">' + esc(row.part_no || row.key || '') + '</span></div>';
}
async function runBomVersionDiff() {
  if (state.versionBusy || !state.key) return;
  const a = Number(($('#bvA') || {}).value || 0);
  const b = Number(($('#bvB') || {}).value || 0);
  const box = $('#bvResult');
  if (!a || !b) { box.innerHTML = '<div class="bv-empty">请选择两个版本。</div>'; return; }
  if (a === b) { box.innerHTML = '<div class="bv-empty">A 和 B 是同一个版本，请换一个版本再对比。</div>'; return; }
  state.versionBusy = true;
  const btn = $('#bvCompare');
  if (btn) { btn.disabled = true; btn.textContent = '对比中…'; }
  box.innerHTML = '<div class="bv-empty">正在计算版本差异…</div>';
  try {
    const r = await API.bomVersionDiff(state.key, a, b);
    if (!r || !r.ok) {
      box.innerHTML = '<div class="bv-empty">' + esc((r && r.msg) || '读取版本差异失败') + '</div>';
      return;
    }
    const s = r.summary || {};
    let html = '<div class="bv-sum">'
      + '<span class="bv-chip">' + esc(bvLabel(r.a)) + ' → ' + esc(bvLabel(r.b)) + '</span>'
      + '<span class="bv-chip add">新增 ' + (s.added || 0) + '</span>'
      + '<span class="bv-chip del">删除 ' + (s.removed || 0) + '</span>'
      + '<span class="bv-chip mod">修改 ' + (s.changed || 0) + '</span>'
      + '<span class="bv-chip">未变 ' + (s.unchanged || 0) + '</span>'
      + '<span class="bv-chip">字段变化 ' + (s.field_changes || 0) + '</span></div>'
      + '<div class="bv-meta">A：' + esc(bvTime(r.a.created_at)) + ' · '
      + esc(r.a.source_label || r.a.source || '') + ' · ' + (r.a.row_count || 0) + ' 行　→　'
      + 'B：' + esc(bvTime(r.b.created_at)) + ' · ' + esc(r.b.source_label || r.b.source || '')
      + ' · ' + (r.b.row_count || 0) + ' 行</div>';
    if (!(s.added || s.removed || s.changed)) {
      html += '<div class="bv-empty">两个版本的 BOM 内容一致，没有差异。</div>';
    } else {
      if (s.changed) {
        html += '<div class="bv-sec"><h4>✎ 修改 <span class="bv-chip mod">' + s.changed + '</span></h4>';
        (r.changed || []).forEach((row) => {
          html += '<div class="bv-row">' + bvRowHead(row)
            + '<div class="bv-brief">' + bvBrief(row) + '</div>';
          (row.fields || []).forEach((f) => {
            html += bvFieldLine(f.label, f.old, f.new);
          });
          html += '</div>';
        });
        html += '</div>';
      }
      if (s.added) {
        html += '<div class="bv-sec"><h4>＋ 新增 <span class="bv-chip add">' + s.added + '</span></h4>';
        (r.added || []).forEach((row) => {
          html += '<div class="bv-row">' + bvRowHead(row)
            + '<div class="bv-brief">' + bvBrief(row) + '</div></div>';
        });
        html += '</div>';
      }
      if (s.removed) {
        html += '<div class="bv-sec"><h4>－ 删除 <span class="bv-chip del">' + s.removed + '</span></h4>';
        (r.removed || []).forEach((row) => {
          html += '<div class="bv-row">' + bvRowHead(row)
            + '<div class="bv-brief">' + bvBrief(row) + '</div></div>';
        });
        html += '</div>';
      }
    }
    box.innerHTML = html;
  } catch (e) {
    box.innerHTML = '<div class="bv-empty">' + esc('读取版本差异失败：' + (e && e.message ? e.message : e)) + '</div>';
  } finally {
    state.versionBusy = false;
    if (btn) { btn.disabled = false; btn.textContent = '对比差异'; }
  }
}
/* --------------------------------------------------------------------------
   AI 推断行被隐藏的提示条 + 明细（★ 2026-11-25 用户口径「只修静默剔除，先不动数据」）
   后端 api_cad_parse_parts_tree 读时按 ai_row_drop_reason 隐藏的行，不再只在服务端
   日志留痕：原样回传 ai_dropped，这里做「页内提示条 + 明细弹窗」，纯展示不改 BOM。
   -------------------------------------------------------------------------- */
function aiDropReasonText(reason) {
  const s = String(reason || '');
  if (s.indexOf('ai_phantom_hardware') === 0) return '图上无该件文字/编号/数量（五金类）';
  if (s.indexOf('ai_no_evidence') === 0) return '模型低置信且无图面依据';
  return s || '图面无依据';
}

function renderAiDropped(list) {
  state.aiDropped = Array.isArray(list) ? list : [];
  const bar = $('#bomAiDropBar');
  const txt = $('#bomAiDropText');
  const view = $('#btnAiDropView');
  if (!bar || !txt) return;
  if (state.aiDropped.length) {
    const names = state.aiDropped.slice(0, 4).map((r) => {
      const n = Number(r.qty);
      const q = (r.qty == null || r.qty === '' || n === 0 || Number.isNaN(n)) ? '' : '×' + r.qty;
      return (r.name || '未命名') + q;
    }).join('、');
    txt.textContent = '有 ' + state.aiDropped.length + ' 行 AI 推断件被隐藏（' + names
      + (state.aiDropped.length > 4 ? '…' : '')
      + '）：图面没有该件的文字/编号/数量，按口径不进 BOM，库内仍保留。';
    if (view) view.hidden = false;
    bar.hidden = false;
    return;
  }
  bar.hidden = true;
  txt.textContent = '';
}

function openAiDropped() {
  const box = $('#aiDropList');
  if (!box) return;
  if (!state.aiDropped.length) { toast('没有隐藏的 AI 推断行'); return; }
  box.innerHTML = state.aiDropped.map((r) => {
    const n = Number(r.qty);
    const qty = (r.qty == null || r.qty === '' || n === 0 || Number.isNaN(n))
      ? '—' : esc(String(r.qty)) + (r.unit ? ' ' + esc(r.unit) : '');
    const spec = r.spec ? ' · 规格 ' + esc(r.spec) : '';
    const det = r.detail ? ' · ' + esc(r.detail) : '';
    return '<div class="ai-drop-row">'
      + '<div class="ai-drop-name">' + esc(r.name || '未命名') + '</div>'
      + '<div class="ai-drop-meta">数量 ' + qty + spec + '</div>'
      + '<div class="ai-drop-why">' + esc(aiDropReasonText(r.reason)) + det + '</div>'
      + '</div>';
  }).join('');
  $('#aiDropModal').classList.add('show');
}

async function openBomVersions() {
  if (!state.data || !state.key) { toast('请先打开一张图纸'); return; }
  $('#bomVersionsModal').classList.add('show');
  $('#bvList').innerHTML = '<div class="bv-empty">读取中…</div>';
  $('#bvResult').innerHTML = '<div class="bv-empty">读取中…</div>';
  $('#bvSub').textContent = '文件：' + state.key + ' · 正在读取版本…';
  $('#bvCurrent').textContent = '';
  try {
    const r = await API.bomVersions(state.key);
    if (!r || !r.ok) {
      $('#bvList').innerHTML = '<div class="bv-empty">' + esc((r && r.msg) || '读取版本失败') + '</div>';
      return;
    }
    state.versions = r.versions || [];
    $('#bvSub').textContent = '文件：' + state.key + ' · 共 ' + (r.version_count || 0)
      + ' 个版本（同一文件每次保存自动留版，内容未变不重复建版）';
    state.versionB = Number(r.current_version_no || (state.versions[0] && state.versions[0].version_no) || 0);
    $('#bvCurrent').textContent = r.current_version_no
      ? ('当前：V' + r.current_version_no) : '库内状态未入版本';
    bvRenderList();
    bvSyncSelects();
    if (!state.versions.length) {
      $('#bvResult').innerHTML = '<div class="bv-empty">还没有版本记录。保存一次 BOM 后会自动生成 V1。</div>';
      return;
    }
    if (state.versions.length < 2) {
      $('#bvResult').innerHTML = '<div class="bv-empty">目前只有 1 个版本（V'
        + state.versions[0].version_no + '）。再保存一次且内容有变化，就会出现 V2 并可对比。</div>';
      return;
    }
    await runBomVersionDiff();
  } catch (e) {
    $('#bvList').innerHTML = '<div class="bv-empty">' + esc('读取版本失败：' + (e && e.message ? e.message : e)) + '</div>';
  }
}
function pickBomVersion(no) {
  state.versionB = Number(no || 0);
  bvSyncSelects();
  runBomVersionDiff();
}
window.pickBomVersion = pickBomVersion;

/* 缺口修正：缺 ERP 编码 / 缺分类 / 缺物料单价统一在一个界面处理，
   一次确认后统一保存；价格更新由后端 requote 重算，不在前端算钱。 */
/* ★ 2026-11-24（用户口径「缺口检查不止这个，一条数据填完这个物料的所有缺口」）：
   缺口清单由后端 gap_fields 逐行给出（编码/分类/单价/材质/规格/净尺寸/图号/数量/用量/单位/模板），
   前端只按行摆输入框：一个物料一行，行内把它自己缺的几项一起填，一次保存。
   不再拆成「缺编码」「缺单价」两张表。 */
function procAuditRows() {
  return Array.from(state.procChanges.values()).map((r) => ({
    rid: r.rid,
    name: r.name || '',
    drawing_no: r.drawing_no || '',
    fields: [{ field: 'processes', label: '工序', old: r.old || '', new: r.new || '' }]
  }));
}

function collectBomGapAudit() {
  const rows = [];
  state.edits.forEach((e, rid) => {
    const row = (state.rows || []).find((x) => x.rid === rid);
    if (!row || !row.node) return;
    const gapFields = new Set((row.node.gap_fields || []).map((x) => x && x.field).filter(Boolean));
    const changed = Object.keys(e.fields || {}).filter((f) => gapFields.has(f));
    if (!changed.length) return;
    rows.push({
      rid: rid,
      name: row.node.name || '',
      drawing_no: row.node.drawing_no || '',
      fields: changed.map((field) => ({
        field: field,
        label: GAP_FIELD_LABELS[field] || field,
        old: e.part && e.part[field] != null ? String(e.part[field]) : '',
        new: e.fields[field] == null ? '' : String(e.fields[field])
      }))
    });
  });
  const index = {};
  rows.forEach((r) => { index[r.rid] = r; });
  procAuditRows().forEach((p) => {
    if (!index[p.rid]) { index[p.rid] = p; rows.push(p); }
    else index[p.rid].fields = index[p.rid].fields.concat(p.fields);
  });
  return { rows: rows };
}

function gapRows() {
  return state.rows.filter((r) => {
    const n = r.node || {};
    /* 同物料已并入另一行：由那一行代表（不然一个物料能列十几条） */
    if (n.gap_merge_of) return false;
    /* ★ 2026-11-26（用户口径「异常提醒统一入口」）：
       缺口行只认后端 gap_fields —— 分类、编码、单价、规格、工序…全部由
       business_logic.biz_row_gap 在解析落库时判定，页面不再自己加
       「缺分类」「没工序」这类第二套规则，避免按钮计数和弹窗行数对不上。 */
    return (n.gap_fields || []).length > 0;
  });
}

function gapPriceKeys(rows, includeAll) {
  const keys = [];
  (rows || []).forEach((r) => {
    const n = r.node || {};
    const gapPrice = ((n.gap_fields || []).find((it) => it && it.kind === 'price')) || null;
    if (gapPrice && gapPrice.key) keys.push(gapPrice.key);
    else if (includeAll) {
      const k = String((n.mat_detail && n.mat_detail.material) || n.material || '').trim();
      if (k) keys.push(k);
    }
  });
  return Array.from(new Set(keys));
}

/* ★ 2026-11-28（用户实报「单价我需要输入数据」）：单价框的物料键在打开弹窗时是冻的旧值，
   用户在弹窗里新选了「物料」后键还是空的 → 单价框永远显示「先定材质/物料键」。
   这里按 草稿物料 → 当前输入框 → 节点物料 的顺序实时解析，选完物料填价、同一次保存就带键提交。 */
function gapRowMaterialKey(rid, fix) {
  const r = String(rid || '');
  if (!r) return '';
  const draft = (fix && fix.draft && fix.draft[r]) || {};
  const dv = String(draft.material == null ? '' : draft.material).trim();
  const row = (((fix && fix.rows) || []).find((x) => x.rid === r)) || null;
  const n = (row && row.node) || {};
  /* ★ 2026-11-28（用户实报「选历史补缺口报 material_code 不能为 NULL」）：
     自制部件/板件的 material 字段是「材质」文本框，不是物料库计价键。用户把
     材质写成「刨花板」时，不能拿这段文字去 material_master 当 match_key（库里
     没有这个键，旧后端会 INSERT 一条空码主档）。有 mat_detail.material（如
     PB18）就以它为准；只有材料行/外购件的物料选择器才让新选中的键优先。 */
  const detailKey = String((n.mat_detail && n.mat_detail.material) || '').trim();
  const picker = gapMaterialIsPicker(n);
  if (picker) {
    if (dv) return dv;
    if (typeof document !== 'undefined') {
      const q = '#gapFixBody tr[data-gap-rid="' + r.replace(/"/g, '\\"') + '"] [data-gap-field="material"]';
      const inp = document.querySelector(q);
      const iv = inp ? String(inp.value == null ? '' : inp.value).trim() : '';
      if (iv) return iv;
    }
  }
  if (detailKey) return detailKey;
  if (dv) return dv;
  if (typeof document !== 'undefined') {
    const q = '#gapFixBody tr[data-gap-rid="' + r.replace(/"/g, '\\"') + '"] [data-gap-field="material"]';
    const inp = document.querySelector(q);
    const iv = inp ? String(inp.value == null ? '' : inp.value).trim() : '';
    if (iv) return iv;
  }
  return String(n.material || '').trim();
}

async function gapPriceFetch(keys) {
  const sig = state.key + '\u0001' + keys.join('\u0001');
  if (state.gapPricePromise && state.gapPriceSig === sig) return state.gapPricePromise;
  const key = state.key;
  const p = (async () => {
    const r = await API.materialPriceLookup(keys);
    const rows = (r && (r.rows || r)) || [];
    const map = {};
    rows.forEach((m) => {
      const k = String((m && m.match_key) || '').trim();
      if (k) map[k] = m;
    });
    if (state.key === key) {
      state.gapPriceCache = map;
      state.gapPriceAt = Date.now();
    }
    return map;
  })();
  state.gapPricePromise = p;
  state.gapPriceSig = sig;
  try {
    return await p;
  } finally {
    if (state.gapPricePromise === p) state.gapPricePromise = null;
  }
}

async function prefetchGapPrices() {
  if (!state.data) return;
  const keys = gapPriceKeys(gapRows(), true);
  if (!keys.length) return;
  try { await gapPriceFetch(keys); } catch (e) { /* 预取失败不提示，打开弹窗时还会再请求 */ }
}

function gapPriceBadgeState(key, m, cur, raw, opts) {
  /* ★ 2026-11-30（用户实报「填了单价，又要处理缺口」）：
     徽标以前只按物料库现价判，输入框里已填 30 仍显示「待补价」，
     用户会以为没填上、被反复要求处理缺口。这里把**输入框草稿**一起判：
     填了且与库价不同 → 「待保存」；保存成功后页面重载，缺口归零。 */
  opts = opts || {};
  const typed = Number(String(raw == null ? '' : raw).trim().replace(/,/g, ''));
  const hasTyped = Number.isFinite(typed) && typed > 0;
  const curN = m ? Number(cur) : null;
  if (opts.loading) return { cls: 'badge idle', text: '读取中' };
  if (opts.error) return { cls: 'badge bad', text: '读取失败' };
  if (hasTyped && (!m || !Number.isFinite(curN) || Math.abs(typed - curN) > 1e-9)) {
    return { cls: 'badge ok', text: '待保存' };
  }
  if (!key) return { cls: 'badge warn', text: '待物料' };
  if (!m) return { cls: 'badge bad', text: '物料库无此物料' };
  if (Number(curN) === 0) return { cls: 'badge warn', text: '待补价' };
  return { cls: 'badge ok', text: '已有价' };
}

function applyGapPrices(fix) {
  const body = $('#gapFixBody');
  if (!body || !fix) return;
  $$('#gapFixBody .gfix-price').forEach((label) => {
    const input = label.querySelector('input[data-gap-price]');
    const key = input ? (input.getAttribute('data-gap-mkey') || '') : '';
    const noKey = !!input && !key;      // ★ 2026-11-28：没物料键也保留可填状态
    const m = key ? ((fix.prices || {})[key] || null) : null;
    const cur = m ? (m.price == null ? 0 : m.price) : null;
    const unit = m ? (m.price_unit || m.usage_unit || '') : '';
    if (input) {
      input.disabled = false;
      if (!input.value) input.value = m ? cur : '';
      input.placeholder = noKey ? '输入单价' : (fix.priceError ? '读取失败' : (m ? '新单价' : '输入单价'));
    }
    const curEl = label.querySelector('.gfix-cur');
    if (curEl) curEl.textContent = m ? ('现 ' + cur) : '';
    const unitEl = label.querySelector('.gfix-unit');
    if (unitEl) unitEl.textContent = unit ? ('/' + unitNameOf(unit)) : '';
    const badge = label.querySelector('.badge');
    if (badge) {
      const st = gapPriceBadgeState(key, m, cur, input ? input.value : '', {
        loading: false, error: fix.priceError
      });
      badge.className = st.cls;
      badge.textContent = st.text;
    }
  });
  const hint = $('#gapFixHint');
  if (hint) hint.textContent = fix.priceError ? '单价读取失败，可在单价框手工填' : '单价已加载，可直接改字段后确认';
}

async function loadGapPrices(fix) {
  const keys = fix.keys || [];
  if (!keys.length) {
    fix.loading = false;
    fix.prices = {};
    if (state.gapFix === fix) renderGapFix();
    return;
  }
  const cached = {};
  const allCached = keys.every((k) => {
    const m = state.gapPriceCache[k];
    if (m) { cached[k] = m; return true; }
    return false;
  });
  if (allCached) {                     // 打开时已经预取过：直接回填，不再等网络
    fix.prices = cached;
    fix.loading = false;
    fix.priceError = '';
    renderGapFix();
    return;
  }
  fix.loading = true;
  fix.priceError = '';
  if (!fix._firstRender) {
    renderGapFix();                    // 先出整张表，单价格子显示“读取中”，不再整弹窗空白
    fix._firstRender = true;
  }
  try {
    fix.prices = await gapPriceFetch(keys);
  } catch (e) {
    fix.priceError = (e && e.message) || '单价批量查询失败';
    fix.prices = {};
  }
  fix.loading = false;
  if (state.gapFix === fix) applyGapPrices(fix);
}

/* --------------------------------------------------------------------------
   物料库搜索选择器（BOM 材质列 / 缺口弹窗共用）
   - 只负责把用户选中的物料库 match_key 回填到 material（材料行同步回填名称）；
   - 物料库 rows 由后端 API 返回，前端不拼价格/用量，也不替图纸补尺寸。
   - 2026-12-04：打开调用加载接口（不带 q）取第 1 页；输入关键词才调用搜索接口；上一页/下一页翻页，每页 20 条。
   -------------------------------------------------------------------------- */
const PICK_PAGE_SIZE = 20;
/* ★ 2026-11-28（用户实报「选材料了，尺寸和价格没带回树表」）：
   物料库行的尺寸/板厚/单价统一从这里取，选中时随 match_key 一起回填。 */
function matSpecOf(r) {
  const note = String((r && (r.spec_note || r.spec)) || '').trim();
  if (note) return note;
  const l = Number((r && r.length_mm) || 0);
  const w = Number((r && r.width_mm) || 0);
  const h = Number((r && r.height_mm) || 0);
  if (l > 0 && w > 0 && h > 0) return l + '*' + w + '*' + h;
  return '';
}
function matThickOf(r, spec) {
  const t = Number((r && (r.std_thickness || r.height_mm)) || 0);
  if (t > 0) return String(t);
  const seg = String(spec || '').split(/[*×xX]/).pop();
  const n = Number(String(seg || '').trim());
  return n > 0 ? String(n) : '';
}
function matPickRowLabel(r) {
  const nm = String((r && (r.name || r.match_key)) || '').trim();
  const key = String((r && (r.match_key || r.material_code)) || '').trim();
  const code = String((r && r.material_code) || '').trim();
  const unit = String((r && (r.usage_unit || r.unit)) || '').trim();
  const price = r && r.price != null && r.price !== '' ? Number(r.price) : null;
  const spec = matSpecOf(r);
  const thick = matThickOf(r, spec);
  const priceUnit = String((r && (r.price_unit || r.purchase_unit || r.usage_unit || r.unit)) || '').trim();
  return {
    name: nm || key,
    key: key || nm,
    // ★ 2026-11-27（用户实报「选了材料没有回填 ERP 编号」）：
    //   物料库行带 material_code（/api/material/search 已返回），选中时一并回填到 ERP编码列。
    code: code,
    spec: spec,
    thick: thick,
    price: price != null && Number.isFinite(price) ? price : null,
    priceUnit: priceUnit,
    meta: [spec ? '尺寸 ' + spec : '',
      code ? '编码 ' + code : '',
      price != null && Number.isFinite(price) ? '¥' + fmt(price) + (priceUnit ? '/' + priceUnit : '') : '',
      unit ? '用量单位 ' + unit : ''].filter(Boolean)
  };
}

function pickCountText(loaded, total) {
  const n = Number(loaded || 0);
  const t = Number(total || 0);
  if (t > n) return n.toLocaleString('zh-CN') + ' / 共 ' + t.toLocaleString('zh-CN') + ' 条';
  return n ? (n + ' 条候选') : '0 条';
}

function renderPickPager(selector, page, total, size) {
  const box = $(selector);
  if (!box) return;
  const n = Math.max(1, Math.ceil(Number(total || 0) / Math.max(1, size)));
  if (!total) {
    box.style.display = 'none';
    box.innerHTML = '';
    return;
  }
  const cur = Math.min(Math.max(1, Number(page || 1)), n);
  box.style.display = 'flex';
  box.innerHTML = '<button class="btn" type="button" data-pick-page="prev"'
    + (cur <= 1 ? ' disabled' : '') + '>上一页</button>'
    + '<span class="mat-pick-page-info">第 ' + cur + ' / ' + n + ' 页</span>'
    + '<button class="btn" type="button" data-pick-page="next"'
    + (cur >= n ? ' disabled' : '') + '>下一页</button>';
}

function bindPickPager(selector, st, load, size) {
  const box = $(selector);
  if (!box) return;
  box.addEventListener('click', (e) => {
    const btn = e.target.closest('[data-pick-page]');
    if (!btn || btn.disabled) return;
    const page = Number(st.page || 1) + (btn.dataset.pickPage === 'next' ? 1 : -1);
    const pages = Math.max(1, Math.ceil(Number(st.total || 0) / size));
    if (page < 1 || page > pages) return;
    load(st.q || '', { page: page });
  });
}

function renderMatPickRows(rows) {
  const list = $('#matPickList');
  const cnt = $('#matPickCount');
  if (!list) return;
  const arr = Array.isArray(rows) ? rows : [];
  if (cnt) cnt.textContent = pickCountText(arr.length, state.matPick.total);
  if (!arr.length) {
    list.innerHTML = '<div class="mat-pick-empty">没有匹配的物料；换个关键词再搜，或先在基础数据里建物料。</div>';
    return;
  }
  list.innerHTML = arr.map((r) => {
    const d = matPickRowLabel(r);
    return '<button class="mat-opt" type="button" data-mat-key="' + esc(d.key) + '" data-mat-name="' + esc(d.name)
      + '" data-mat-code="' + esc(d.code || '') + '" data-mat-spec="' + esc(d.spec || '')
      + '" data-mat-thick="' + esc(d.thick || '')
      + '" data-mat-price="' + esc(d.price == null ? '' : String(d.price))
      + '" data-mat-unit="' + esc(d.priceUnit || '') + '">'
      + '<b>' + esc(d.name) + '</b>'
      + '<span class="mat-opt-key">' + esc(d.key) + '</span>'
      + (d.meta.length ? '<span class="mat-opt-meta">' + d.meta.map((x) => '<span>' + esc(x) + '</span>').join('') + '</span>' : '')
      + '</button>';
  }).join('');
}

async function loadMatPick(q, opt) {
  const st = state.matPick;
  const kw = String(q || '').trim();
  const page = Math.max(1, Number(opt && opt.page) || 1);
  st.q = kw;
  st.page = page;
  st.seq += 1;
  const seq = st.seq;
  const list = $('#matPickList');
  const hint = $('#matPickHint');
  const cnt = $('#matPickCount');
  st.loading = true;
  if (list) list.innerHTML = '<div class="mat-pick-empty">' + (kw ? '正在搜索物料库…' : '正在加载物料库…') + '</div>';
  if (cnt) cnt.textContent = '—';
  renderPickPager('#matPickPager', page, 0, PICK_PAGE_SIZE);
  if (hint) hint.textContent = kw ? '正在搜索物料库…' : '正在加载物料库…';
  try {
    const data = kw
      ? await API.materialSearch(kw, page, PICK_PAGE_SIZE)
      : await API.materialList(page, PICK_PAGE_SIZE);
    if (seq !== st.seq) return;
    const rows = (data && data.rows) || [];
    st.total = Number((data && data.total) || 0) || rows.length;
    st.page = page;
    st.rows = rows;
    renderMatPickRows(rows);
    renderPickPager('#matPickPager', page, st.total, PICK_PAGE_SIZE);
    if (list) list.scrollTop = 0;
    if (hint) hint.textContent = rows.length
      ? (kw ? '搜索“' + kw + '”：' : '') + (st.mode === 'gap-code'
        ? '选中后只回填 ERP 编码，不改名称/规格；仍需点「一次性保存全部」落库'
        : '选中后回填名称/规格(尺寸)/ERP编码（物料库有值时）；价格按物料库单价，保存后重算')
      : (kw ? '搜索“' + kw + '”：没有匹配项，可换关键词' : '物料库暂无数据，可先在基础数据补物料');
  } catch (e) {
    if (seq !== st.seq) return;
    st.rows = [];
    st.total = 0;
    st.page = 1;
    if (list) list.innerHTML = '<div class="mat-pick-empty">物料库读取失败：' + esc(e.message || e) + '</div>';
    renderPickPager('#matPickPager', 1, 0, PICK_PAGE_SIZE);
    if (hint) hint.textContent = '物料库读取失败，稍后重试';
  } finally {
    if (seq === st.seq) st.loading = false;
  }
}

function openMaterialPicker(mode, rid) {
  const st = state.matPick;
  st.mode = mode;
  st.rid = rid;
  if ((mode === 'gap' || mode === 'gap-code') && state.gapFix) captureGapDraft(state.gapFix);
  const title = $('#matPickModal h3');
  if (title) title.textContent = mode === 'gap-code' ? '选择物料历史号' : '选择物料';
  const sub = $('#matPickSub');
  if (sub) {
    const row = (mode === 'gap' || mode === 'gap-code')
      ? ((state.gapFix && state.gapFix.rows) || []).find((r) => r.rid === rid)
      : state.rows.find((r) => r.rid === rid);
    const n = (row && row.node) || {};
    sub.textContent = mode === 'gap-code'
      ? '为「' + (n.name || n.part_no || '当前行') + '」选择 ERP 物料历史号；只回填 ERP 编码，不改名称/规格。'
      : '为「' + (n.name || n.part_no || '当前行') + '」选择物料库物料；会带回名称/规格(物料尺寸)/ERP编码，图纸净尺寸不改写。';
  }
  const inp = $('#matPickSearch');
  if (inp) inp.value = '';
  $('#matPickModal').classList.add('show');
  loadMatPick('', { page: 1 });
  setTimeout(() => { if (inp) inp.focus(); }, 30);
}

function closeMaterialPicker() {
  clearTimeout(state.matPick.timer);
  state.matPick.seq += 1;
  $('#matPickModal').classList.remove('show');
  state.matPick.mode = '';
  state.matPick.rid = '';
}

/* --------------------------------------------------------------------------
   ERP 编号弹窗选择（规则编辑用）
   数据源：后端 /api/erp/code_candidates，只读本地同步表与物料快照，不请求 ERP。
   -------------------------------------------------------------------------- */
function renderErpCodeRows(items) {
  const list = $('#erpCodeList');
  const cnt = $('#erpCodeCount');
  const st = state.erpPick;
  const arr = Array.isArray(items) ? items : [];
  if (cnt) cnt.textContent = pickCountText(arr.length, st.total);
  if (!list) return;
  if (!arr.length) {
    list.innerHTML = '<div class="mat-pick-empty">没有匹配的 ERP 编号；换个关键词，或确认本地主数据已同步。</div>';
    return;
  }
  list.innerHTML = arr.map((r) => '<button class="mat-opt" type="button" data-erp-code="'
    + esc(r.code) + '" data-erp-name="' + esc(r.name) + '">'
    + '<b>' + esc(r.name) + '</b>'
    + '<span class="mat-opt-key">' + esc(r.code) + '</span>'
    + '<span class="mat-opt-meta">'
    + '<span class="mat-opt-src' + (Number(r.goods_type) === 1 ? ' prod' : '') + '">'
    + esc(r.type_label || '') + '</span>'
    + (r.spec ? '<span>' + esc(r.spec) + '</span>' : '')
    + (r.extra && r.extra !== r.code ? '<span>键 ' + esc(r.extra) + '</span>' : '')
    + '</span></button>').join('');
}

function renderErpCodeFilter() {
  $$('#erpCodeFilter [data-erp-gt]').forEach((b) => {
    b.classList.toggle('on', String(b.dataset.erpGt) === String(state.erpPick.goodsType));
  });
}

async function loadErpCodeCandidates(q) {
  const st = state.erpPick;
  st.q = q || '';
  st.seq += 1;
  const seq = st.seq;
  st.loading = true;
  const list = $('#erpCodeList');
  const hint = $('#erpCodeHint');
  if (list) list.innerHTML = '<div class="mat-pick-empty">正在搜索本地 ERP 主数据…</div>';
  const cnt = $('#erpCodeCount');
  if (cnt) cnt.textContent = '—';
  if (hint) hint.textContent = '正在读本地同步表 / 物料快照…';
  try {
    const data = await API.erpCodeCandidates(q || '', st.goodsType);
    if (seq !== st.seq) return;
    st.items = (data && data.items) || [];
    st.total = Number((data && data.total) || st.items.length) || st.items.length;
    renderErpCodeRows(st.items);
    if (hint) {
      const errs = (data && data.errors) || [];
      hint.textContent = errs.length
        ? ('部分主数据读取失败：' + errs.join('；'))
        : (st.items.length ? '选中后只回填 ERP 编号，不请求 ERP 接口'
          : '没有候选；可换关键词，或直接用手工编号兜底');
    }
  } catch (e) {
    if (seq !== st.seq) return;
    st.items = [];
    st.total = 0;
    renderErpCodeRows([]);
    if (list) list.innerHTML = '<div class="mat-pick-empty">ERP 编号候选读取失败：' + esc(e.message || e) + '</div>';
    if (hint) hint.textContent = '候选读取失败，稍后重试';
  } finally {
    if (seq === st.seq) st.loading = false;
  }
}

function applyErpCode(code) {
  const cd = String(code || '').trim();
  if (!cd) return;
  const inp = state.erpPick.target || $('[data-f="code"]', $('#ruleForm'));
  if (inp) {
    inp.value = cd;
    inp.dataset.picked = '1';
  }
  closeErpCodePicker();
  const hint = $('#ruleFormHint');
  if (hint) hint.textContent = '已选 ERP编号：' + cd;
}

function openErpCodePicker() {
  const st = state.erpPick;
  st.target = $('[data-f="code"]', $('#ruleForm'));
  const gtEl = $('[data-f="goods_type"]', $('#ruleForm'));
  st.goodsType = gtEl ? (Number(gtEl.value) || 0) : 0;
  renderErpCodeFilter();
  const inp = $('#erpCodeSearch');
  if (inp) inp.value = '';
  const manual = $('#erpCodeManual');
  if (manual) manual.value = '';
  const sub = $('#erpCodeSub');
  if (sub) {
    sub.textContent = '只读本地同步的产品/部件/材料主数据；当前规则适用：'
      + ({ 0: '全部类型', 1: '产品', 2: '材料', 3: '部件' }[st.goodsType] || '全部类型')
      + '。解析阶段不会请求 ERP。';
  }
  $('#erpCodeModal').classList.add('show');
  loadErpCodeCandidates('');
  setTimeout(() => { if (inp) inp.focus(); }, 30);
}

function closeErpCodePicker() {
  $('#erpCodeModal').classList.remove('show');
}


/* --------------------------------------------------------------------------
   部件库搜索选择器（BOM 名称列「选部件」/ 产品行「选产品」）
   - 标准部件：erp_goods_part（ERP 部件资料，fGoodsType=3）
   - 部件分类库：erp_goods_other 且 fGoodsType=A（ERP 部件分类库）
   - 产品资料：erp_goods_product（ERP 产品主档，fGoodsType=1）
   - 选中后回填 名称 / ERP编码 / 规格 / 净尺寸，不覆盖工序与上下级
   - 旧数据和新加的空行都走同一个入口
   -------------------------------------------------------------------------- */
const PART_PICK_SRC = {
  std: { label: '标准部件', table: 'erp_goods_part', filters: '' },
  cat: {
    label: '部件分类库（带ERP号）', table: 'erp_goods_other',
    filters: JSON.stringify([{ col: 'fGoodsType', val: 'A' }])
  },
  prod: { label: '产品资料', table: 'erp_goods_product', filters: '' }
};
// 部件/产品选择器：打开调用加载接口（不带 q）取第 1 页；输入关键词才调用搜索接口；上一页/下一页翻页，每页 20 条。
const PART_PICK_PAGE_SIZE = 20;

function partPickSource(r) {
  const s = String((r && r.__part_source) || 'std');
  return PART_PICK_SRC[s] ? s : 'std';
}

function partPickRowLabel(r) {
  const code = String((r && (r.fGoodsCode || r.code)) || '').trim();
  const name = String((r && (r.fGoodsName || r.name)) || code).trim();
  const spec = String((r && (r.fSizeDesc || r.spec)) || '').trim();
  const l = Number((r && r.fnl) || 0);
  const w = Number((r && r.fnw) || 0);
  const h = Number((r && r.fnh) || 0);
  const dims = l > 0 && w > 0 ? (l + '×' + w + (h > 0 ? '×' + h : '')) : '';
  const unit = String((r && (r.fStdUnit || r.unit)) || '').trim();
  const src = partPickSource(r);
  return {
    code: code, name: name || code, spec: spec || dims,
    l: l, w: w, h: h, unit: unit, src: src,
    meta: [code ? ((src === 'cat' ? '分类码 ' : (src === 'prod' ? '产品编码 ' : '编码 ')) + code) : '', spec || dims, unit ? '单位 ' + unit : ''].filter(Boolean)
  };
}

function renderPartPickRows(rows) {
  const list = $('#partPickList');
  const cnt = $('#partPickCount');
  if (!list) return;
  const arr = Array.isArray(rows) ? rows : [];
  if (cnt) cnt.textContent = pickCountText(arr.length, state.partPick.total);
  if (!arr.length) {
    const src = PART_PICK_SRC[state.partPick.src] || PART_PICK_SRC.std;
    list.innerHTML = '<div class="mat-pick-empty">没有匹配的' + esc(src.label)
      + '；换个名称/编码再搜，或先在基础数据里补资料。</div>';
    return;
  }
  list.innerHTML = arr.map((r) => {
    const d = partPickRowLabel(r);
    const src = PART_PICK_SRC[d.src] || PART_PICK_SRC.std;
    return '<button class="mat-opt" type="button" data-part-code="' + esc(d.code)
      + '" data-part-src="' + esc(d.src) + '">'
      + '<b>' + esc(d.name) + '</b>'
      + '<span class="mat-opt-key">' + esc(d.code || '无编码') + '</span>'
      + '<span class="mat-opt-meta"><span class="mat-opt-src' + (d.src === 'cat' ? ' cat' : (d.src === 'prod' ? ' prod' : ''))
      + '">' + esc(src.label) + '</span>'
      + d.meta.map((x) => '<span>' + esc(x) + '</span>').join('') + '</span>'
      + '</button>';
  }).join('');
}

function renderPartPickFilter() {
  const st = state.partPick;
  const bar = $('#partPickFilter');
  if (bar) bar.style.display = st.src === 'prod' ? 'none' : '';
  $$('#partPickFilter [data-part-source]').forEach((b) => {
    b.classList.toggle('on', String(b.dataset.partSource || '') === st.src);
  });
}

async function loadPartPick(q, opt) {
  const st = state.partPick;
  const src = PART_PICK_SRC[st.src] || PART_PICK_SRC.std;
  const kw = String(q || '').trim();
  const page = Math.max(1, Number(opt && opt.page) || 1);
  st.q = kw;
  st.page = page;
  st.seq += 1;
  const seq = st.seq;
  const list = $('#partPickList');
  const cnt = $('#partPickCount');
  const hint = $('#partPickHint');
  st.loading = true;
  if (list) list.innerHTML = '<div class="mat-pick-empty">' + (kw ? '正在搜索' : '正在加载') + esc(src.label) + '…</div>';
  if (cnt) cnt.textContent = '—';
  renderPickPager('#partPickPager', page, 0, PART_PICK_PAGE_SIZE);
  if (hint) hint.textContent = kw ? '正在搜索' + src.label + '…' : '正在加载' + src.label + '…';
  try {
    const params = { page: page, limit: PART_PICK_PAGE_SIZE, filters: src.filters };
    const data = kw
      ? await API.tableSearch(src.table, Object.assign({}, params, { q: kw }))
      : await API.tableList(src.table, params);
    if (seq !== st.seq) return;
    const rows = ((data && data.rows) || []).map((r) => Object.assign({}, r, { __part_source: st.src }));
    st.total = Number((data && data.total) || 0) || rows.length;
    st.page = page;
    st.rows = rows;
    renderPartPickRows(rows);
    renderPickPager('#partPickPager', page, st.total, PART_PICK_PAGE_SIZE);
    if (list) list.scrollTop = 0;
    if (hint) hint.textContent = rows.length
      ? (kw ? '搜索“' + kw + '”：' : '') + '当前：' + src.label + (st.src === 'cat'
        ? '；只回填当前行的分类码（写入本行 ERP 编码），不改名称、不影响其他部件，仍需点「一次性保存」落库'
        : (st.src === 'prod'
          ? '；选中后回填名称/产品编码/规格/净尺寸，仍需点「一次性保存」落库'
          : '；选中后回填名称/ERP编码/规格/净尺寸，仍需点「一次性保存」落库'))
      : (kw ? '没有匹配的' + src.label + '，可换关键词' : src.label + '暂无数据，可先在基础数据补资料');
  } catch (e) {
    if (seq !== st.seq) return;
    st.rows = [];
    st.total = 0;
    st.page = 1;
    if (list) list.innerHTML = '<div class="mat-pick-empty">' + esc(src.label)
      + '读取失败：' + esc(e.message || e) + '</div>';
    renderPickPager('#partPickPager', 1, 0, PART_PICK_PAGE_SIZE);
    if (hint) hint.textContent = src.label + '读取失败，稍后重试';
  } finally {
    if (seq === st.seq) st.loading = false;
  }
}

function openPartPicker(rid, mode) {
  const pickMode = mode || 'row';
  const row = pickMode === 'gap'
    ? ((state.gapFix && state.gapFix.rows) || []).find((r) => r.rid === rid)
    : (state.rows || []).find((r) => r.rid === rid);
  if (!row) { toast('找不到当前行'); return; }
  clearTimeout(state.partPick.timer);
  state.partPick.mode = pickMode;
  state.partPick.rid = rid;
  const n = row.node || {};
  /* ★ 2026-11-30（用户实报「产品的选历史咋成了选部件去了」）：
     缺口弹窗里产品行点「选历史」也走 openPartPicker(rid,'gap')；旧实现只在
     pickMode==='row' 时判产品，于是产品行被当成部件，弹出了 PART LIBRARY。
     这里改为按节点身份判（type/kind/node_class/category/is_product 任一命中），
     不依赖从哪个弹窗进来。 */
  const isProductRow = !!(n.type === 'product' || n.kind === 'product'
    || n.node_class === 'product' || n.node_class === 'product_node'
    || n.category === '产品' || n.is_product);
  state.partPick.src = isProductRow ? 'prod' : 'std';
  renderPartPickFilter();
  const kicker = $('#partPickKicker');
  const title = $('#partPickTitle');
  if (kicker) kicker.textContent = isProductRow ? 'PRODUCT LIBRARY' : 'PART LIBRARY';
  if (title) title.textContent = isProductRow ? '选择产品' : '选择部件';
  const sub = $('#partPickSub');
  if (sub) {
    sub.textContent = pickMode === 'gap'
      ? (isProductRow
        ? '为「' + (n.name || '当前产品') + '」选择 ERP 产品历史号；只回填 ERP编码，不改名称/规格。'
        : '为「' + (n.name || n.part_no || '当前行') + '」选择 ERP 部件历史号；只回填 ERP编码，不改名称/规格。')
      : (isProductRow
        ? '为「' + (n.name || '当前产品') + '」选择产品资料；回填名称/产品编码/规格/净尺寸，不改下级结构。'
        : '为「' + (n.name || '当前行') + '」选择部件条目；标准部件回填名称/编码/规格/净尺寸；部件分类库只回填当前行的分类码（写入本行 ERP 编码），不改名称、不影响其他部件。');
  }
  const inp = $('#partPickSearch');
  if (inp) {
    inp.value = '';
    inp.placeholder = isProductRow
      ? '搜索产品名称 / 产品编码 / 规格关键词'
      : '搜索部件名称 / 部件编码 / 规格关键词';
  }
  $('#partPickModal').classList.add('show');
  loadPartPick('', { page: 1 });
  setTimeout(() => { if (inp) inp.focus(); }, 30);
}

function closePartPicker() {
  clearTimeout(state.partPick.timer);
  state.partPick.seq += 1;
  $('#partPickModal').classList.remove('show');
  state.partPick.rid = '';
  state.partPick.mode = '';
  state.partPick.keepOpen = false;
}

function applyProductToRow(row, item) {
  if (!row || !item) return false;
  const n = row.node || {};
  const code = String(item.code || '').trim();
  const name = String(item.name || code).trim();
  if (!name) { toast('该产品条目没有名称'); return false; }
  const oldName = String(n.name || '').trim();
  const prefix = String(n.product_prefix || '').trim();
  const target = findPart(row);
  if (target) {
    // 老记录里产品名命中一条真实顶层部件行：沿用部件编辑链路，保存后由
    // _attach_product_erp 的 ① parts 同名行回填产品编码。
    setEdit(row, 'name', name);
    if (code) setEdit(row, 'erp_material_code', code);
    else setEdit(row, 'erp_material_code', '');
    if (item.spec) setEdit(row, 'spec', item.spec);
    ['l', 'w', 'h'].forEach((k, i) => {
      const v = Number(item[k]);
      if (Number.isFinite(v) && v > 0) setEdit(row, ['net_l', 'net_w', 'net_h'][i], v);
    });
  } else {
    // 建树合成出来的产品节点（当前 BTT1174 就是这种）：parts 里没有对应行，
    // 不能走 setEdit（会提示“没有可落库的部件记录”）。产品名同步到该产品
    // 前缀下所有行，保存时随 rows 一起落库；产品编码由 saveBom 的 product
    // 字段交给后端写 erp_bom_link（tree|product|…）。
    n.name = name;
    n.erp_material_code = code;
    if (item.spec) n.spec = item.spec;
    ['l', 'w', 'h'].forEach((k, i) => {
      const v = Number(item[k]);
      if (Number.isFinite(v) && v > 0) n[['net_l', 'net_w', 'net_h'][i]] = v;
    });
  }
  if (state.data) {
    state.data.product_name = name;
    if (code) state.data.product_code = code;
  }
  const sameProduct = (p) => (prefix
    ? String(p.product_prefix || '') === prefix
    : (!p.product_prefix || String(p.product_name || '') === oldName));
  (state.parts || []).forEach((p) => {
    if (sameProduct(p)) p.product_name = name;
  });
  (state.rows || []).forEach((r) => {
    if (r.node && sameProduct(r.node)) r.node.product_name = name;
  });
  state.structuralDirty = true;
  state.productDirty = true;
  renderBomTable();
  renderBomSummary();
  updateEditBar();
  toast('已选择产品：' + name
    + (code ? '；产品编码 ' + code + ' 已回填' : '')
    + '，点「一次性保存」落库');
  return true;
}

function applyPartToRow(row, item) {
  if (!row || !item) return false;
  const isProductRow = row.node && (row.node.type === 'product' || row.node.kind === 'product');
  if (isProductRow) return applyProductToRow(row, item);
  let target = editTarget(row);
  // 部件行没有 assemblies 记录：选部件时先补一条真实部件行，
  // 否则编辑永远找不到落库对象（旧逻辑只会 toast「没有独立部件记录」）。
  if (!target) target = ensureAsmTargetForRow(row);
  if (!target) {
    toast('该行没有可落库的部件记录，不能选择部件：' + ((row.node && row.node.name) || ''));
    return false;
  }
  const src = PART_PICK_SRC[String(item.src || 'std')]
    ? String(item.src || 'std') : 'std';
  const code = String(item.code || '').trim();
  const name = String(item.name || code).trim();
  /* ★ 2026-11-28（用户实报「选历史部件分类库不能破坏之前的BOM树，只改新增部件」）：
     分类库是「这一行的 ERP 类别」，不是「把这一行改名成历史部件」。
     旧逻辑先 setEdit(name) → 新增部件被改成历史同名部件（如「背板」），
     保存建树时和历史部件同名，容易被合并/顶掉。
     这里分类库分支只改当前行的分类字段，名称/件号保持新增行自己的身份；
     历史部件一个字段都不动。 */
  if (src !== 'cat' && name) setEdit(row, 'name', name);
  if (src === 'cat') {
    if (code) setEdit(row, 'sort_code', code);
    // 保留既有口径：分类码同时写入当前行的 ERP 编码；但只限当前行。
    if (code) setEdit(row, 'erp_material_code', code);
    const tgt = editTarget(row);
    if (tgt && name) {
      tgt.sort_name = name;
      row.node.sort_name = name;
    }
    if (item.spec) setEdit(row, 'spec', item.spec);
    ['l', 'w', 'h'].forEach((k, i) => {
      const v = Number(item[k]);
      if (Number.isFinite(v) && v > 0) setEdit(row, ['net_l', 'net_w', 'net_h'][i], v);
    });
    renderBomTable();
    toast('已设置当前部件的分类：' + name + (code ? '（分类码 ' + code + ' 已写入本行）' : '')
      + '；其他部件不受影响，点「一次性保存」落库');
    return true;
  }
  if (code) setEdit(row, 'erp_material_code', code);
  if (item.spec) setEdit(row, 'spec', item.spec);
  ['l', 'w', 'h'].forEach((k, i) => {
    const v = Number(item[k]);
    if (Number.isFinite(v) && v > 0) setEdit(row, ['net_l', 'net_w', 'net_h'][i], v);
  });
  if (!isProductRow && code && String(target.part_no || '').startsWith('NEW')) {
    target.part_no = code;
    row.node.part_no = code;
  }
  renderBomTable();
  toast('已选择' + (isProductRow ? '产品' : '部件') + '：' + name
    + (code ? '；' + (isProductRow ? '产品编码' : 'ERP编码') + ' ' + code + ' 已回填' : '')
    + '，点「一次性保存」落库');
  return true;
}

function applyPartToGap(rid, item) {
  const fix = state.gapFix;
  if (!fix || !item) return false;
  const src = String(item.src || 'std') === 'cat'
    ? 'cat' : (String(item.src || 'std') === 'prod' ? 'prod' : 'std');
  const code = String(item.code || '').trim();
  if (!code) { toast('这个' + (src === 'prod' ? '产品' : '部件') + '条目没有编码'); return false; }
  captureGapDraft(fix);
  const draft = fix.draft[rid] || (fix.draft[rid] = {});
  draft.erp_material_code = code;
  const inp = $('#gapFixBody input[data-gap-rid="' + String(rid).replace(/"/g, '\\"') + '"][data-gap-field="erp_material_code"]');
  if (inp) {
    inp.value = code;
    inp.classList.add('changed');
  }
  renderGapFix();
  toast('已选择' + (src === 'cat' ? '部件分类码' : (src === 'prod' ? '产品历史编码' : '历史 ERP 编码')) + '：' + code + '；仍需点「一次性保存」落库');
  return true;
}

function choosePart(code, src) {
  const st = state.partPick;
  if (!code) return;
  const wantSrc = PART_PICK_SRC[String(src || 'std')]
    ? String(src || 'std') : 'std';
  const item = (st.rows || []).find((x) => String(x.fGoodsCode || x.code || '') === String(code)
    && partPickSource(x) === wantSrc);
  if (!item) return;
  if (st.mode === 'gap') {
    applyPartToGap(st.rid, partPickRowLabel(item));
    closePartPicker();
    return;
  }
  const row = (state.rows || []).find((r) => r.rid === st.rid);
  if (row) applyPartToRow(row, partPickRowLabel(item));
  // 分类库选完只设分类，保持弹窗让用户切「标准部件（带编号）」补 ERP 编码。
  if (state.partPick.keepOpen) {
    state.partPick.keepOpen = false;
    return;
  }
  closePartPicker();
}

function applyMaterialToRow(row, key, name, code, meta) {
  if (!row || !findPart(row)) return false;
  const display = name || key;
  setEdit(row, 'material', key);
  // 材料行名称与计价键同源；只对材料行改名称，部件行保持自己的名称
  if (isMaterialNode(row.node)) setEdit(row, 'name', display);
  // ★ 2026-11-27（用户实报）：选物料后 ERP编码列不跟着变。
  // ★ 2026-11-28（用户再次实报「我换了材料，erp编号没有变化」）：旧实现只在编码为空时
  //   回填，上一版材料的号（如 DB01）会一直赖在行上。材料是材料行 ERP 号的唯一身份，
  //   换材料就必须换成新材料的号；新材料没号就清空旧号，交给后端按物料键重新匹配。
  const mc = String(code || '').trim();
  if (isMaterialNode(row.node)) {
    setEdit(row, 'erp_material_code', mc);
    row.node.erp_match_status = mc ? 'matched' : '';
  }
  /* ★ 2026-11-28（用户实报「选材料了，尺寸没带回树表」）：
     物料库规格（如 2440*1220*16）回填到「规格」列；只补「规格空 + 净尺寸也空」的行，
     不覆盖图纸已有的规格（管材 Ø44x2.0 这类），更不动净长/净宽/净高。 */
  const sp = String((meta && meta.spec) || '').trim();
  const hasSpec = String(editedValue(row, 'spec') || '').trim();
  const noNet = ['net_l', 'net_w', 'net_h'].every((k) => {
    const v = Number(editedValue(row, k));
    return !Number.isFinite(v) || v <= 0;
  });
  // ★ 2026-11-28（用户实报「换了材料保存没更新」）：材料行（含手工新增的材料）
  //   规格空就补物料库尺寸 —— 即便它带着宿主板件的净尺寸（2440×1220×16），
  //   那三格是「这块料本身的尺寸」，不改写；部件行仍只在净尺寸全空时才补，
  //   避免覆盖图纸规格。规格已有值一律不覆盖。
  const isMatRow = isMaterialNode(row.node)
    || String((row.node && row.node.category) || '') === '材料';
  const willFillSpec = !!(sp && !hasSpec && (noNet || isMatRow));
  if (willFillSpec) setEdit(row, 'spec', sp);
  row.node.material = key;
  /* ★ 2026-11-28：物料库价先作为「待保存」展示值挂到行上（价格是后端返回的数据，不是前端算的）；
     保存后由后端按物料库单价重算材料费，_mat_pick 随之失效。 */
  if (meta && meta.price != null && Number.isFinite(Number(meta.price))) {
    row.node._mat_pick = { price: Number(meta.price), unit: String(meta.priceUnit || ''), spec: sp };
  }
  if (isMaterialNode(row.node)) row.node.name = display;
  row.node._mat_disp = display;
  delete row.node._mat_placeholder;
  delete row.node._mat_gap;
  renderBomTable();
  const priceTxt = (meta && meta.price != null && Number.isFinite(Number(meta.price)))
    ? '（物料库 ¥' + fmt(Number(meta.price)) + (meta.priceUnit ? '/' + meta.priceUnit : '') + '）' : '';
  toast('已选择物料：' + display + priceTxt
    + (willFillSpec ? '；规格 ' + sp + ' 已回填' : '')
    + (mc ? '；ERP编码 ' + mc : '') + '；单价/材料费按物料库价，保存后重算');
  return true;
}

function chooseMaterial(key, name, code, meta) {
  const st = state.matPick;
  const k = String(key || '').trim();
  if (!k) return;
  const mc = String(code || '').trim();
  const sp = String((meta && meta.spec) || '').trim();
  const tk = String((meta && meta.thick) || '').trim();
  st.specFilled = false;
  if (st.mode === 'gap-code') {
    const rid = st.rid;
    if (!mc) {
      toast('所选物料没有 ERP 编码，不能作为历史号；请换一条带编码的物料');
      return;
    }
    const q = rid ? '[data-gap-rid="' + String(rid).replace(/"/g, '\\"') + '"]' : '';
    const inp = rid
      ? $('#gapFixBody ' + q + ' [data-gap-field="erp_material_code"]')
      : null;
    const fix = state.gapFix;
    if (fix && rid) {
      // renderGapFix 会先 captureGapDraft；先同步输入框，避免刚选中的编码被旧 DOM 空值覆盖。
      if (inp) {
        inp.value = mc;
        inp.classList.add('changed');
      }
      fix.draft = fix.draft || {};
      (fix.draft[rid] || (fix.draft[rid] = {})).erp_material_code = mc;
      renderGapFix();
    } else if (inp) {
      inp.value = mc;
      inp.classList.add('changed');
    }
    closeMaterialPicker();
    toast('已选物料历史号：' + mc + '；只回填 ERP 编码，名称/规格不变');
    return;
  }
  if (st.mode === 'gap') {
    const rid = st.rid;
    const q = rid ? '[data-gap-rid="' + String(rid).replace(/"/g, '\\"') + '"]' : '';
    const inp = rid
      ? $('#gapFixBody ' + q + ' [data-gap-field="material"]')
      : null;
    if (inp) {
      inp.value = k;
      inp.dataset.matDisp = String(name || k);
      inp.classList.add('changed');
    }
    // 缺口弹窗同一条口径：选物料顺带回填 ERP编码（没填过才回填）
    const fix = state.gapFix;
    if (fix && rid) {
      /* ★ 2026-11-28（用户实报「单价我需要输入数据」）：选完物料要让单价框立刻可用。
         以前这里只改输入框 value，单价框的物料键还是打开弹窗时那个空值 → 永远「先定材质/物料键」。
         现在把物料写进草稿、按草稿重画（单价框拿到新键），再补拉这个键的单价。 */
      fix.draft = fix.draft || {};
      (fix.draft[rid] || (fix.draft[rid] = {})).material = k;
      /* ★ 2026-11-28：物料库的尺寸/板厚一并回填到规格、板厚。
         规格只补「规格空 + 净尺寸也空」的行（和树表模式同一条口径），不覆盖已填。 */
      if (sp || tk) {
        const dft = fix.draft[rid];
        const rowG = ((fix.rows || []).find((x) => x.rid === rid) || {}).node || {};
        const hasSpecG = String(rowG.spec || '').trim();
        const noNetG = ['net_l', 'net_w', 'net_h'].every((kk) => {
          const vv = Number(rowG[kk]);
          return !Number.isFinite(vv) || vv <= 0;
        });
        const specInp = sp ? $('#gapFixBody ' + q + ' [data-gap-field="spec"]') : null;
        if (specInp && !hasSpecG && noNetG && !String(specInp.value || '').trim()) {
          specInp.value = sp;
          specInp.classList.add('changed');
          dft.spec = sp;
          st.specFilled = true;
        }
        const thickInp = tk ? $('#gapFixBody ' + q + ' [data-gap-field="thickness"]') : null;
        if (thickInp && !String(thickInp.value || '').trim()) {
          thickInp.value = tk;
          thickInp.classList.add('changed');
          dft.thickness = tk;
        }
      }
      /* renderGapFix 开头会 captureGapDraft（按现有输入框重收草稿），所以 ERP 编码必须
         先落到输入框里再重画 —— 只写草稿会被这次 capture 用旧输入值冲掉。 */
      /* ★ 2026-11-28（用户实报「我换了材料，ERP编号没有变化」）：缺口弹窗与树表同一条
         口径 —— 换材料就换成新材料的 ERP 号；新材料没号就清空旧号，不能再「没填过才回填」
         把上一版材料的号留在行上。 */
      const codeInp = $('#gapFixBody ' + q + ' [data-gap-field="erp_material_code"]');
      if (codeInp) {
        codeInp.value = mc;
        codeInp.classList.add('changed');
      }
      (fix.draft[rid] || (fix.draft[rid] = {})).erp_material_code = mc;
      renderGapFix();
      const keyNow = gapRowMaterialKey(rid, fix);
      if (keyNow && (fix.keys || []).indexOf(keyNow) < 0) {
        fix.keys = (fix.keys || []).concat([keyNow]);
        loadGapPrices(fix);            // 新物料键补拉单价；命中缓存会立刻回填
      }
      toast('已选择物料：' + String(name || k)
        + (st.specFilled ? '；规格 ' + sp + ' 已回填' : '') + (tk ? '；板厚 ' + tk + ' 已回填' : '')
        + '；物料单价见下方输入框，仍需点「一次性保存」落库');
    }
  } else if (st.mode === 'table') {
    const row = state.rows.find((r) => r.rid === st.rid);
    if (row) applyMaterialToRow(row, k, name || k, mc, meta);
  }
  closeMaterialPicker();
}

function openGapMaterialPicker(rid) {
  openMaterialPicker('gap', rid);
}

/* ★ 2026-11-27（用户口径「缺口一次性保存得支持补材料的新增接口」）：
   物料库搜不到的物料，在缺口面板里直接新增一条到本地物料主档；
   保存后把 match_key / 名称 / 编码回填到这一行，再由「一次性保存全部」落库。 */
/* ★ 2026-11-28（用户口径「新增是部件，必须分类；材料新增字段太少」）：
   分类下拉统一从后端 /api/cad_parse_parts/tree 下发的 sort_options 取，
   type=2 材料 / type=3 部件；前端只渲染，不自己拼 ERP 分类表。 */
/* ★ 2026-11-28：ERP 分类下拉里的「全部 / 部件分类库」是选择器占位，不是可写的
   sort_code；旧逻辑把它们当候选，选中后取号会送无效分类。这里统一剔除。 */
function isPickerPlaceholderSort(x) {
  const code = String((x && x.code) || '').trim();
  const name = String((x && x.name) || '').trim();
  return code === 'All Sort' || code === 'PartLib Sort'
    || name === '全部' || name === '部件分类库';
}

function sortOptionsByType(type) {
  const arr = ((state.data && state.data.sort_options) || []);
  const t = String(type || '').toUpperCase();
  return arr.filter((x) => !isPickerPlaceholderSort(x)
    && (!t || String(x.type || '').toUpperCase() === t));
}

function fillSortSelect(id, type, selected) {
  const el = document.getElementById(id);
  if (!el) return;
  const cur = String(selected || '').trim();
  const arr = sortOptionsByType(type);
  el.innerHTML = '<option value="">选分类（必选）</option>'
    + arr.map((x) => '<option value="' + esc(x.code) + '"'
      + (String(x.code) === cur ? ' selected' : '') + '>'
      + esc((x.name || x.code) + '（' + x.code + '）') + '</option>').join('')
    + ((cur && !arr.some((x) => String(x.code) === cur))
      ? '<option value="' + esc(cur) + '" selected>' + esc(cur) + '（当前）</option>' : '');
  el.value = cur;
}

function sortSelectName(id) {
  const el = document.getElementById(id);
  if (!el || el.selectedIndex < 0) return '';
  const opt = el.options[el.selectedIndex];
  return String((opt && opt.textContent) || '').replace(/（[^）]*）\s*$/, '').trim();
}

function inputVal(id) {
  return String(((document.getElementById(id) || {}).value) || '').trim();
}

function numVal(id) {
  const v = inputVal(id);
  if (!v) return null;
  const n = Number(v.replace(/,/g, ''));
  return Number.isFinite(n) ? n : null;
}

function openMatCreate(rid) {
  if (!state.data) { toast('请先读取 BOM'); return; }
  const row = (state.gapFix && (state.gapFix.rows || [])).find((r) => r.rid === rid) || null;
  state.matCreateRid = rid || '';
  const n = (row && row.node) || {};
  const nm = $('#matCreateName');
  const sp = $('#matCreateSpec');
  const un = $('#matCreateUnit');
  const pu = $('#matCreatePurchaseUnit');
  if (nm) nm.value = n._mat_disp || n.name || '';
  if (sp) sp.value = n.spec || '';
  fillSortSelect('matCreateSort', '2', n.mat_sort_code || '');
  if (un) {
    // 下拉只显示单位名称，option.value 是入库编码；没有原值时默认「个（piece）」
    un.innerHTML = unitOptions().length
      ? unitOptionsHtml(n.usage_unit || n.unit || 'piece')
      : '<option value="piece">piece</option>';
  }
  if (pu) {
    pu.innerHTML = unitOptions().length
      ? unitOptionsHtml(n.purchase_unit || n.usage_unit || n.unit || 'piece')
      : '<option value="piece">piece</option>';
  }
  ['matCreateBrand', 'matCreateFinish', 'matCreateDensity', 'matCreatePrice',
   'matCreatePriceBasis', 'matCreateSupplier', 'matCreateCode'].forEach((id) => {
    const el = document.getElementById(id);
    if (el) el.value = '';
  });
  const th = $('#matCreateThickness');
  if (th) th.value = n.thickness != null ? String(n.thickness) : '';
  const len = $('#matCreateLength');
  if (len) len.value = n.net_l != null ? String(n.net_l) : '';
  const wid = $('#matCreateWidth');
  if (wid) wid.value = n.net_w != null ? String(n.net_w) : '';
  const hgt = $('#matCreateHeight');
  if (hgt) hgt.value = n.net_h != null ? String(n.net_h) : '';
  const msg = $('#matCreateMsg');
  if (msg) msg.textContent = rid ? '新增后回填到当前行；ERP 编号在一次性保存时批量取号' : '新增后请在缺口面板里为行选择该物料';
  $('#matCreateModal').classList.add('show');
  if (nm) nm.focus();
}

async function saveMatCreate() {
  if (!state.data || !state.key) { toast('请先读取 BOM'); return; }
  const name = inputVal('matCreateName');
  if (!name) { toast('物料名称不能为空'); return; }
  const sortCode = inputVal('matCreateSort');
  if (!sortCode) { toast('请先选择物料分类（ERP 分类编号）'); return; }
  const body = {
    name: name,
    sort_code: sortCode,
    category: sortSelectName('matCreateSort'),
    spec: inputVal('matCreateSpec'),
    unit: inputVal('matCreateUnit'),
    usage_unit: inputVal('matCreateUnit'),
    purchase_unit: inputVal('matCreatePurchaseUnit'),
    price: inputVal('matCreatePrice'),
    code: inputVal('matCreateCode'),
    brand: inputVal('matCreateBrand'),
    std_thickness: numVal('matCreateThickness'),
    finish: inputVal('matCreateFinish'),
    density: numVal('matCreateDensity'),
    supplier: inputVal('matCreateSupplier'),
    price_basis: inputVal('matCreatePriceBasis'),
    length_mm: numVal('matCreateLength'),
    width_mm: numVal('matCreateWidth'),
    height_mm: numVal('matCreateHeight')
  };
  const btn = $('#matCreateSave');
  const msg = $('#matCreateMsg');
  if (btn) btn.disabled = true;
  if (msg) msg.textContent = '写入物料主档…';
  try {
    const r = await API.materialCreate(state.key, body);
    if (!r || r.ok === false) throw new Error((r && (r.error || r.msg)) || '新增物料失败');
    const mk = String(r.match_key || '').trim();
    const disp = String(r.name || name).trim();
    const code = String(r.material_code || body.code || '').trim();
    /* 回填到当前缺口行：material 写物料键，name 写显示名，ERP 编码只补空 */
    const rid = state.matCreateRid || '';
    const fix = state.gapFix;
    const row = (fix && (fix.rows || [])).find((x) => x.rid === rid) || null;
    if (row && mk) {
      const part = findPart(row);
      if (part) {
        if (setEdit(row, 'material', mk)) {
          setEdit(row, 'name', disp);
        }
        if (code) setEdit(row, 'erp_material_code', code);
        // ★ 2026-11-28：新建物料本身没有 ERP 号时，不能沿用这一行原来的旧号；
        //   清空后由「一次性保存全部」按分类重新取号。
        else if (String(part.erp_material_code || '').trim()) setEdit(row, 'erp_material_code', '');
        const draft = (fix.draft && fix.draft[rid]) || (fix.draft[rid] = {});
        draft.material = mk;
        draft.name = disp;
        if (code) draft.erp_material_code = code;
        else if (String(part.erp_material_code || '').trim()) draft.erp_material_code = '';
      }
    }
    $('#matCreateModal').classList.remove('show');
    toast('✅ 物料已新增：' + disp + '（键 ' + mk + '）'
      + (r.exists ? ' · 已存在直接复用' : (code ? ' · ERP ' + code : ' · ERP 编号待一次性保存批量回填')));
    if (fix) renderGapFix();
  } catch (e) {
    if (msg) msg.textContent = '新增失败：' + (e.message || e);
    toast('新增物料失败：' + (e.message || e));
  } finally {
    if (btn) btn.disabled = false;
  }
}

/* ★ 2026-11-28（用户口径「新增是部件，必须分类；一次性保存批量取 ERP 编号」）：
   新增部件不再直接插一条无身份的空行，先弹窗收名称/分类/图号/规格/净尺寸；
   保存只落到本地 BOM 树，ERP 编码留给「一次性保存全部」按分类统一取号。 */
function partCreateHost(row) {
  return row || state.rows.find((r) => r.node && r.rid === state.selectedRow)
    || state.rows.find((r) => r.node && r.node.type === '产品')
    || state.rows.find((r) => r.node && r.node.type === 'product');
}

/* ★ 2026-11-28（用户口径「在产品下面加部件」）：
   底部「新增部件」是产品级入口，宿主固定取当前产品行；
   不能沿用 selectedRow，否则用户刚选中的是某个部件/材料时会把新部件挂错层级。 */
function bomProductRow() {
  const sel = state.rows.find((r) => r.node && r.rid === state.selectedRow
    && (r.node.type === 'product' || r.node.kind === 'product'));
  return sel
    || state.rows.find((r) => r.node && r.node.type === 'product')
    || state.rows.find((r) => r.node && r.node.type === '产品');
}

function openPartCreate(row) {
  if (!state.data) { toast('请先读取 BOM'); return; }
  const host = partCreateHost(row);
  if (!host) { toast('当前没有产品行，先选择一张图纸'); return; }
  state.partCreateRid = host.rid;
  const hostNode = host.node || {};
  const nm = $('#partCreateName');
  const dn = $('#partCreateDrawingNo');
  const sp = $('#partCreateSpec');
  const qty = $('#partCreateQty');
  const mt = $('#partCreateMakeType');
  if (nm) nm.value = '';
  if (dn) dn.value = String(hostNode.drawing_no || '');
  if (sp) sp.value = '';
  ['partCreateNetL', 'partCreateNetW', 'partCreateNetH'].forEach((id) => {
    const el = document.getElementById(id);
    if (el) el.value = '';
  });
  if (qty) qty.value = '1';
  if (mt) mt.value = '自制';
  fillSortSelect('partCreateSort', '3', '');
  const msg = $('#partCreateMsg');
  if (msg) msg.textContent = '保存到「' + (hostNode.name || '当前行') + '」下；分类必选';
  $('#partCreateModal').classList.add('show');
  if (nm) nm.focus();
}

async function savePartCreate() {
  if (!state.data || !state.key) { toast('请先读取 BOM'); return; }
  const name = inputVal('partCreateName');
  if (!name) { toast('部件名称不能为空'); return; }
  const sortCode = inputVal('partCreateSort');
  if (!sortCode) { toast('请先选择部件分类（ERP 分类编号）'); return; }
  const host = state.rows.find((r) => r.rid === (state.partCreateRid || '')) || partCreateHost(null);
  if (!host) { toast('当前没有可挂载的部件/产品行'); return; }
  const btn = $('#partCreateSave');
  const msg = $('#partCreateMsg');
  if (btn) btn.disabled = true;
  if (msg) msg.textContent = '写入本地 BOM 树…';
  try {
    await addAsmUnderRow(host, {
      name: name,
      code: name,
      sort_code: sortCode,
      sort_code_db: sortCode,
      drawing_no: inputVal('partCreateDrawingNo'),
      spec: inputVal('partCreateSpec'),
      net_l: numVal('partCreateNetL'),
      net_w: numVal('partCreateNetW'),
      net_h: numVal('partCreateNetH'),
      qty: numVal('partCreateQty') != null ? numVal('partCreateQty') : 1,
      make_type: inputVal('partCreateMakeType') || '自制',
      note: inputVal('partCreateNote'),
      category: '部件'
    });
    $('#partCreateModal').classList.remove('show');
    toast('✅ 部件已新增：' + name + '；ERP 编号待「一次性保存全部」批量取号回填');
  } catch (e) {
    if (msg) msg.textContent = '新增失败：' + (e.message || e);
    toast('新增部件失败：' + (e.message || e));
  } finally {
    if (btn) btn.disabled = false;
  }
}

/* ★ 2026-11-27（用户口径「字段分好基础信息、采购信息、生产信息」）：
   字段目录是单一真源 —— 行内/缺口弹窗共用，group 只描述「归到哪个区」，
   不复制第二套字段列表。渲染器按 group 分区，避免 19 个字段横着平铺。 */
const GAP_FIELD_GROUPS = [
  { key: 'base', label: '基础信息', hint: '身份 / 物料 / 尺寸 / 数量' },
  { key: 'purchase', label: '采购信息', hint: 'ERP / 采购 / 单价' },
  { key: 'production', label: '生产信息', hint: '制作 / 工序 / 模板' }
];

/* ★ 2026-11-28（用户口径「单位都得是下拉，前端显示名称、入库编码」）：
   单位字典、code↔name、中文别名全部来自后端 /api/cad_parse_parts/tree 的
   unit_options / unit_name_to_code；前端只做显示映射，不维护第二份单位表，
   也不在这里猜「件=piece」这类业务口径。 */
function unitOptions() {
  return (state.data && state.data.unit_options) || [];
}

function unitCodeOf(raw) {
  const s = String(raw == null ? '' : raw).trim();
  if (!s) return '';
  const map = (state.data && state.data.unit_name_to_code) || {};
  const hit = map[s] != null ? map[s] : map[s.toLowerCase()];
  return String(hit == null ? s : hit);
}

function unitNameOf(raw) {
  const s = String(raw == null ? '' : raw).trim();
  if (!s) return '';
  const code = unitCodeOf(s);
  const hit = unitOptions().find((o) => String(o.code) === code);
  return hit ? String(hit.name || hit.code || code) : s;
}

function unitOptionsHtml(current, emptyLabel) {
  const opts = unitOptions();
  const s = String(current == null ? '' : current).trim();
  const code = unitCodeOf(s);
  const has = opts.some((o) => String(o.code) === code);
  let html = '<option value="">' + esc(emptyLabel || '（未填）') + '</option>';
  if (s && !has) html += '<option value="' + esc(s) + '" selected>' + esc(s) + '（未匹配）</option>';
  html += opts.map((o) =>
    '<option value="' + esc(o.code) + '"' + (String(o.code) === code ? ' selected' : '')
    + '>' + esc(o.name || o.code) + '</option>').join('');
  return html;
}

const GAP_ALL_FIELDS = [
  { field: 'part_no', label: '编号', kind: 'text', ph: '部件/产品编号', group: 'base' },
  { field: 'drawing_no', label: '图号', kind: 'text', ph: '图纸标题栏图号', group: 'base' },
  { field: 'material', label: '物料', kind: 'material', ph: '点击/搜索选择物料库', group: 'base' },
  { field: 'spec', label: '规格', kind: 'text', ph: '如 900×490×18', group: 'base' },
  { field: 'net_l', label: '净长', kind: 'num', ph: 'mm', group: 'base' },
  { field: 'net_w', label: '净宽', kind: 'num', ph: 'mm', group: 'base' },
  { field: 'net_h', label: '净高', kind: 'num', ph: 'mm', group: 'base' },
  { field: 'thickness', label: '板厚', kind: 'num', ph: 'mm', group: 'base' },
  { field: 'qty', label: '数量', kind: 'num', ph: '件数', group: 'base' },
  { field: 'usage', label: '用量', kind: 'num', ph: '用量', group: 'base' },
  { field: 'unit', label: '单位', kind: 'unit', ph: '基本单位', group: 'base' },
  { field: 'usage_unit', label: '用量单位', kind: 'unit', ph: '用量单位', group: 'base' },
  { field: 'note', label: '备注', kind: 'text', ph: '补充说明', group: 'base' },
  { field: 'erp_material_code', label: 'ERP编码', kind: 'erp_code', ph: '填 ERP 编码 / 选历史', group: 'purchase' },
  { field: 'sort_code', label: 'ERP类别', kind: 'select', group: 'purchase' },
  { field: 'purchase_unit', label: '采购单位', kind: 'unit', ph: '采购单位', group: 'purchase' },
  { field: 'make_type', label: '制作类型', kind: 'text', ph: '自制 / 外购', group: 'production' },
  { field: '__processes__', label: '工序', kind: 'proc', group: 'production' },
  { field: 'bom_template_code', label: 'BOM模板', kind: 'bom_template', group: 'production' }
];
const GAP_FIELD_LABELS = {};
GAP_ALL_FIELDS.forEach((f) => { GAP_FIELD_LABELS[f.field] = f.label; });
GAP_FIELD_LABELS.__price__ = '物料单价';
GAP_FIELD_LABELS.__conversion__ = '单位换算';
/* ★ 2026-11-25（用户实报「产品/部件补过缺口，为什么处理全部缺口里没有 ERP 类别」）：
   解析器给 sort_code 写过占位值（Fg Sort / Pt Sort / Mt Sort …），后端 _PSEUDO_SORT
   把它当「缺分类」。前端口径必须一致：这些值在表格和弹窗里都按「缺」渲染，
   不能原样显示成看起来有效的分类。 */
const PSEUDO_SORT = new Set(['sort', 'fg sort', 'pt sort', 'mt sort', 'rm sort', '部件 sort', '产品 sort']);
function isPseudoSort(v) {
  return !String(v == null ? '' : v).trim() || PSEUDO_SORT.has(String(v).trim().toLowerCase());
}

function gapAllItems(row) {
  const n = row.node || {};
  const gapMap = {};
  (n.gap_fields || []).forEach((it) => { if (it && it.field) gapMap[it.field] = it; });
  const items = GAP_ALL_FIELDS.filter((f) => {
    if (f.field === 'bom_template_code' && (n.kind === 'material' || n.is_material)) return false;
    /* ★ 2026-11-25（用户实报「外购定不了材质和材料」）：旧口径把外购行的 material 字段
       整条隐藏，外购件就永远没有物料键 → 单价查不到 → 「缺单价·先定材质/物料键」死循环。
       现在只对产品/项目行隐藏（产品单价由子件汇总），外购件保留「物料」选择器：
       外购件要的是**采购物料**（按件计价），不是板材材质牌号。 */
    if (f.field === 'material' && (n.type === 'product' || n.type === 'project')) return false;
    // 采购叶子件的材质可选：后端没把它列缺口时，弹窗不显示；一旦后端判了
    // 「缺物料」（外购件还没价），必须把选择器露出来，不能前端再藏掉。
    if (f.field === 'material' && materialOptional(n) && !gapMap[f.field]) return false;
    if (f.field === '__processes__' && (n.type === 'product' || n.type === 'project')) return false;
    return true;
  }).map((f) => {
    let v = f.field === '__processes__' ? procTextFrom(procArrayOf(n)) : n[f.field];
    // ★ 2026-11-25：分类字段的当前值只取库里真值（sort_code_db）。sort_code 上的
    //   值可能是解析期类型根兜底的推断值（没落库），预选它会让用户「看着有值、
    //   一确认却没写库」。库里空 → 下拉默认「选分类」，用户真选了才写。
    if (f.field === 'sort_code') v = (n.sort_code_db != null ? n.sort_code_db : n.sort_code);
    // 图号缺口按源值编辑：n.drawing_no 可能是单产品图框的展示归一值（产品图号），
    // 不是这一行真实图号；缺口弹窗必须回显源值，用户才能补真号。
    if (f.field === 'drawing_no' && n.drawing_no_db != null) v = n.drawing_no_db;
    // 历史哨兵（待补材质 / 待补充物料）不是真物料键：物料字段按空值展示，
    // 让用户看到「待补充物料」占位并主动选择，不能把哨兵当已填值保存。
    if (f.field === 'material' && ['待补材质', '待补充物料'].indexOf(String(v || '').trim()) >= 0) v = '';
    /* ★ 2026-11-28：material 字段的控件形态按行身份决定（后端 gap_fields 的 kind 优先）。
       自制部件的「材质」是文本框；只有材料行/外购件才给物料库选择器。 */
    const _gMat = gapMap.material;
    const _matAsText = f.field === 'material'
      && ((_gMat && String(_gMat.kind || '') === 'text') || !gapMaterialIsPicker(n));
    return {
      field: f.field,
      label: _matAsText ? '材质' : f.label,
      kind: _matAsText ? 'text' : f.kind,
      ph: _matAsText ? ((_gMat && _gMat.ph) || '如 刨花板 t=18') : f.ph,
      group: f.group,
      value: v,
      is_gap: !!gapMap[f.field],
      code_state: f.field === 'erp_material_code'
        ? ((gapMap[f.field] && gapMap[f.field].code_state) || (String(v || '').trim() ? 'ok' : 'empty'))
        : ''
    };
  });
  const gapPrice = gapMap.__price__;
  const allPriceKey = gapPriceKeys([row], true)[0] || '';
  if (gapPrice || allPriceKey) {
    items.push(Object.assign({}, gapPrice || {
      field: '__price__', label: '物料单价', kind: 'price', key: allPriceKey, unit: ''
    }, { group: 'purchase', is_gap: !!gapPrice }));
  }
  // ★ 2026-11-30（test002 用户实报「一套换多少个没地方填」）：
  //   单价已补、但 BOM 用量单位 ≠ 物料采购单位时，后端 gap_fields 给
  //   __conversion__（material/from_unit/to_unit/factor）；这里补一条
  //   「1 套 = ? 个」输入，保存时写 unit_conversion，不再让人反复填价。
  const gapConv = gapMap.__conversion__;
  if (gapConv) {
    items.push(Object.assign({}, gapConv, {
      group: 'purchase', is_gap: true, label: '单位换算', kind: 'factor'
    }));
  }
  return items;
}

/* 缺口弹窗的字段分区：group 元数据只在这里消费；空分区不占位置。
   同一行字段多时按 1–2 列自适应，不再横向排成一条长串。 */
function gapFixGroupsHtml(rid, items, fix) {
  const blocks = GAP_FIELD_GROUPS.map((g) => {
    const sub = items.filter((it) => (it.group || 'base') === g.key);
    if (!sub.length) return '';
    return '<section class="gfix-sec" data-gap-sec="' + esc(g.key) + '">'
      + '<div class="gfix-sec-head"><b>' + esc(g.label) + '</b>'
      + '<em>' + esc(sub.length) + ' 项</em>'
      + '<span>' + esc(g.hint) + '</span></div>'
      + '<div class="gfix-sec-grid">' + sub.map((it) => gapFixHtmlItem(rid, it, fix)).join('') + '</div>'
      + '</section>';
  }).join('');
  return '<div class="gfix-groups">' + blocks + '</div>';
}

function gapCurrentSummary(n) {
  const chips = [];
  const add = (label, val, missLabel) => {
    const s = val == null ? '' : String(val).trim();
    if (!s) {
      if (missLabel) chips.push('<span class="gfix-chip miss"><em>' + esc(label) + '</em>—</span>');
      return;
    }
    chips.push('<span class="gfix-chip"><em>' + esc(label) + '</em>' + esc(s) + '</span>');
  };
  add('ERP', n.erp_material_code, true);
  // ★ 2026-11-25：分类摘要只认库里真值（sort_code_db），推断值不当已补
  const _dbSort = (n.sort_code_db != null ? n.sort_code_db : n.sort_code);
  add('分类', isPseudoSort(_dbSort) ? '' : _dbSort, true);
  // ★ 2026-11-26：采购叶子件的材质可选，空值不显示「待补充物料」也不计入缺项。
  const _matOptional = materialOptional(n);
  /* 材料行/外购件叫「物料」；自制部件的同名字段是板材「材质」。 */
  const _matLabel = gapMaterialIsPicker(n) ? '物料' : '材质';
  const _matText = n._mat_disp || n.material
    || (_matOptional ? '' : (isMaterialNode(n) || n._selfmat_decomposed ? '待补充物料'
      : (String(n.make_type || '').indexOf('外购') >= 0 ? '待选物料' : '')));
  add(_matLabel, _matText, !_matOptional);
  add('规格', n.spec);
  const dims = [n.net_l, n.net_w, n.net_h].filter((x) => x != null && x !== '').map(String).join('×');
  if (dims) chips.push('<span class="gfix-chip"><em>净尺寸</em>' + esc(dims) + '</span>');
  add('数量', n.qty);
  add('用量', n.usage);
  add('单位', unitNameOf(n.usage_unit || n.unit));
  add('图号', n.drawing_no_db != null ? n.drawing_no_db : n.drawing_no);
  const ps = procArrayOf(n);
  if (ps.length) chips.push('<span class="gfix-chip"><em>工序</em>' + esc(procTextFrom(ps)) + '</span>');
  const held = (n.withheld || []).filter((it) => it && it.status && it.status !== 'accepted');
  if (held.length) {
    const tip = held.map((it) => (it.field || '行') + (it.reason ? '：' + it.reason : '')).join('；');
    chips.push('<span class="gfix-chip hold" title="' + esc(tip) + '"><em>待确认</em>'
      + held.length + '项</span>');
  }
  return chips.join('') || '<span class="gfix-empty-cur">—</span>';
}

function gapFixHtmlItem(rid, item, fix) {
  const draft = fix && fix.draft && fix.draft[rid] ? fix.draft[rid] : null;
  const hasDraft = draft && Object.prototype.hasOwnProperty.call(draft, item.field);
  /* ★ 2026-11-28：data-gap-init 必须是「节点原值」，不能是草稿回显值。
     收集改动时是拿输入值跟 data-gap-init 比：如果拿草稿值当基准，
     切「只看缺口/全部字段」或在物料选择器里改过值后，这些行会被判成「没动」而丢掉。 */
  const vInit = String(item.value != null ? item.value : (item.cur_code != null ? item.cur_code : ''));
  const v = hasDraft ? String(draft[item.field] == null ? '' : draft[item.field]) : vInit;
  const ph = esc(item.ph || '');
  const gapCls = item.is_gap ? ' is-gap' : '';
  const gapFlag = item.is_gap ? '<i class="gfix-flag">缺</i>' : '';
  if (item.kind === 'proc') {
    const row = (fix.rows || []).find((r) => r.rid === rid);
    const ps = procArrayOf(row && row.node);
    return '<label class="gfix-item gfix-proc-item' + gapCls + '" data-gap-label="工序" title="查看 / 编辑这一行的工序">'
      + '<span>工序' + gapFlag + '</span>'
      + '<span class="gfix-proc">'
      + '<span class="gfix-proc-text' + (ps.length ? '' : ' gfix-proc-empty') + '">'
      + esc(ps.length ? procTextFrom(ps) : '未填工序') + '</span>'
      + '<button class="gfix-proc-btn" type="button" data-proc-edit="' + esc(rid) + '">'
      + (ps.length ? '查看/编辑' : '加工序') + '</button>'
      + '</span></label>';
  }
  if (item.kind === 'erp_code') {
    const state_ = item.code_state || (v ? 'ok' : 'empty');
    const bad = item.is_gap || state_ === 'not_found' || state_ === 'empty';
    const rowForKind = ((fix.rows || []).find((r) => r.rid === rid) || {});
    const isMatRow = isGapMaterialRow(rowForKind.node);
    const srcLabel = isMatRow ? '物料主档' : '部件资料';
    const srcName = isMatRow ? '物料库' : '部件资料';
    /* ★ 2026-12-02 用户口径「补缺口需要勾选是否类货品传到接口」：
       只在产品/部件行给勾选 —— 材料/外购件是子件，ERP 铁律「非类货品的子件
       不能是类货品」，勾成 1 会在建 BOM 时被拒；不指定 = 不发给 ERP（老行为）。 */
    const ifcCur = String((fix && fix.ifcat && fix.ifcat[rid]) || '');
    const ifcSel = isMatRow ? '' : (
      '<select class="batch-input gfix-ifcat" data-gap-ifcat="' + esc(rid) + '" '
      + 'title="是否类货品：1=可挂下阶 BOM 的父件；不指定=不发给 ERP，用 ERP 默认">'
      + '<option value="">类货品:不指定</option>'
      + '<option value="0"' + (ifcCur === '0' ? ' selected' : '') + '>0 非类货品</option>'
      + '<option value="1"' + (ifcCur === '1' ? ' selected' : '') + '>1 类货品</option>'
      + '</select>');
    const tip = state_ === 'not_found'
      ? '这个号在 ERP ' + srcLabel + '查不到：可从' + srcName + '里选一个历史号；空号点底部「一次性保存全部」统一取号建档'
      : '这一行还没有 ERP 编码：可从' + srcName + '里选一个历史号；空号点底部「一次性保存全部」统一取号建档';
    return '<label class="gfix-item' + gapCls + '" data-gap-label="ERP编码" title="' + esc(tip) + '">'
      + '<span>ERP编码' + gapFlag + '</span>'
      + '<span class="gfix-material">'
      + '<input class="batch-input" data-gap-field="erp_material_code" data-gap-rid="' + esc(rid) + '" '
      + 'data-gap-init="' + esc(vInit) + '" value="' + esc(v) + '" '
      + 'placeholder="' + ph + '" autocomplete="off">'
      + (bad
        ? '<button class="gfix-mat-btn" type="button" data-erp-open="' + esc(rid) + '" title="从 ERP ' + esc(srcLabel) + '里选一个已有号">选历史</button>'
        : '')
      + '</span>'
      + ifcSel
      + (state_ === 'not_found' ? '<em class="gfix-cur" style="color:#b91c1c">ERP 查不到</em>' : '')
      + '</label>';
  }
  if (item.kind === 'material') {
    return '<label class="gfix-item' + gapCls + '" data-gap-label="物料" title="搜索物料库，选中后回填 material；图纸尺寸不改">'
      + '<span>物料' + gapFlag + '</span>'
      + '<span class="gfix-material">'
      + '<input class="batch-input" data-gap-field="material" data-gap-rid="' + esc(rid) + '" '
      + 'data-gap-init="' + esc(vInit) + '" value="' + esc(v) + '" '
      + 'placeholder="待补充物料 / 点击选择" autocomplete="off" readonly>'
      + '<button class="gfix-mat-btn" type="button" data-gap-mat-open="' + esc(rid) + '">选择</button>'
      + '<button class="gfix-mat-btn" type="button" data-gap-mat-new="' + esc(rid) + '" title="物料库没有这个物料时直接新增">＋新增</button>'
      + '</span></label>';
  }
  if (item.kind === 'factor') {
    /* 一套换多少个：后端只给物料、from/to 单位，这里只渲染输入；
       保存时 collectGapEdits 收集成 conversions，由 gap_process_all 写 unit_conversion。 */
    const key = String(item.key || gapRowMaterialKey(rid, fix) || '');
    const fromU = String(item.from_unit || '');
    const toU = String(item.to_unit || '');
    const fromDisp = fromU ? (unitNameOf(fromU) || fromU) : '个';
    const toDisp = toU ? (unitNameOf(toU) || toU) : '套';
    const hasDraft = draft && Object.prototype.hasOwnProperty.call(draft, '__conversion__');
    const v = hasDraft ? String(draft.__conversion__ == null ? '' : draft.__conversion__)
      : (item.factor != null ? String(item.factor) : '');
    return '<label class="gfix-item gfix-price is-gap" title="物料按' + esc(toDisp)
      + '卖、BOM 按' + esc(fromDisp) + '用；补 1 ' + esc(toDisp) + ' = ? ' + esc(fromDisp)
      + '，保存后写单位换算表">'
      + '<span>单位换算' + gapFlag + (item.mat_name ? '<i class="gfix-mat-name">' + esc(item.mat_name) + '</i>' : '') + '</span>'
      + '<span class="gfix-material">'
      + '<em class="gfix-unit">1 ' + esc(toDisp) + ' =</em>'
      + '<input class="batch-input" type="number" min="0" step="any" data-gap-factor="1" '
      + 'data-gap-rid="' + esc(rid) + '" data-gap-mkey="' + esc(key) + '" '
      + 'data-gap-from="' + esc(fromU) + '" data-gap-to="' + esc(toU) + '" '
      + 'value="' + esc(v) + '" placeholder="如 4" autocomplete="off">'
      + '<em class="gfix-unit">' + esc(fromDisp) + '</em>'
      + '</span></label>';
  }
  if (item.kind === 'price') {
    /* ★ 2026-11-28（用户实报「单价我需要输入数据」）：没有物料键也照给输入框。
       以前这里只丢一句「先定材质/物料键」，用户在上面「物料」里刚选完也填不了价。
       现在值先进草稿：键为空时标「待物料」，选完物料后收集按草稿物料键提交，
       同一次保存即可把单价回填物料库。 */
    const key = String(item.key || gapRowMaterialKey(rid, fix) || '');
    const m = key ? (fix.prices || {})[key] : null;
    const loading = !!fix.loading && !fix.priceError;
    const cur = m ? (m.price == null ? 0 : m.price) : null;
    const unit = m ? (m.price_unit || m.usage_unit || '') : (item.unit || '');
    const hasPriceDraft = draft && Object.prototype.hasOwnProperty.call(draft, '__price__');
    const priceVal = hasPriceDraft ? (draft.__price__ == null ? '' : draft.__price__) : (m ? cur : '');
    const priceBadge = gapPriceBadgeState(key, m, cur, priceVal, {
      loading: loading, error: fix.priceError
    });
    const state_ = '<span class="' + priceBadge.cls + '" title="' + (key
      ? '物料：' + esc((item.mat_name || key) || '—')
      : '先在上方「物料」里选一个物料，单价就能按物料键回填物料库') + '">'
      + esc(priceBadge.text) + '</span>';
    return '<label class="gfix-item gfix-price is-gap" title="' + (key
      ? ('物料：' + esc((item.mat_name || key) || '—') + '（键 ' + esc(key || '—') + '）')
      : '这一行还没有物料键：可直接填价并保存；建议先在「物料」里选物料，选完单价会随物料键回填物料库') + '">'
      + '<span>物料单价' + (item.mat_name ? '<i class="gfix-mat-name">' + esc(item.mat_name) + '</i>' : '') + '</span>'
      + '<input class="batch-input" data-gap-price="1" data-gap-rid="' + esc(rid) + '" data-gap-mkey="' + esc(key) + '" '
      + 'value="' + esc(priceVal) + '" placeholder="' + (loading ? '读取中…' : (m ? '新单价' : '输入单价')) + '" autocomplete="off"'
      + (loading ? ' disabled' : '') + '>'
      + '<em class="gfix-unit">' + esc(unit ? ('/' + unitNameOf(unit)) : '') + '</em>'
      + '<em class="gfix-cur">' + (m ? ('现 ' + esc(cur)) : '') + '</em>'
      + state_ + '</label>';
  }
  if (item.kind === 'unit') {
    /* 单位字典没下发时退回文本输入，避免把用户原来的单位值弄丢；正常走下拉，
       option.value = 单位编码（piece/m2/kg…），界面只显示单位名称。 */
    if (!unitOptions().length) {
      return '<label class="gfix-item' + gapCls + '" data-gap-label="' + esc(item.label) + '"><span>' + esc(item.label) + gapFlag + '</span>'
        + '<input class="batch-input" data-gap-field="' + esc(item.field) + '" data-gap-rid="' + esc(rid) + '" '
        + 'data-gap-init="' + esc(vInit) + '" value="' + esc(v) + '" placeholder="' + ph + '" autocomplete="off"></label>';
    }
    return '<label class="gfix-item' + gapCls + '" data-gap-label="' + esc(item.label) + '" title="选择单位；保存时只写单位编码">'
      + '<span>' + esc(item.label) + gapFlag + '</span>'
      + '<select class="batch-select" data-gap-field="' + esc(item.field) + '" data-gap-rid="' + esc(rid) + '" '
      + 'data-gap-init="' + esc(vInit) + '">' + unitOptionsHtml(v) + '</select></label>';
  }
  if (item.kind === 'select' || item.kind === 'bom_template') {
    const src = item.kind === 'bom_template'
      ? ((state.data && state.data.bom_template_options) || []).map((x) => ({ code: x.code, name: x.name || x.code }))
      : ((state.data && state.data.sort_options) || []).map((x) => ({ code: x.code, name: x.name || x.code }));
    /* ★ 2026-11-25：解析占位值（Pt Sort/Fg Sort…）不算有效分类 —— 下拉里回到
       「选分类」，用户一眼看到要选；data-gap-init 仍记原值，不动就不提交。 */
    const vSel = (item.field === 'sort_code' && isPseudoSort(v)) ? '' : v;
    const sorts = src.map((x) =>
      '<option value="' + esc(x.code) + '"' + (String(x.code) === vSel ? ' selected' : '')
      + '>' + esc(x.name) + '</option>').join('');
    const has = src.some((x) => String(x.code) === vSel);
    const curOpt = (vSel && !has) ? '<option value="' + esc(vSel) + '" selected>' + esc(vSel) + '（当前）</option>' : '';
    return '<label class="gfix-item' + gapCls + '" data-gap-label="' + esc(item.label) + '"><span>' + esc(item.label) + gapFlag + '</span>'
      + '<select class="batch-select" data-gap-field="' + esc(item.field) + '" data-gap-rid="' + esc(rid) + '" data-gap-init="' + esc(vInit) + '">'
      + '<option value="">' + (item.kind === 'bom_template' ? '选模板' : '选分类') + '</option>' + curOpt + sorts + '</select></label>';
  }
  return '<label class="gfix-item' + gapCls + '" data-gap-label="' + esc(item.label) + '"><span>' + esc(item.label) + gapFlag + '</span>'
    + '<input class="batch-input' + (item.kind === 'num' ? ' gfix-num' : '') + '" data-gap-field="' + esc(item.field) + '" data-gap-rid="' + esc(rid) + '" '
    + 'data-gap-init="' + esc(vInit) + '" '
    + 'value="' + esc(v) + '" placeholder="' + ph + '" autocomplete="off"></label>';
}

function captureGapDraft(fix) {
  if (!fix) return;
  const body = $('#gapFixBody');
  if (!body) return;
  /* ★ 2026-11-28：切「只看缺口 / 全部字段」时，上一区不可见的字段不能丢。
     以已有 draft 为底稿再覆盖当前可见控件，而不是每次重建空对象。 */
  const draft = {};
  Object.keys(fix.draft || {}).forEach((rid) => {
    draft[rid] = Object.assign({}, fix.draft[rid]);
  });
  body.querySelectorAll('tr[data-gap-rid]').forEach((row) => {
    const rid = row.getAttribute('data-gap-rid');
    if (!rid) return;
    const cur = draft[rid] || (draft[rid] = {});
    row.querySelectorAll('[data-gap-field], [data-gap-price]').forEach((el) => {
      if (el.hasAttribute('data-gap-price')) cur.__price__ = el.value;
      else {
        const f = el.getAttribute('data-gap-field');
        if (f) cur[f] = el.value;
      }
    });
  });
  fix.draft = draft;
}

function renderGapFix() {
  const fix = state.gapFix;
  if (!fix) return;
  if (fix._firstRender) captureGapDraft(fix);
  const rows = fix.rows || [];
  const itemN = rows.reduce((n, r) => n + ((r.node.gap_fields || []).length), 0);
  const mode = fix.mode === 'all' ? 'all' : 'gap';
  // ★ 2026-11-27（用户口径「只看缺口的按钮消失」）：恢复两态切换，默认只显示
  //   后端判定的缺口字段；「全部字段」仍按基础 / 采购 / 生产分区，缺项标红。
  $('#gapFixSummary').innerHTML = '<b>' + (mode === 'gap'
    ? '只看缺口 · 按基础 / 采购 / 生产分组'
    : '全部字段 · 按基础 / 采购 / 生产分组') + '</b>'
    + '<span>待补 <b>' + esc(rows.length) + '</b> 行</span>'
    + '<span>缺口项 <b>' + esc(itemN) + '</b> 个</span>'
    + '<span>' + (mode === 'gap'
      ? '只显示后端判定为缺口的字段'
      : '全部可改字段都已列出，缺项标红') + '</span>'
    + '<span>所有修改只保存一次</span>'
    + '<span>保存后自动写补缺口记录</span>'
    + '<span>ERP 编号可「选历史」，空号由底部「一次性保存全部」统一取号建档 · 单价自动回填物料库</span>'
    + (fix.priceError ? '<span style="color:#b91c1c">单价读取失败：' + esc(fix.priceError) + '</span>' : '');
  const cnt = $('#gapFixCount');
  if (cnt) cnt.textContent = rows.length ? (rows.length + ' 行 / ' + itemN + ' 项缺口') : '无缺口';
  const modeEl = $('#gapFixMode');
  if (modeEl) {
    modeEl.querySelectorAll('[data-gap-mode]').forEach((b) => {
      b.classList.toggle('active', b.getAttribute('data-gap-mode') === mode);
      b.setAttribute('aria-pressed', b.getAttribute('data-gap-mode') === mode ? 'true' : 'false');
    });
  }

  const body = $('#gapFixBody');
  if (!body) return;
  /* ★ 2026-11-25：ERP 分类这类长选项下拉统一走共用 fsel（搜索 + 滚动分页）；
     innerHTML 重设前回收上一批挂 body 的面板，避免面板越积越多。 */
  purgeFancy('gapfix');
  if (!rows.length) {
    body.innerHTML = '<tr><td colspan="5" class="gap-fix-empty">当前没有缺口，可直接进下一步</td></tr>';
  } else {
    /* ★ 2026-11-27（用户口径「按产品/部件/材料/工序分类展示字段」）：
       分组事实由后端给（node.gap_group），前端只按组摆行；工序组单列「缺工序的行」。
       ★ 2026-11-27 二次修：行内字段按基础 / 采购 / 生产再分区；只看缺口模式下
       没有缺口字段的行/分区直接不渲染，避免空白行把面板又撑乱。 */
    const isProd = (n) => String(n.gap_group || '') === '产品'
      || n.type === 'product' || n.kind === 'product';
    const SECTIONS = [
      { key: 'product', label: '产品', test: (n) => isProd(n) },
      { key: 'assembly', label: '部件', test: (n) => !isProd(n) && String(n.gap_group || '') !== '材料' },
      { key: 'material', label: '材料', test: (n) => !isProd(n) && String(n.gap_group || '') === '材料' },
      { key: 'proc', label: '工序（缺工序的行）', proc: true,
        test: (n) => !isProd(n) && !Number(n.proc_count || 0) }
    ];
    const visibleItems = (r, sec) => {
      let items = gapAllItems(r);
      if (mode === 'gap') items = items.filter((it) => !!it.is_gap);
      return sec.proc
        ? items.filter((it) => it.kind === 'proc' || it.field === '__processes__')
        : items.filter((it) => it.kind !== 'proc' && it.field !== '__processes__');
    };
    const rendered = SECTIONS.map((sec) => {
      const view = rows.filter((r) => sec.test(r.node || {}))
        .map((r) => ({ r, items: visibleItems(r, sec) }));
      const shown = mode === 'gap' ? view.filter((x) => x.items.length) : view;
      if (!shown.length) return '';
      const itemsN = shown.reduce((k, x) => k + x.items.length, 0);
      const head = '<tr class="gfix-group" data-gap-group="' + sec.key + '"><td colspan="5">'
        + esc(sec.label) + '<em>' + shown.length + ' 行 / ' + itemsN + ' 项</em></td></tr>';
      return head + shown.map(({ r, items }) => {
        const n = r.node || {};
        const ty = n.make_type || n.node_class || n.kind || '—';
        const mg = n.gap_merge || null;
        const mergeTip = (mg && mg.count > 1)
          ? '<div class="gfix-merge">同物料 ' + esc(mg.count) + ' 行：'
            + esc((mg.boards || []).join('、'))
            + (mg.usage ? '（合计 ' + esc(mg.usage) + esc(unitNameOf(mg.usage_unit || '')) + '）' : '')
            + ' —— 填一次，保存时一起写</div>'
          : '';
        const _dno = String(n.drawing_no_db != null ? n.drawing_no_db : (n.drawing_no || '')).trim();
        const _dnoSrc = String(n._drawing_no_src || (n.extra_json && n.extra_json._drawing_no_src) || '').trim();
        const _dnoHtml = _dno
          ? esc(_dno) + (_dnoSrc === 'source_file'
            ? ' <span class="gfix-drawing-src" title="标题栏未提供图号，取自 DWG 文件名">来源图纸</span>' : '')
          : '<span class="gfix-drawing-bad" title="图纸标题栏/图框未提供图号，可手工补图号或补图纸标题栏">— 未提供图号</span>';
        return '<tr data-gap-rid="' + esc(r.rid) + '">'
          + '<td><b>' + esc(n.name || '—') + '</b>'
          + (n.spec ? '<div class="gfix-meta">' + esc(n.spec) + '</div>' : '') + mergeTip + '</td>'
          + '<td>' + _dnoHtml + '</td>'
          + '<td>' + esc(ty) + '</td>'
          + '<td><div class="gfix-current">' + gapCurrentSummary(n) + '</div></td>'
          + '<td><div class="gfix-fields">' + (items.length
            ? gapFixGroupsHtml(r.rid, items, fix)
            : '<span class="gfix-empty-cur">该行没有要补的字段</span>') + '</div></td>'
          + '</tr>';
      }).join('');
    }).filter(Boolean).join('');
    body.innerHTML = rendered || ('<tr><td colspan="5" class="gap-fix-empty">'
      + (mode === 'gap' ? '当前没有缺口字段；切到「全部字段」可检查其余数据' : '当前没有可编辑的行')
      + '</td></tr>');
  }
  const btn = $('#gapFixConfirm');
  if (btn) btn.disabled = !rows.length;
  const hintEl = $('#gapFixHint');
  if (hintEl) {
    hintEl.textContent = fix.loading
      ? '正在批量读取物料单价（精确查主键，通常不到 1 秒）；其他字段可以先填'
      : (rows.length
        ? (mode === 'gap'
          ? '只改缺口字段；切「全部字段」可检查/补其它值。保存一次，单价回填物料库'
          : '全部字段可改；缺口项标红。ERP 编码可点「选历史」；空号由底部「一次性保存全部」统一取号建档；单价回填物料库')
        : '没有要补的缺口');
  }
  initFancySelects('#gapFixBody', { scope: 'gapfix', minOpts: 12 });
}

function switchGapFixMode(mode) {
  const fix = state.gapFix;
  if (!fix) return;
  const next = mode === 'all' ? 'all' : 'gap';
  if (fix.mode === next) return;
  captureGapDraft(fix);      // 切区前先收住当前可见字段，避免已填内容丢
  fix.mode = next;
  renderGapFix();
}

function openGapFix() {
  if (!state.data) { toast('请先读取 BOM'); return; }
  const rows = gapRows();
  const keys = gapPriceKeys(rows, true);
  const fix = { rows: rows, keys: keys, prices: {}, loading: !!keys.length, mode: 'gap', dims: null, ifcat: {} };
  state.gapFix = fix;
  renderGapFix();                     // 先摆字段，单价结果到了再回填，不锁死整个弹窗
  fix._firstRender = true;
  $('#gapFixModal').classList.add('show');
  if (keys.length) loadGapPrices(fix);
  else renderGapFix();
}

/* ★ 2026-11-25（用户口径「匹配分类得改成匹配规则，因为不只是分类，还有工序，还有BOM模板」）：
   类型匹配规则同时承载 分类 / 工序 / BOM模板 三个落点，入口统一叫「匹配规则」。
   本按钮把「分类」写回 sort_code（只绑 ERP 现有类别，不新建）；工序 / BOM模板由同一套
   规则在建树时回填，跟着末尾 loadRecord 一起刷新。判类口径与能绑哪些行全在后端
   （goods-sort/apply · bind_only），前端只做「先预览再确认」和结果提示。 */
async function matchBomRules() {
  const key = state.key;
  const btn = $('#bomMatchRules');
  if (!key) { toast('先选一份图纸'); return; }
  if (!btn || btn.disabled) return;
  btn.disabled = true;
  const oldText = btn.textContent;
  try {
    btn.textContent = '分析中…';
    const pre = await API.goodsSortApply({ key: key, dry_run: true, bind_only: true });
    if (!pre || pre.ok === false) { toast((pre && pre.message) || '分析失败'); return; }
    const planned = Number(pre.planned || 0);
    const skipped = Number(pre.create_skipped || 0);
    const blocked = ((pre.plan || {}).blocked || []).length;
    const bits = ['可绑 ' + planned + ' 行'];
    if (skipped) bits.push('缺类别 ' + skipped + ' 个（不新建）');
    if (blocked) bits.push('判不出 ' + blocked + ' 行');
    if (!planned) { toast('没有可绑的行：' + bits.join(' · ')); return; }
    if (!window.confirm('按类型匹配规则绑到 ERP 现有类别：\n' + bits.join(' · ')
        + '\n\n确认写入分类编号？工序 / BOM模板由同一套规则在建树时回填；判不出的行保持原样，去「处理全部缺口」里手选。')) return;
    btn.textContent = '写入中…';
    const r = await API.goodsSortApply({ key: key, dry_run: false, bind_only: true });
    if (!r || r.ok === false) { toast((r && r.message) || '写入失败'); return; }
    toast('已按规则写入 ' + Number(r.written || 0) + ' 行分类编号'
      + (r.persist_msg ? '（' + r.persist_msg + '）' : ''));
    await loadRecord(key, { keepUi: true });   // 分类写回后重算工序，保留当前筛选/搜索
  } catch (e) {
    toast('匹配规则失败：' + e.message);
  } finally {
    btn.disabled = false;
    btn.textContent = oldText;
  }
}

function closeGapFix() { $('#gapFixModal').classList.remove('show'); }

function collectGapEdits() {
  const fix = state.gapFix;
  if (!fix) return { fields: 0, prices: [], rows: 0, changes: [] };
  let fields = 0;
  const touched = new Set();
  const changeMap = {};
  const mark = (row, field, label, oldVal, newVal) => {
    const rid = row.rid;
    if (!changeMap[rid]) {
      changeMap[rid] = {
        rid: rid,
        name: (row.node && row.node.name) || '',
        drawing_no: (row.node && row.node.drawing_no) || '',
        fields: []
      };
    }
    changeMap[rid].fields.push({
      field: field,
      label: label || GAP_FIELD_LABELS[field] || field,
      old: oldVal == null ? '' : String(oldVal),
      new: newVal == null ? '' : String(newVal)
    });
  };
  /* 同一个物料行内的普通字段：填了才写，没填不动（不能把空值当"改成空"提交）。
     ★ 2026-11-28 例外：ERP 编号「删空」是用户的明确动作 —— 旧逻辑把空值跳过，
     删号根本没落库，后端又按旧号判断，所以「一次性保存全部」永远不回填。
     这里允许 erp_material_code 提交空串（base 非空 → 才算改动）。 */
  $$('#gapFixBody [data-gap-field]').forEach((el) => {
    const rid = el.dataset.gapRid;
    const row = (fix.rows || []).find((x) => x.rid === rid);
    if (!row) return;
    const v = String(el.value == null ? '' : el.value).trim();
    if (v === '' && el.dataset.gapField !== 'erp_material_code') return;
    /* ★ 2026-11-25：全字段模式会把这一行现有的值预填进去（node 派生值与 parts 原值
       常有细微差别），只看 base===v 会把「用户没动」的字段也当改动写回。改成和
       输入框初始值比：没动过就不收。draft 恢复的值与初始值不同，照样算改动。 */
    if (v === String(el.dataset.gapInit == null ? '' : el.dataset.gapInit).trim()) return;
    const label = (el.closest('.gfix-item') || {}).dataset
      ? el.closest('.gfix-item').dataset.gapLabel : '';
    /* ★ 2026-11-25：同物料合并行（一块板的基材行 + 其它板的同种基材行）填一次，
       写到该物料的所有行；逐行比对旧值，只有真改了才计数/记审计。 */
    let wrote = 0;
    gapMergeRows(row).forEach((t) => {
      const part = findPart(t);
      if (!part) return;
      const base = part[el.dataset.gapField] == null ? '' : String(part[el.dataset.gapField]).trim();
      if (base === v) return;
      if (setEdit(t, el.dataset.gapField, v)) {
        if (el.dataset.gapField === 'material' && isMaterialNode(t.node) && el.dataset.matDisp) {
          // 物料行名称跟着物料库中文名走；material 仍是计价键
          setEdit(t, 'name', el.dataset.matDisp);
        }
        wrote++;
        touched.add(t.rid);
        mark(t, el.dataset.gapField, label, base, v);
      }
    });
    fields += wrote;
  });
  const prices = [];
  /* ★ 2026-11-28（用户实报「手工新增材料填了单价，一次性保存没有回填」）：
     空物料键不再丢弃。把「行名 + 单价」一起交给后端：后端按名补 material 键 /
     建 material_master 档，再走已有单价回填。这里不再自己写一套物料库逻辑。 */
  let pendingPrices = 0;
  const priceWaitName = {};
  $$('#gapFixBody [data-gap-price]').forEach((el) => {
    if (el.disabled) return;
    const rid = el.dataset.gapRid || '';
    const key = el.dataset.gapMkey || gapRowMaterialKey(rid, fix) || '';
    const v = String(el.value).trim().replace(/,/g, '');
    if (v === '') return;
    const nv = Number(v);
    if (!Number.isFinite(nv)) return;
    if (!key) {
      const row = (fix.rows || []).find((x) => x.rid === rid) || null;
      const nm = String((row && row.node && (row.node.name || row.node._mat_disp)) || '').trim();
      if (!nm) { pendingPrices++; return; }
      /* 同名的几行只提交一次；后端按名匹配同一个物料键。 */
      const sig = nm + '\u0001' + nv;
      if (priceWaitName[sig]) return;
      priceWaitName[sig] = 1;
      const n = (row && row.node) || {};
      prices.push({
        match_key: '',
        name: nm,
        old: '',
        new: nv,
        unit: String(n.purchase_unit || n.usage_unit || n.unit || '').trim(),
        rows: [{ rid: rid, name: nm, drawing_no: String(n.drawing_no || '') }]
      });
      return;
    }
    const m = (fix.prices || {})[key];
    const old = m ? Number(m.price) : null;
    if (old != null && Number.isFinite(old) && old === nv) return;
    prices.push({
      match_key: key,
      name: (m && m.name) || '',
      old: old == null ? '' : old,
      new: nv,
      unit: (m && (m.price_unit || m.usage_unit)) || '',
      rows: (fix.rows || []).filter((r) => gapPriceKeys([r], true).includes(key))
        .map((r) => ({ rid: r.rid, name: (r.node && r.node.name) || '', drawing_no: (r.node && r.node.drawing_no) || '' }))
    });
  });
  /* ★ 2026-12-02 补缺口「是否类货品」：只收 0/1；键用 parts.seq（node.i），
     合成产品行没有 seq 时退回行名 —— 后端 _inject_ifcat 按同一口径匹配。 */
  const ifcat = {};
  $$('#gapFixBody [data-gap-ifcat]').forEach((el) => {
    const v = String(el.value || '').trim();
    if (v !== '0' && v !== '1') return;
    const rid = el.getAttribute('data-gap-ifcat') || '';
    const row = (fix.rows || []).find((x) => x.rid === rid) || null;
    const n = (row && row.node) || {};
    const seq = String(n.i == null ? '' : n.i).trim();
    const nm = String(n.name || '').trim();
    const key = seq ? ('seq:' + seq) : (nm ? ('name:' + nm) : '');
    if (key) ifcat[key] = v;
  });
  const conversions = [];
  $$('#gapFixBody [data-gap-factor]').forEach((el) => {    if (el.disabled) return;
    const rid = el.dataset.gapRid || '';
    const mk = String(el.dataset.gapMkey || '').trim();
    const fu = String(el.dataset.gapFrom || '').trim();
    const tu = String(el.dataset.gapTo || '').trim();
    const raw = String(el.value == null ? '' : el.value).trim().replace(/,/g, '');
    if (!mk || !fu || !tu || raw === '') return;
    const factor = Number(raw);
    if (!Number.isFinite(factor) || factor <= 0) return;
    conversions.push({
      material: mk, from_unit: fu, to_unit: tu, factor: factor,
      rid: rid, rows: [{ rid: rid }]
    });
    if (rid) touched.add(rid);
  });
  return {
    fields: fields, prices: prices, pricesPending: pendingPrices,
    conversions: conversions, ifcat: ifcat, rows: touched.size,
    changes: Object.values(changeMap)
  };
}

async function confirmGapFix() {
  if (!state.data || !state.gapFix) return;
  const key = state.key;
  const edits = collectGapEdits();
  const procRows = procAuditRows();
  // ★ 2026-11-27：订单号栏已按用户口径从 BOM 核对页 / 缺口面板删除，
  //   这里只在元素存在时才提交订单号（第④步仍有 #orderNo 可填）。
  const ordEl = $('#bomOrderNo') || $('#orderNo');
  const ordVal = orderNoValue();
  const ordOld = String(((state.data.summary || {}).order_no) || '').trim();
  const orderChanged = !!ordEl && !!ordVal && ordVal !== ordOld;
  const ordMissing = !!ordEl && !ordVal;
  const gapRowsNow = state.gapFix.rows || [];
  /* ★ 2026-11-25 用户口径「处理所有缺口，然后后端流程」：
     缺口行本身也交给后端 —— ERP 编号缺口触发「取号 + 新增 ERP 材料」，单价缺口回填物料库。
     所以即使前端没填任何东西、只要这张图还有缺口行，按钮也要真的去跑一遍后端流程。 */
  const needAuto = gapRowsNow.length > 0;
  /* ★ 2026-12-02：只勾了「是否类货品」也算真实改动 —— 它要随建档报文发 ERP，
     不勾着它一起进后端的话，这个选择永远到不了接口。 */
  const ifcatNow = (edits.ifcat && Object.keys(edits.ifcat).length) ? edits.ifcat : null;
  if (!edits.fields && !edits.prices.length && !edits.conversions.length
      && !procRows.length && !state.structuralDirty
      && !orderChanged && !needAuto && !ordMissing && !ifcatNow) {
    toast('没有填写新的缺口数据');
    return;
  }
  closeGapFix();

  const errors = [];
  const warns = [];
  if (edits.pricesPending) {
    /* 只有连行名都没有的价才真的写不进去；空物料键的价后端会按名补键建档。 */
    warns.push('还有 ' + edits.pricesPending + ' 行单价缺少物料名，未写入物料库');
  }
  /* 1) 行内字段先落库（record_save 只写前端这一份 parts；先保存，后端后面
     读到的就是最新行，ERP 回写的编码也不会被旧 parts 覆盖） */
  let savedOk = !edits.fields && !procRows.length && !state.structuralDirty;
  if (edits.fields || procRows.length || state.structuralDirty) {
    busy('保存 ' + Math.max(edits.rows, procRows.length) + ' 行缺口字段…');
    try {
      savedOk = !!(await saveBom(true, { skipGapAudit: true }));
    } catch (e) {
      savedOk = false;
      errors.push('保存异常：' + (e.message || e));
    } finally {
      idle();
    }
    if (!savedOk) errors.push('BOM 校验结果保存失败');
  }

  /* 2) 后端按缺口类型分派：订单号 / 单价回填物料库 / ERP 编号（取号 + 新增材料） */
  let priceOk = 0;
  let convOk = 0;
  let backendMsg = '';
  let remainingGaps = 0;
  let erpResp = null;
  const callBackend = orderChanged || edits.prices.length || edits.conversions.length
    || needAuto || !!ifcatNow;
  if (callBackend) {
    busy('后端处理缺口：订单号 / 产品尺寸 / 单价回填物料库 / ERP 编号取号建档…');
    try {
      const payload = {
        prices: edits.prices.map((p) => ({
          match_key: p.match_key, price: p.new, unit: p.unit,
          name: p.name || '', rows: p.rows || []
        })),
        conversions: (edits.conversions || []).map((c) => ({
          material: c.material, from_unit: c.from_unit,
          to_unit: c.to_unit, factor: c.factor
        }))
      };
      if (orderChanged) payload.order_no = ordVal;
      /* 补缺口勾的「是否类货品」：键是 seq:<parts.seq> 或 name:<行名>，后端按同一口径注入 */
      if (ifcatNow) payload.if_category = ifcatNow;
      const r = await API.gapProcessAll(key, payload);
      erpResp = r;
      backendMsg = (r && r.msg) || '';
      remainingGaps = Number((r && r.remaining_gaps) || 0);
      priceOk = (r && r.prices && r.prices.ok) || 0;
      convOk = (r && r.conversions && r.conversions.ok) || 0;
      const bad = [].concat(
        ((r && r.errors) || []),
        ((r && r.prices && r.prices.failed) || []),
        ((r && r.conversions && r.conversions.failed) || [])
      );
      bad.forEach((x) => errors.push(String(x)));
      /* 部件取号被跳过的行（多半是缺 ERP 分类）→ 明说哪几行、为什么，用户才知道去选分类 */
      const acSkip = (r && r.erp_autocode && r.erp_autocode.skipped_rows) || [];
      if (acSkip.length) {
        const why = acSkip.slice(0, 5).map((x) => (x.name || ('第' + x.seq + '行')) + '：' + (x.error || '')).join('；');
        warns.push('部件取号跳过 ' + acSkip.length + ' 行（' + why + '）');
      }
      /* 材料取号被跳过/建档失败（多半缺 ERP 分类）→ 同样列明料名与原因 */
      const matBlock = ((r && r.erp_material && r.erp_material.blocked) || [])
        .concat((r && r.erp_material && r.erp_material.fail_items) || []);
      if (matBlock.length) {
        const why = matBlock.slice(0, 5).map((x) => (x.name || x.match_key || '材料') + '：' + (x.reason || x.error || '')).join('；');
        warns.push('材料未建档 ' + matBlock.length + ' 行（' + why + '）');
      }
      if (priceOk) {
        const failedKeys = ((r && r.prices && r.prices.failed) || []).map((x) => String(x).split('：')[0]);
        edits.prices.forEach((p) => {
          if (!p.match_key) return;
          if (failedKeys.includes(p.match_key)) return;
          const oldM = state.gapPriceCache[p.match_key] || {};
          state.gapPriceCache[p.match_key] = Object.assign({}, oldM, {
            match_key: p.match_key,
            name: p.name || oldM.name || '',
            price: p.new,
            price_unit: p.unit || oldM.price_unit || ''
          });
        });
      }
    } catch (e) {
      errors.push('后端处理缺口失败：' + (e.message || e));
    } finally {
      idle();
    }
    /* 单价回填 / 单位换算都会改成本 → 重算；ERP 回写编码 / 订单号 → 重载页面 */
    if (priceOk || convOk) {
      busy('重算报价…');
      try { await API.requote(key); } catch (e) { errors.push('重算报价：' + (e.message || e)); }
      finally { idle(); }
    }
    try {
      await loadRecord(key, { from: 'gap-fix' });
      setStep(state.step, true);
    } catch (e) {
      errors.push('重载页面：' + (e.message || e));
    }
    /* ★ 2026-11-30（用户实报「0 缺口了，没法进入下一步」）：
       缺口清空后，后端 s3 仍要等一次 verify_step3 才会打标；不标的话左栏
       第③步一直显示「待校验」、第④步被顺序锁拦住。这里补完缺口且
       当前确实 0 缺口时顺手做一次校验确认（只打流程标，不自动跳步，
       用户仍可在本页核对成本后再点「进入生成 BOM」）。
       ★ 2026-12-03（用户实报「缺口补完也进不了第④步」）：旧条件还要求
       `errors.length === 0` —— 可 ERP 取号/建档失败（数夫 SP 报错、401）也会
       记进 errors，于是「界面缺口已经 0」却不打 s3 标，第④步永远被顺序锁拦。
       建料失败是 ERP 侧的问题，不该拖住 BOM 的确认；缺口确实是 0 就校验放行，
       ERP 的失败照样在 toast / 补缺口记录里如实留着。 */
    if (flowMissing() === 0 && !flowDoneFlag(3)) {
      try {
        const vr = await API.workbenchVerify3(key);
        if (vr && vr.flow) state.flow = vr.flow;
        renderFlow();
      } catch (e) { /* 校验确认失败不否定已完成的补缺口 */ }
    }
  }

  /* 3) 补缺口必须留痕 —— 每次确认都写一条 gap_fill_log：
     谁 / 何时 / 哪张图纸 / 哪些行 / 哪个字段 old→new / 哪些物料单价 old→new /
     成功或部分失败（失败也记，error 不丢）。 */
  let auditMsg = '已写入补缺口记录';
  const onlyOrder = orderChanged && !edits.fields && !edits.prices.length
    && !procRows.length && !state.structuralDirty;
  const auditRows = (edits.changes || []).slice();
  procRows.forEach((p) => {
    const hit = auditRows.find((x) => x.rid === p.rid);
    if (hit) hit.fields = (hit.fields || []).concat(p.fields);
    else auditRows.push(p);
  });
  // ★ 2026-11-25 只补了图纸订单号、没有行内改动 → 没有可记的补缺口行，不写空记录
  if (!onlyOrder || edits.prices.length) {
    try {
      const r = await API.gapFillLog(key, {
        by: state.operator,
        rows: auditRows,
        prices: edits.prices,
        fields: edits.fields + procRows.length,
        price_count: edits.prices.length,
        success: errors.length === 0 && !remainingGaps,
        error: errors.join('；')
      });
      if (!r || !r.ok) auditMsg = '补缺口记录写入失败：' + ((r && r.error) || '接口返回失败');
    } catch (e) {
      auditMsg = '补缺口记录写入失败：' + (e.message || e);
    }
  } else {
    auditMsg = '';
  }
  state.procChanges.clear();
  const parts = [];
  if (orderChanged) parts.push('订单号 ' + ordVal);
  if (edits.fields) parts.push('保存 ' + edits.rows + ' 行 · ' + edits.fields + ' 项字段');
  if (procRows.length) parts.push('调整 ' + procRows.length + ' 行工序');
  if (priceOk) parts.push('更新 ' + priceOk + ' 个物料单价');
  if (convOk) parts.push('补 ' + convOk + ' 条单位换算');
  if (backendMsg) parts.push(backendMsg);
  const head = errors.length ? ('⚠ 缺口部分失败：' + errors.join('；'))
    : (remainingGaps
      ? ('仍有 ' + remainingGaps + ' 个缺口未闭合：请回到缺口面板补齐物料/单价')
      : ('✅ ' + (onlyOrder ? ('订单号已保存：' + ordVal) : ('缺口已处理：' + parts.join(' · ')))));
  /* ERP 错误不能只挂在 3.6s 的 toast 上：处理全部缺口时按图纸留一份完整日志，
     供工具栏「日志」按钮随时回看（含跳过行 / 建档失败 / 单价失败 / 原始返回）。 */
  if (callBackend) {
    recordGapErpLog({
      errors, warns, resp: erpResp, remainingGaps, msg: backendMsg,
      rows: gapRowsNow.length
    });
  }
  toast(head + (warns.length ? '；ℹ ' + warns.join('；') : '') + (auditMsg ? '；' + auditMsg : ''));
  // ★ 2026-11-27（用户口径「一次性保存后需要有个统计页面」）：保存成功后直接出分类汇总，
  //   数字来自后端 stats_cat（随 /api/cad_parse_parts/tree 一起算好）；「全部」= 返回树表，这里落「产品」。
  // ★ 2026-12-01：还有缺口未闭合时不弹汇总，避免把用户带离缺口面板。
  if (!errors.length && !remainingGaps) openBomStats('product');
}

/* --------------------------------------------------------------------------
   分类汇总弹窗（后端 stats_cat 已算好，这里只渲染，不做任何求和）
   -------------------------------------------------------------------------- */
const BST_TABS = { all: '全部', product: '产品', assembly: '部件', material: '材料', proc: '工序' };
const BST_GROUP = { product: '产品', assembly: '部件', material: '材料', proc: '工序' };

// ★ 2026-11-27（用户口径「点产品/部件/材料/工序的汇总都不用弹窗，把之前的树形表替换成汇总」）：
//   汇总不再是 modal-mask，而是 BOM 表区域内的平级面板：开 = 隐藏树表/编辑条/表脚，
//   关 = 原样恢复（树的展开状态、未保存编辑都在 state 里，不丢）。
function showBomStatsPanel(on) {
  const p = $('#bomStatsModal');
  if (p) {
    // ★ 2026-11-27 双保险：class(.on) + inline display。实测只切 hidden 属性时面板不出现
    //   （[hidden] 被页面其它 display 规则压住），inline 的优先级最高，切不动只有元素不存在。
    p.classList.toggle('on', !!on);
    p.style.display = on ? 'flex' : 'none';
  }
  // ★ 2026-11-27：这三块用 inline display 切换，不靠 [hidden] —— `.bom-edit-bar.show` 是
  //   display:flex，[hidden] 会被压住（实测汇总打开后表脚「显示 99/99 行」还留在页面上）。
  ['#bomTableScroll', '#bomEditBar', '#bomTableFoot', '#bomAiDropBar'].forEach((sel) => {
    const el = $(sel);
    if (el) el.style.display = on ? 'none' : '';
  });
  if (!on) syncBomTableHeight();
}

function openBomStats(tab) {
  if (!state.data) { toast('请先读取 BOM'); return; }
  if (!$('#bomStatsModal')) { toast('汇总面板 DOM 缺失（页面是旧版本，请刷新页面）'); return; }
  // ★ 2026-11-27（用户口径「分类汇总按钮与页签组都删掉」）：面板里的分类只跟随上方筛选条；
  //   'all'/空 = 不展示汇总（回树表），其余按分类渲染。
  if (!tab || tab === 'all') { closeBomStats(); return; }
  state.statsTab = BST_TABS[tab] ? tab : 'product';
  showBomStatsPanel(true);
  renderBomStats();
}

function closeBomStats() {
  showBomStatsPanel(false);
}

function renderBomStats() {
  const s = (state.data && state.data.stats_cat) || null;
  const tab = (state.statsTab && state.statsTab !== 'all') ? state.statsTab : 'product';
  // ★ 2026-11-27（用户口径「里面的全部/部件/材料/工序按钮也删除」）：页签组整块已删，
  //   当前分类只在标题后用文字标出；数据口径不变，仍是后端 stats_cat。
  const scope = $('#bomStatsScope');
  if (scope) scope.textContent = ' · ' + (BST_GROUP[tab] || '产品');
  const cards = $('#bomStatsCards');
  const head = $('#bomStatsHead');
  const body = $('#bomStatsBody');
  if (!cards || !head || !body) return;
  if (!s) {
    cards.innerHTML = '';
    head.innerHTML = '';
    body.innerHTML = '<tr><td class="gap-fix-empty">后端没有返回 stats_cat：刷新一次这条记录（旧版本服务不返回该字段）</td></tr>';
    return;
  }
  const hint = $('#bomStatsHint');
  if (hint) {
    hint.textContent = 'BOM 行合计 ' + fmtInt(s.total_rows || 0) + ' 行 · 合计金额 ¥'
      + fmt(s.total_amount || 0) + '（后端 stats_cat，前端不求和）';
  }
  const g = s.groups || {};
  // ★ 2026-11-28（用户口径「统计的 UI 卡片都不好看」）：卡片改成带色调、指标点、
  //   大数值和底部说明的统一 tile；前端只负责版式，数值仍然全部来自后端。
  const card = (label, val, sub, tone) => '<div class="bst-card bst-card-' + (tone || 'blue') + '">'
    + '<div class="bst-card-top"><span class="bst-card-dot"></span><small>' + esc(label) + '</small></div>'
    + '<b>' + val + '</b><em>' + esc(sub || '') + '</em></div>';
  if (tab === 'all') {
    cards.innerHTML = card('合计金额', '¥' + fmt(s.total_amount || 0), '按产品子树累计，父子不重复', 'amber')
      + card('产品', fmtInt((g['产品'] || {}).rows || 0), '行', 'blue')
      + card('部件', fmtInt((g['部件'] || {}).rows || 0), '行', 'violet')
      + card('材料', fmtInt((g['材料'] || {}).rows || 0), '行', 'green')
      + card('工序', fmtInt((g['工序'] || {}).rows || 0), '次', 'cyan')
      + card('BOM 行合计', fmtInt(s.total_rows || 0), '产品 / 部件 / 材料 / 工序', 'slate');
    head.innerHTML = '<th>产品分类</th><th class="num">产品数</th><th class="num">BOM 行</th><th class="num">金额</th>';
    const sorts = s.sorts || [];
    body.innerHTML = sorts.length
      ? sorts.map((x) => '<tr><td><b>' + esc(x.name) + '</b></td>'
        + '<td class="num">' + fmtInt(x.products || 0) + '</td>'
        + '<td class="num">' + fmtInt(x.rows || 0) + '</td>'
        + '<td class="num">¥' + fmt(x.amount || 0) + '</td></tr>').join('')
      : '<tr><td colspan="4" class="gap-fix-empty">这张图没有产品行</td></tr>';
    return;
  }
  const key = BST_GROUP[tab] || '部件';
  const rec = g[key] || { rows: 0, qty: 0, amount: 0, items: [] };
  const items = rec.items || [];
  if (key === '工序') {
    // ★ 2026-11-27（用户实报「工序汇总没看到制程」）：工序表固定多三列 ——
    //   制程（routing_detail.process_category）/ 制程代号 mr_code / 工序代号 proc_code，
    //   三个值全部由后端 display_procs → items 带上来，前端只渲染，不查表也不猜。
    const rcats = {};
    items.forEach((x) => { const c = x.process_category || '未对应制程'; rcats[c] = (rcats[c] || 0) + 1; });
    const catNames = Object.keys(rcats);
    cards.innerHTML = card('工序名数', fmtInt(items.length), '去重后的工序', 'blue')
      + card('工序次数', fmtInt(rec.qty || 0), '道工序被执行', 'green')
      + card('制程数', fmtInt(catNames.length), catNames.join(' · ') || '未对应制程', 'violet')
      + card('工序金额', '¥' + fmt(rec.amount || 0), '价目表 × 次数 × 基数', 'amber');
    head.innerHTML = '<th>工序名称</th><th class="bst-rel-col">关联部件</th>'
      + '<th>制程</th><th>制程代号</th><th>工序代号</th>'
      + '<th class="num">行数</th><th class="num">次数</th><th class="num">金额</th>';
    body.innerHTML = items.length
      ? items.map((x) => {
        const rel = Array.isArray(x.related_parts) ? x.related_parts.filter(Boolean) : [];
        const relMore = rel.length > 2 ? ' <i class="bst-rel-more">+' + (rel.length - 2) + '</i>' : '';
        const relTxt = rel.length
          ? '<span class="bst-rel-txt">' + rel.slice(0, 2).map(esc).join('、') + relMore + '</span>'
          : '<span class="bst-muted">—</span>';
        return '<tr><td><b>' + esc(x.name) + '</b></td>'
          + '<td class="bst-rel" title="' + esc(rel.join('、')) + '">' + relTxt + '</td>'
          + '<td>' + esc(x.process_category || '未对应') + '</td>'
          + '<td class="mono">' + esc(x.mr_code || '—') + '</td>'
          + '<td class="mono">' + esc(x.proc_code || '—') + '</td>'
          + '<td class="num">' + fmtInt(x.rows || 0) + '</td>'
          + '<td class="num">' + fmtInt(x.qty || 0) + ' 次</td>'
          + '<td class="num">¥' + fmt(x.amount || 0) + '</td></tr>';
      }).join('')
      : '<tr><td colspan="8" class="gap-fix-empty">这张图的工序规则没命中（craft_rules 没落到行上）</td></tr>';
    return;
  }
  cards.innerHTML = card(key + ' 行数', fmtInt(rec.rows || 0), '后端统计', 'blue')
    + card('数量 / 用量合计', fmt(rec.qty || 0), '件 · 米 · ㎡', 'green')
    + card(key + ' 金额', '¥' + fmt(rec.amount || 0), '自身成本口径（不含子行汇总）', 'amber');
  head.innerHTML = '<th>' + esc(key) + '名称</th><th class="num">行数</th>'
    + '<th class="num">数量/用量</th><th class="num">金额</th>';
  body.innerHTML = items.length
    ? items.map((x) => '<tr><td>' + esc(x.name) + '</td>'
      + '<td class="num">' + fmtInt(x.rows || 0) + '</td>'
      + '<td class="num">' + fmt(x.qty || 0) + (x.unit ? ' ' + esc(x.unit) : '') + '</td>'
      + '<td class="num">¥' + fmt(x.amount || 0) + '</td></tr>').join('')
    : '<tr><td colspan="4" class="gap-fix-empty">这一分类没有数据</td></tr>';
}

/* --------------------------------------------------------------------------
   处理全部缺口后的 ERP 接口日志
   - toast 只显示 3.6s；ERP 取号 / 建档 / 单价失败等明细按图纸留在这里。
   - 前端只收集后端返回值，不重新判断业务；日志存 localStorage，刷新后还能看。
   -------------------------------------------------------------------------- */
const GAP_ERP_LOG_MAX = 12;
function gapErpLogsKey(key) { return LS_GAP_ERP_LOG + String(key || ''); }
function gapErpText(v) {
  if (v == null) return '';
  if (typeof v === 'string') return v;
  if (typeof v === 'number' || typeof v === 'boolean') return String(v);
  return String(v.error || v.reason || v.name || v.match_key || JSON.stringify(v));
}
function gapErpArr(v) { return Array.isArray(v) ? v : (v == null ? [] : [v]); }
function gapErpUnique(arr) {
  const seen = new Set();
  return gapErpArr(arr).map(gapErpText).filter((s) => {
    s = String(s || '').trim();
    if (!s || seen.has(s)) return false;
    seen.add(s);
    return true;
  });
}
function gapErpCompactItems(arr) {
  return gapErpArr(arr).map((x) => (x && typeof x === 'object') ? {
    name: x.name || '', seq: x.seq == null ? '' : x.seq,
    match_key: x.match_key || '', error: x.error || '', reason: x.reason || ''
  } : { error: gapErpText(x) });
}
function gapErpSnapshot(r) {
  if (!r || typeof r !== 'object') return null;
  return {
    ok: r.ok, msg: r.msg || '', remaining_gaps: Number(r.remaining_gaps || 0),
    errors: gapErpUnique(r.errors),
    erp_autocode: r.erp_autocode ? {
      ok: r.erp_autocode.ok,
      skipped_rows: gapErpCompactItems(r.erp_autocode.skipped_rows)
    } : null,
    erp_material: r.erp_material ? {
      ok: r.erp_material.ok,
      blocked: gapErpCompactItems(r.erp_material.blocked),
      fail_items: gapErpCompactItems(r.erp_material.fail_items)
    } : null,
    prices: r.prices ? { ok: r.prices.ok, failed: gapErpUnique(r.prices.failed) } : null,
    conversions: r.conversions ? { ok: r.conversions.ok, failed: gapErpUnique(r.conversions.failed) } : null
  };
}
function readGapErpLogs(key) {
  try {
    const rows = JSON.parse(localStorage.getItem(gapErpLogsKey(key)) || '[]');
    return Array.isArray(rows) ? rows : [];
  } catch (e) { return []; }
}
function writeGapErpLogs(key, rows) {
  try { localStorage.setItem(gapErpLogsKey(key), JSON.stringify(rows.slice(0, GAP_ERP_LOG_MAX))); }
  catch (e) { /* 隐私模式 / 配额满：不影响主流程 */ }
}
function recordGapErpLog(payload) {
  if (!state.key) return;
  const errors = gapErpUnique(payload.errors || []);
  const warns = gapErpUnique(payload.warns || []);
  const remaining = Number(payload.remainingGaps || 0);
  const status = (errors.length || (payload.resp && payload.resp.ok === false)) ? 'bad'
    : ((warns.length || remaining) ? 'warn' : 'ok');
  const entry = {
    time: nowText(), by: state.operator || '',
    key: state.key, status, msg: String(payload.msg || ''),
    errors, warns, remaining,
    rows: Number(payload.rows || 0),
    resp: gapErpSnapshot(payload.resp)
  };
  const rows = readGapErpLogs(state.key);
  rows.unshift(entry);
  writeGapErpLogs(state.key, rows);
  syncGapErpLogButton();
}
function syncGapErpLogButton() {
  const btn = $('#btnGapErpLog');
  if (!btn) return;
  const rows = readGapErpLogs(state.key);
  const last = rows[0] || null;
  const badge = $('#gapErpLogBadge');
  const n = last ? (last.errors || []).length : 0;
  if (badge) {
    badge.hidden = !n;
    badge.textContent = String(Math.min(n, 99));
  }
  const st = !last ? '' : (last.status === 'bad' ? '有错误' : (last.status === 'warn' ? '部分失败' : '成功'));
  btn.title = '处理全部缺口后 ERP 接口错误日志' + (last ? (' · 最近 ' + last.time + ' · ' + st) : '');
  btn.classList.toggle('gap-erp-has-error', !!n);
}
function gapErpStatusHtml(status) {
  if (status === 'bad') return '<span class="gap-log-st bad">有错误</span>';
  if (status === 'warn') return '<span class="gap-log-st warn">部分失败</span>';
  return '<span class="gap-log-st ok">成功</span>';
}
function renderGapErpLogs(rows) {
  const sub = $('#gapErpLogSub');
  const body = $('#gapErpLogBody');
  if (!body) return;
  if (!rows.length) {
    if (sub) sub.textContent = '文件：' + (state.key || '—') + ' · 共 0 条';
    body.innerHTML = '<div class="gap-log-empty">这张图纸还没有日志。点「处理全部缺口」→「一次性保存全部」后，ERP 接口的错误、跳过行和失败明细会留在这里。</div>';
    return;
  }
  if (sub) sub.textContent = '文件：' + (state.key || '—') + ' · 共 ' + rows.length + ' 条（最近 ' + rows.length + ' 条）';
  body.innerHTML = rows.map((r) => {
    const errs = r.errors || [];
    const warns = r.warns || [];
    let inner = '';
    if (r.msg) inner += '<div class="gap-erp-log-subline">后端：' + esc(r.msg) + '</div>';
    if (r.remaining) inner += '<div class="gap-erp-log-subline">剩余缺口：' + esc(r.remaining) + ' 个</div>';
    if (errs.length) {
      inner += '<div class="gap-erp-errors">' + errs.map((x) => '<span>' + esc(x) + '</span>').join('') + '</div>';
    }
    if (warns.length) {
      inner += '<div class="gap-log-sec"><h5>警告 / 跳过</h5>';
      warns.forEach((x) => {
        inner += '<div class="gap-log-row"><b>提示</b><div class="gap-log-fields"><span class="gap-log-f">' + esc(x) + '</span></div></div>';
      });
      inner += '</div>';
    }
    if (r.resp) {
      inner += '<details class="gap-log-detail"><summary>接口返回明细</summary>'
        + '<pre class="gap-erp-log-pre">' + esc(JSON.stringify(r.resp, null, 2)) + '</pre></details>';
    }
    if (!inner) inner = '<div class="gap-log-empty">本次接口没有返回错误。</div>';
    return '<div class="gap-log-card">'
      + '<div class="gap-log-top"><div><b>' + esc(r.time || '') + '</b>'
      + gapErpStatusHtml(r.status) + '<span class="gap-log-user">' + esc(r.by || '—') + '</span></div>'
      + '<span class="gap-log-count">缺口行 ' + esc(r.rows || 0) + ' · 错误 ' + errs.length + ' · 提示 ' + warns.length + '</span></div>'
      + inner + '</div>';
  }).join('');
}
function openGapErpLogs() {
  if (!state.key) { toast('请先打开一张图纸'); return; }
  const el = $('#gapErpLogModal');
  if (!el) { toast('日志面板缺失，请刷新页面'); return; }
  el.classList.add('show');
  renderGapErpLogs(readGapErpLogs(state.key));
}

async function openGapFixLogs() {
  if (!state.key) { toast('请先打开一张图纸'); return; }
  $('#gapFixLogModal').classList.add('show');
  $('#gapFixLogSub').textContent = '文件：' + state.key + ' · 正在读取补缺口记录…';
  $('#gapFixLogBody').innerHTML = '<div class="gap-log-empty">读取中…</div>';
  await loadGapFixLogs();
}

async function loadGapFixLogs() {
  if (!state.key) return;
  try {
    const r = await API.gapFillLogs(state.key);
    if (!r || !r.ok) throw new Error((r && r.error) || '读取失败');
    renderGapFixLogs(r.rows || []);
  } catch (e) {
    $('#gapFixLogSub').textContent = '文件：' + state.key;
    $('#gapFixLogBody').innerHTML = '<div class="gap-log-empty bad">读取补缺口记录失败：' + esc(e.message || e) + '</div>';
  }
}

function gapLogVal(v) {
  return (v === null || v === undefined || v === '') ? '—' : String(v);
}

function renderGapFixLogs(rows) {
  const sub = $('#gapFixLogSub');
  const body = $('#gapFixLogBody');
  if (!rows.length) {
    sub.textContent = '文件：' + state.key + ' · 共 0 条';
    body.innerHTML = '<div class="gap-log-empty">还没有补缺口记录。在「处理全部缺口」里点一次「一次性保存全部」，这里就会出现一条可查记录。</div>';
    return;
  }
  sub.textContent = '文件：' + state.key + ' · 共 ' + rows.length + ' 条（按时间倒序，最近 ' + rows.length + ' 条）';
  body.innerHTML = rows.map((r, idx) => {
    const detail = r.detail || {};
    const changes = detail.rows || [];
    const prices = detail.prices || [];
    const lineCount = changes.length;
    const fieldN = r.field_count || changes.reduce((n, x) => n + ((x.fields || []).length), 0);
    const priceN = r.price_count || prices.length;
    const st = r.success ? '<span class="gap-log-st ok">成功</span>'
      : '<span class="gap-log-st bad">部分失败</span>';
    let inner = '';
    if (changes.length) {
      inner += '<div class="gap-log-sec"><h5>字段修改</h5>';
      changes.forEach((c) => {
        inner += '<div class="gap-log-row"><b>' + esc(c.name || c.rid || '—') + '</b>'
          + (c.drawing_no ? '<i>' + esc(c.drawing_no) + '</i>' : '') + '<div class="gap-log-fields">'
          + (c.fields || []).map((f) => '<span class="gap-log-f">' + esc(f.label || f.field)
            + '：<s>' + esc(gapLogVal(f.old)) + '</s> → <em>' + esc(gapLogVal(f.new)) + '</em></span>').join('')
          + '</div></div>';
      });
      inner += '</div>';
    }
    if (prices.length) {
      inner += '<div class="gap-log-sec"><h5>物料单价</h5>';
      prices.forEach((p) => {
        const rn = (p.rows || []).map((x) => x.name).filter(Boolean).join('、');
        inner += '<div class="gap-log-row"><b>' + esc(p.name || p.match_key) + '</b>'
          + '<i>' + esc(p.match_key || '') + (rn ? (' · 影响：' + rn) : '') + '</i>'
          + '<div class="gap-log-fields"><span class="gap-log-f">单价：<s>' + esc(gapLogVal(p.old)) + '</s> → <em>'
          + esc(gapLogVal(p.new)) + '</em>' + (p.unit ? ' /' + esc(p.unit) : '') + '</span></div></div>';
      });
      inner += '</div>';
    }
    if (!inner) inner = '<div class="gap-log-empty">这条记录只有计数，没有字段明细。</div>';
    return '<div class="gap-log-card">'
      + '<div class="gap-log-top"><div><b>' + esc(r.op_time || '') + '</b>' + st
      + '<span class="gap-log-user">' + esc(r.user_name || '—') + '</span></div>'
      + '<span class="gap-log-count">' + lineCount + ' 行 · ' + fieldN + ' 字段 · ' + priceN + ' 单价</span></div>'
      + (r.error_msg ? '<div class="gap-log-err">失败原因：' + esc(r.error_msg) + '</div>' : '')
      + '<details class="gap-log-detail"' + (idx === 0 ? ' open' : '') + '><summary>查看明细</summary>' + inner + '</details>'
      + '</div>';
  }).join('');
}

/* --------------------------------------------------------------------------
   4) 生成 BOM / ERP 写入
   -------------------------------------------------------------------------- */
function selectedTargets() {
  return ['bom', 'order', 'bor'];
}

function targetLabel(k) {
  return k === 'bom' ? '标准 BOM' : k === 'order' ? '订单 BOM' : '标准 BOR';
}

function writeStoreKey() { return LS_WRITES + (state.key || ''); }

function loadWriteStates() {
  state.targetStates = { bom: 'idle', order: 'idle', bor: 'idle' };
  state.writeRoute = '';
  state.lastWrite = '';
  if (!state.key) return;
  try {
    const raw = JSON.parse(localStorage.getItem(writeStoreKey()) || '{}');
    ['bom', 'order', 'bor'].forEach((k) => {
      if (raw[k] === 'done' || raw[k] === 'fail') state.targetStates[k] = raw[k];
    });
    state.lastWrite = raw.time || '';
    state.writeRoute = (raw.route === 'order' || raw.route === 'standard') ? raw.route : '';
    if (!state.writeRoute) {
      // 旧缓存没有 route：只在「另一条通道完全 idle」时反推，避免把真正部分失败洗成成功。
      const o = state.targetStates.order;
      const sb = state.targetStates.bom;
      const r = state.targetStates.bor;
      if (o !== 'idle' && sb === 'idle' && r === 'idle') state.writeRoute = 'order';
      if (o === 'idle' && (sb !== 'idle' || r !== 'idle')) state.writeRoute = 'standard';
    }
    // 类货品只推订单 BOM，标准 BOM/BOR 的旧失败不应拖累状态；非类反向同理。
    if (state.writeRoute === 'order') {
      state.targetStates.bom = 'idle';
      state.targetStates.bor = 'idle';
    } else if (state.writeRoute === 'standard') {
      state.targetStates.order = 'idle';
    }
  } catch (e) { /* ignore */ }
}

function saveWriteStates() {
  if (!state.key) return;
  try {
    localStorage.setItem(writeStoreKey(), JSON.stringify({
      bom: state.targetStates.bom, order: state.targetStates.order,
      bor: state.targetStates.bor, route: state.writeRoute || '', time: state.lastWrite
    }));
  } catch (e) { /* ignore */ }
}

function setTargetState(k, v, detail) {
  state.targetStates[k] = v;
  state.targetDetail = state.targetDetail || {};
  if (detail) state.targetDetail[k] = detail;
  renderWriteBadge();
}

/* 产品头一个状态就够：按最后实际推送的通道聚合。
   类货品只看 order；非类只看 bom/bor；手动混合推送才看三类。 */
function writeBadgeStatus() {
  const keys = state.writeRoute === 'order' ? ['order']
    : state.writeRoute === 'standard' ? ['bom', 'bor']
      : ['bom', 'order', 'bor'];
  const states = keys.map((k) => state.targetStates[k] || 'idle');
  if (states.includes('run')) return ['写入中', 'run'];
  // 旧缓存没有 route：后端第④步已完成说明至少有一次真写全部成功；
  // 用它兜住「推送成功但本地还留着旧 fail」的历史状态，也避免换浏览器显示未写入。
  if (!state.writeRoute && state.flow && state.flow.flags && state.flow.flags['4']
      && (!state.flow.key || state.flow.key === state.key)) return ['已写入', 'done'];
  if (states.includes('fail')) return ['失败', 'fail'];
  if (states.includes('done') || state.lastWrite) return ['已写入', 'done'];
  return ['未写入', 'idle'];
}

function renderWriteBadge() {
  const el = $('#genStatus');
  if (!el) return;
  const [text, tone] = writeBadgeStatus();
  el.textContent = state.data ? text : '—';
  el.className = 'gen-write-badge ' + tone;
}

function setWriteActionDisabled(disabled) {
  if (state.step !== 4) return;
  const btn = $('#flowPrimary');
  if (btn) btn.disabled = !!disabled;
}

function renderStep4() {
  const data = state.data;
  const s = data ? (data.summary || {}) : {};
  const product = data ? (data.product_name || state.key) : '尚未选择产品';
  $('#genProductName').textContent = product;
  $('#genProductMeta').textContent = data ? (state.key + ' · ' + (data.source || '') + ' · ' + (s.total || 0) + ' 行') : '—';
  // ★ 2026-12-03：订单号展示跟输入框同一个值（未保存也算），不再各读一份 data.order_no
  const _ordShow = data ? (orderNoValue() || '未填') : '—';
  $('#genOrderNo').textContent = _ordShow;
  // ★ 2026-11-24 用户口径：只有「部件 / 材料 / 工序」，所有构件统一叫「部件」。
  //   计数一律由后端 summary 给（components / materials / procs），前端不自己加。
  $('#genParts').textContent = data ? fmtInt(s.components) : '—';
  $('#genMat').textContent = data ? fmtInt(s.materials) : '—';
  $('#genProc').textContent = data ? fmtInt(s.procs) : '—';
  $('#genGaps').textContent = data ? fmtInt(s.gaps) : '—';
  $('#genFile').textContent = data ? state.key : '—';
  $('#genOrderValue').textContent = data ? (_ordShow === '未填' ? '—' : _ordShow) : '—';
  $('#genLastWrite').textContent = state.lastWrite || '—';
  renderWriteBadge();
  const prereq = $('#writePrereq');
  const missingPrice = Number(s.missing_price || 0);
  const missingErp = Number(s.missing_erp || 0);
  if (missingPrice > 0 || missingErp > 0) {
    prereq.className = 'notice';
    prereq.innerHTML = '<div class="notice-ic">!</div><div><b>当前仍有缺口：缺单价 ' + missingPrice
      + ' 行，缺 ERP 编码 ' + missingErp + ' 行。</b><br>dry-run 会列出跳过/拦截原因；建议先在 ③ 页处理，再写入。</div>';
  } else {
    prereq.className = 'notice blue';
    prereq.innerHTML = '<div class="notice-ic">i</div><div><b>缺口已清零，可以写入。</b><br>一次确认后，按固定顺序提交到数夫 ERP。</div>';
  }
  setWriteActionDisabled(!data || state.writeBusy);
  renderWriteBadge();
}

/* 一键推送成功/失败都按本次实际通道落状态：另一条通道的旧失败不能拖累本次结果。 */
function applyAutoOrderResult(res) {
  state.writeRoute = 'order';
  state.targetStates.bom = 'idle';
  state.targetStates.bor = 'idle';
  const ok = !!(res && res.ok);
  setTargetState('order', ok ? 'done' : 'fail', (res && res.msg) || '一键推送');
  if (ok) state.lastWrite = nowText();
  saveWriteStates();
  renderWriteBadge();
}

function applyAutoStandardResult(rb, rr, fallbackMsg) {
  state.writeRoute = 'standard';
  state.targetStates.order = 'idle';
  const okB = !!(rb && rb.ok);
  const okR = !!(rr && rr.ok);
  setTargetState('bom', okB ? 'done' : 'fail', (rb && rb.msg) || fallbackMsg || '一键推送');
  setTargetState('bor', okR ? 'done' : 'fail', (rr && rr.msg) || fallbackMsg || '一键推送');
  if (okB || okR) state.lastWrite = nowText();
  saveWriteStates();
  renderWriteBadge();
}

function targetDry(k, order) {
  if (k === 'bom') return API.pushBom(state.key, true);
  if (k === 'bor') return API.pushBor(state.key, true);
  // ★ 2026-11-26：订单 BOM 没有 dry-run（用户口径「允许重推，dry-run 不需要」），
  //   调用方 writeAll 已把它从预检循环里摘出去，走到这里只可能是误用。
  return Promise.resolve({ ok: false, msg: '订单 BOM 不做 dry-run，直接推送' });
}

function targetApply(k, order) {
  if (k === 'bom') return API.pushBom(state.key, false);
  if (k === 'bor') return API.pushBor(state.key, false);
  return API.pushOrderBom(state.key, order);
}

async function pushAuto() {
  if (!state.data) { toast('请先读取 BOM'); return; }
  if (state.writeBusy) return;
  const order = orderNoValue();
  const saved = await saveBeforeWrite();
  if (!saved) return;
  const btn = $('#pushAutoBtn');
  state.writeBusy = true;
  setWriteActionDisabled(true);
  if (btn) btn.disabled = true;
  $('#writeLog').textContent = '按「类货品」标记自动选通道…\n';
  try {
    const r = await API.pushAuto(state.key, order);
    if (r.ok === false) {
      // 失败也按本次通道落状态：否则上一次「已写入」会一直挂着，看起来像推送成功。
      if (r.route === 'order_bom') applyAutoOrderResult({ ok: false, msg: r.msg || r.message });
      else if (r.route === 'std_bom_bor') applyAutoStandardResult(r.bom, r.bor, r.msg || r.message);
      appendWriteLog('[失败] ' + (r.msg || '未知原因'));
      toast('一键推送失败：' + (r.msg || ''));
      return;
    }
    appendWriteLog('[分流] ' + (r.route_label || r.route)
      + ' · 产品编码 ' + (r.product_code || '—')
      + ' · 类货品标记 ' + (r.if_category || '空（按非类处理）'));
    if (r.route === 'order_bom') {
      const res = r.result || {};
      appendWriteLog('[订单 BOM] ' + (res.msg || (res.ok ? '已推送' : '失败')));
      applyAutoOrderResult(res);
      toast(res.ok ? '订单 BOM 已推送（类货品）' : '订单 BOM 推送失败，看日志');
      return;
    }
    const rb = r.bom || {};
    const rr = r.bor || {};
    appendWriteLog('[标准 BOM] ' + (rb.msg || '—'));
    appendWriteLog('[标准 BOR] ' + (rr.msg || '—'));
    applyAutoStandardResult(rb, rr, r.msg);
    toast(rb.ok && rr.ok ? '标准 BOM + 标准 BOR 已推送（非类货品）' : '推送有失败项，看日志');
  } catch (e) {
    appendWriteLog('[失败] ' + e.message);
    toast('一键推送失败：' + e.message);
  } finally {
    state.writeBusy = false;
    setWriteActionDisabled(false);
    if (btn) btn.disabled = false;
    renderFlow();
  }
}

function canPush(r) {
  return !!r && r.ok !== false && r.can_push !== false;
}

function drySummary(k, r) {
  if (!r) return '无响应';
  if (r.ok === false) return (r.msg || r.message || 'dry-run 未通过');
  if (!canPush(r)) return 'dry-run 未通过：' + (r.msg || 'can_push=false');
  if (k === 'bom') return 'BomMst ' + (r.bom_count || 0) + ' · SubItem ' + (r.sub_count || 0) + ' · MrItem ' + (r.mr_count || 0) + (r.skipped && r.skipped.length ? ' · 跳过 ' + r.skipped.length : '');
  if (k === 'order') {
    const rows = (r.summary && r.summary.rows) || {};
    return 'FgItem ' + (rows.FgItem || 0) + ' · PtItem ' + (rows.PtItem || 0) + ' · HwItem ' + (rows.HwItem || 0) + ' · PrefInfo ' + (rows.PrefInfo || 0)
      + (r.blocking && r.blocking.length ? ' · 必填缺口 ' + r.blocking.length : '');
  }
  return 'BOR ' + (r.bor_goods || r.bor_count || 0) + ' 个父阶（每父阶 1 道）' + (r.skipped && r.skipped.length ? ' · 跳过 ' + r.skipped.length : '');
}

function dryBlocking(k, r) {
  if (!r) return '';
  const list = [];
  if (r.msg || r.message) list.push(r.msg || r.message);
  if (r.blocking && r.blocking.length) list.push('必填缺口：' + r.blocking.slice(0, 4).join('；'));
  if (r.warnings && r.warnings.length) list.push('警告：' + r.warnings.slice(0, 3).join('；'));
  if (r.skipped && r.skipped.length) list.push('跳过 ' + r.skipped.length + ' 行');
  return list.join(' · ');
}

async function writeAll() {
  if (!state.data) { toast('请先读取 BOM'); return; }
  if (state.writeBusy) return;
  const selected = selectedTargets();
  if (!selected.length) { toast('没有可写入目标'); return; }
  const order = orderNoValue();
  const saved = await saveBeforeWrite();
  if (!saved) return;

  if (selected.includes('order')) {
    const current = String(state.data.order_no || '').trim();
    if (order && order !== current) {
      try {
        await API.setOrderNo(state.key, order);
        state.data.order_no = order;
      } catch (e) {
        toast('订单号保存失败：' + e.message);
        return;
      }
    } else if (!order && current) {
      // 保留后端已有批号
    } else if (!order) {
      toast('订单 BOM 需要订单号；请填写后再写入');
      return;
    }
  }

  state.writeBusy = true;
  setWriteActionDisabled(true);
  // ★ 2026-11-26（用户口径「允许重推，dry-run 不需要」）：
  //   只对标准 BOM / 标准 BOR 预检；订单 BOM 跳过预检直接推，
  //   必填缺口由后端 order_bom_push 在发送前拦截，不落半截报文。
  const dryKeys = selected.filter((k) => k !== 'order');
  if (selected.includes('order')) setTargetState('order', 'idle', '不预检，确认后直接推');
  $('#writeLog').textContent = dryKeys.length
    ? '开始体检 ' + dryKeys.map(targetLabel).join(' / ') + '…\n'
    : '订单 BOM 直接写入（无预检）…\n';
  const results = {};
  for (const k of dryKeys) {
    setTargetState(k, 'run', '正在 dry-run');
    try {
      const r = await targetDry(k, order || state.data.order_no || '');
      results[k] = { ok: true, r: r };
      setTargetState(k, canPush(r) ? 'idle' : 'fail', dryBlocking(k, r) || 'dry-run 完成');
      appendWriteLog('[' + targetLabel(k) + '] ' + (canPush(r) ? 'dry-run 通过：' : 'dry-run 未通过：') + drySummary(k, r));
    } catch (e) {
      results[k] = { ok: false, error: e.message };
      setTargetState(k, 'fail', e.message);
      appendWriteLog('[' + targetLabel(k) + '] dry-run 失败：' + e.message);
    }
  }
  state.writeBusy = false;
  setWriteActionDisabled(false);

  // 订单 BOM 恒进待推（没有预检可拦）；标准 BOM / BOR 只有预检通过才进。
  const pass = selected.filter((k) => k === 'order'
    || (results[k] && results[k].ok && canPush(results[k].r)));
  if (!pass.length) {
    showConfirm({
      title: '预检均未通过',
      body: '<div style="color:#b91c1c;font-weight:600">没有可写入的数据；请先处理缺口或检查 ERP 连接。</div>'
        + '<div style="margin-top:8px;font-size:11px;color:var(--sub)">' + selected.map((k) => esc(targetLabel(k)) + '：' + esc(drySummary(k, results[k] && results[k].r))).join('<br>') + '</div>',
      okText: '关闭', okEnabled: true, onOk: hideConfirm
    });
    return;
  }

  const rowsHtml = selected.map((k) => {
    if (k === 'order') {
      return '<div style="padding:7px 0;border-bottom:1px dashed #e2e8f0">'
        + '<b style="color:#1d4ed8">▸ ' + esc(targetLabel(k)) + '（直接推送，不预检）</b>'
        + '<div style="font-size:11px;color:#475569;margin-top:2px">批号 '
        + esc(order || state.data.order_no || '—')
        + ' · 必填缺口在推送时由后端拦截</div></div>';
    }
    const r = results[k] && results[k].r;
    const ok = results[k] && results[k].ok && canPush(r);
    return '<div style="padding:7px 0;border-bottom:1px dashed #e2e8f0">'
      + '<b style="color:' + (ok ? '#15803d' : '#b91c1c') + '">' + (ok ? '✓' : '!') + ' ' + esc(targetLabel(k)) + '</b>'
      + '<div style="font-size:11px;color:#475569;margin-top:2px">' + esc(drySummary(k, r)) + '</div>'
      + (ok ? '' : '<div style="font-size:10.5px;color:#b45309;margin-top:2px">' + esc(dryBlocking(k, r)) + '</div>')
      + '</div>';
  }).join('');

  showConfirm({
    title: '一键写入确认',
    body: '<div style="font-size:12px;color:#334155">将依次写入以下 ' + pass.length + ' 类数据。<br>标准 BOM / 订单 BOM / 标准 BOR 分别提交，失败不回滚已成功项。</div>'
      + '<div style="margin-top:8px">' + rowsHtml + '</div>',
    okText: '确认写入',
    danger: false,
    onOk: async () => {
      hideConfirm();
      await applyWrites(pass, order || state.data.order_no || '');
    }
  });
}

function appendWriteLog(line) {
  const box = $('#writeLog');
  box.textContent += (box.textContent ? '\n' : '') + '[' + nowText() + '] ' + line;
  box.scrollTop = 1e9;
}

async function applyWrites(targets, order) {
  state.writeBusy = true;
  setWriteActionDisabled(true);
  // 手动写入可能只选一类，也可能三类一起：路由决定头部状态只看哪几个目标。
  const hasStd = targets.includes('bom') || targets.includes('bor');
  const hasOrder = targets.includes('order');
  state.writeRoute = (hasStd && hasOrder) ? 'mixed' : (hasOrder ? 'order' : 'standard');
  if (state.writeRoute === 'order') {
    state.targetStates.bom = 'idle';
    state.targetStates.bor = 'idle';
  } else if (state.writeRoute === 'standard') {
    state.targetStates.order = 'idle';
  }
  const done = [];
  const fail = [];
  for (const k of targets) {
    setTargetState(k, 'run', '正在提交到 ERP…');
    appendWriteLog('[' + targetLabel(k) + '] 提交中…');
    try {
      const r = await targetApply(k, order);
      if (r && r.ok === false) {
        fail.push(k);
        setTargetState(k, 'fail', r.msg || r.message || 'ERP 拒绝');
        appendWriteLog('[' + targetLabel(k) + '] 失败：' + (r.msg || r.message || 'ERP 拒绝'));
      } else {
        done.push(k);
        // 订单 BOM 没有预检，成功后直接把报文行数报出来（FgItem / PtItem / HwItem / PrefInfo）
        const okDetail = k === 'order' ? drySummary(k, r) : '已写入';
        setTargetState(k, 'done', okDetail);
        appendWriteLog('[' + targetLabel(k) + '] 成功：'
          + (k === 'order' ? okDetail : (r && r.msg ? r.msg : '已写入')));
      }
    } catch (e) {
      fail.push(k);
      setTargetState(k, 'fail', e.message);
      appendWriteLog('[' + targetLabel(k) + '] 失败：' + e.message);
    }
  }
  if (done.length) state.lastWrite = nowText();
  saveWriteStates();
  state.writeBusy = false;
  setWriteActionDisabled(false);
  // ★ 2026-11-25：真实写入成功，后端已把第④步落库 → 重新拉进度，
  //   第⑤步的进入资格由后端 allow_max 给（前端不自己放行）
  if (done.length) syncFlow(state.key).then(() => { renderStep4(); renderFlow(); });
  renderStep4();
  if (done.length) toast('✅ 已写入：' + done.map(targetLabel).join(' / ') + (fail.length ? '；失败：' + fail.map(targetLabel).join(' / ') : ''));
  else toast('❌ 写入失败：' + fail.map(targetLabel).join(' / '));
}

/* --------------------------------------------------------------------------
   5) 撤回本系统记录
   -------------------------------------------------------------------------- */
function renderStep5() {
  const has = !!state.data;
  const s = has ? (state.data.summary || {}) : {};
  $('#revokeName').textContent = has ? (state.data.product_name || state.key) : '尚未选择记录';
  $('#revokeBadge').textContent = has ? (state.lastWrite ? '已写入过' : '可撤回') : '待选择';
  $('#revokeParts').textContent = has ? fmtInt(s.parts) : '—';
  $('#revokeGaps').textContent = has ? fmtInt(s.gaps) : '—';
  $('#revokeOrder').textContent = has ? (state.data.order_no || '—') : '—';
  $('#revokeParseState').textContent = has ? ('已落库：' + state.key) : '尚未选择记录';
  $('#revokeBomState').textContent = has ? (state.edits.size ? (editFieldCount() + ' 处修改未保存') : 'BOM 校验结果已保存') : '—';
  const bomDot = $('#revokeBomDot');
  if (bomDot) {
    bomDot.textContent = has ? (state.edits.size ? '!' : '✓') : '·';
    bomDot.className = 'tl-dot' + (has ? (state.edits.size ? ' amber' : ' green') : '');
  }
  $('#revokeErpState').textContent = has ? (state.lastWrite ? ('已写入：' + state.lastWrite + '；ERP 侧需人工撤回') : '未写入') : '—';
  const erpDot = $('#revokeErpDot');
  if (erpDot) {
    erpDot.textContent = state.lastWrite ? '✓' : '→';
    erpDot.className = 'tl-dot' + (state.lastWrite ? ' green' : '');
  }
  $('#revokeParseTime').textContent = has ? (historyTime(findHistory(state.key)) || '—') : '—';
}

function confirmDeleteRecord() {
  if (!state.data) { toast('当前没有可撤回的记录'); return; }
  showConfirm({
    title: '撤回本系统记录',
    body: '将从本地解析库删除 <b>' + esc(state.key) + '</b> 的解析记录与 BOM 树快照。<br><br>'
      + '<span style="color:#b91c1c">不会删除 ERP 中已写入的标准 BOM / 订单 BOM / 标准 BOR。</span><br>'
      + '删除后需要重新上传并解析。',
    okText: '确认撤回',
    danger: true,
    onOk: async () => {
      hideConfirm();
      busy('删除本系统记录…');
      try {
        const r = await API.deleteRecord(state.key);
        if (r && r.ok === false) throw new Error(r.msg || r.error || '删除失败');
        toast('✅ 已撤回本系统记录：' + state.key);
        resetWorkbench();
        await loadHistory();
      } catch (e) {
        toast('撤回失败：' + e.message);
      } finally {
        idle();
      }
    }
  });
}

function resetDownstreamState() {
  // 从 ③/④/⑤ 退回上游（②/①）时，清掉下游未保存的会话态；已落库的解析记录与本地写入留痕不动。
  // 口径与 resetWorkbench 对齐，但保留当前解析结果（data/key/parts/assemblies/rows/quality/pending/prepared）。
  state.edits.clear();
  state.structuralDirty = false;
  state.collapsed.clear();
  state.selectedRow = '';
  state.gapFix = null;
  state.gapPriceCache = {};
  state.gapPriceAt = 0;
  state.gapPricePromise = null;
  state.gapPriceSig = '';
  state.targetStates = { bom: 'idle', order: 'idle', bor: 'idle' };
  state.targetDetail = {};
  state.lastWrite = '';
  state.versions = [];
  state.versionB = 0;
  state.versionBusy = false;
  state.asm = { key: '', loading: false, list: [], view: 'iso' };
  state.filter = 'all';
  state.query = '';
  // 关闭可能悬浮的下游弹窗（缺口 / 版本对比 / 缺口日志）
  ['gapFixModal', 'bomVersionsModal', 'gapFixLogModal', 'gapErpLogModal'].forEach((id) => {
    const m = $('#' + id);
    if (m) m.classList.remove('show');
  });
  const bs = $('#bomSearch'); if (bs) bs.value = '';
  orderNoView('', { force: true });
  const wl = $('#writeLog'); if (wl) wl.textContent = '等待写入…';
}

function resetWorkbench() {
  clearInterval(state.parseTimer);
  state.parseTimer = null;
  state.parse = { taskId: '', running: false, pct: 0, logs: [], error: '', doneKey: '', mode: '' };
  state.key = '';
  state.data = null;
  // ★ 2026-11-25：记录已撤回/清空 → 后端进度也归零，步骤条退回第①步
  state.flow = null;
  state.parts = [];
  state.assemblies = [];
  state.rows = [];
  state.collapsed.clear();
  state.edits.clear();
  state.structuralDirty = false;
  state.targetStates = { bom: 'idle', order: 'idle', bor: 'idle' };
  state.lastWrite = '';
  state.pendingUpload = null;
  state.prepared = null;
  state.preflightDone = false;
  state.quality = null;
  state.qualityData = null;
  state.qualityKey = '';
  state.qualityError = '';
  state.qualityLoading = false;
  state.drawIdx = 0;
  state.filter = 'all';
  state.query = '';
  $('#bomSearch').value = '';
  $('#preflightBox').innerHTML = '';
  $('#preflightBox').removeAttribute('data-uploading');
  orderNoView('', { force: true });
  $('#writeLog').textContent = '等待写入…';
  renderTopContext();
  renderStep1();
  renderParsePage();
  renderBomSummary();
  renderBomTable();
  renderStep4();
  renderStep5();
  setStep(1, true);
}

/* --------------------------------------------------------------------------
   基础数据（原生页，2026-11-25）
   用户口径：点「基础数据」不能再 iframe 嵌旧页（旧页代码要删）。
   这里不硬编码列和表：表清单 / 列头 / 主键 / 隐藏列 / 系统表全部来自
   /api/table/meta；读写走 /api/table/{table}，前端只渲染与收集编辑。
   -------------------------------------------------------------------------- */
// 货品类型字典（与 common/bom_type_dict.py 一致）：1产品/2材料/3部件/…/A部件分类库/D外协工艺
const BASIC_TYPE_LABEL = {
  '1': '产品', '2': '材料', '3': '部件', '4': '设备', '5': '工模具', '6': '刀具',
  '7': '板件', '8': '自定义', '9': '门板自定义', '10': '工序',
  'A': '部件分类库', 'B': '外购件', 'D': '外协工艺'
};
const BASIC_GROUPS = [
  { title: '词典', items: ['glossary', 'purchased_item_dict'] },
  { title: '类别（ERP 同步）', items: ['goods_sort:1', 'goods_sort:3', 'goods_sort:2', 'goods_sort:0'] },
  { title: '货品资料（ERP 同步）', items: ['erp_goods_product', 'erp_goods_part', 'erp_goods_other:A', 'erp_goods_other'] },
  { title: '物料', items: ['material_master', 'material_density', 'material_waste_rate'] },
  { title: '单位', items: ['unit_conversion', 'unit_alias'] },
  { title: '工艺', items: ['routing_master', 'routing_detail'] },
  { title: '图纸 / 模板', items: ['drawing_master', 'bom_template'] },
  { title: '用户', items: ['app_user'] },
  { title: '接口 / 连接', items: ['conn'] }
];
// 解析管道自动维护的表，默认不显示（勾「显示系统表」才出现）
const BASIC_SYS_TABLES = ['cad_parse_result', 'cad_parse_parts'];
const BASIC_SORT_TABLE = 'goods_sort';
/* 按 type 拆标签页的表（key 形如 "表:fGoodsType"）：goods_sort 的树类别、
   ERP 货品其他类（部件分类库 A / 设备 4 / 工模具 5 …）。一次取全 → 前端按这一列过滤。 */
const BASIC_TYPE_COL = { goods_sort: 'fgoodstype', erp_goods_other: 'fGoodsType' };
// 哪些列在基础数据页要画成单位/币种下拉（仅界面控件映射，不在前端算业务值）
const BASIC_UNIT_COLS = {
  material_master: ['usage_unit', 'purchase_unit', 'price_unit'],
  routing_detail: ['price_unit'],
  unit_alias: ['unit']
};
const BASIC_CURRENCY_COLS = { material_master: ['currency'], routing_detail: ['currency'] };

const basicState = {
  meta: [],
  key: '',
  page: 1,
  limit: 50,
  q: '',
  // ★ 2026-11-25（用户实报「物料库没法按文件过滤，筛选字段也没了」）：
  //   filters = 字段筛选 [{col, val}]（AND，SQL 层执行）；fileFilter = 只显示当前图纸相关行。
  filters: [],
  fileFilter: false,
  rows: [],
  total: 0,
  dirty: new Map(),      // pkKey -> 整行（编辑后的副本）
  newSeq: 0,
  loading: false,
  ready: false,
  // 后端下发的列字典：单位 / 币种 / ERP 类别；前端只拿来画下拉，不自己解释业务
  unitOptions: [],
  unitByCode: {},
  currencyOptions: [],
  sortOptions: [],
  // 颜色字典单独接口（6559 条），只给物料库颜色列用
  colorOptions: [],
  colorPickMap: {},
  colorLoading: false
};

function basicKeyParts(key) {
  const parts = String(key || '').split(':');
  return { table: parts[0] || '', type: parts[1] || '' };
}
function basicTypeCol(table) {
  return BASIC_TYPE_COL[table] || '';
}
function basicMetaOf(table) {
  return basicState.meta.find((m) => m.name === table) || null;
}
function basicKeyLabel(key) {
  if (key === 'glossary') return '词典';
  if (key === 'conn') return '接口 / 连接';
  const { table, type } = basicKeyParts(key);
  if (table === BASIC_SORT_TABLE) {
    return (type && type !== '0') ? (BASIC_TYPE_LABEL[type] || '类别') + '类别' : '全部类别';
  }
  /* 货品主档按类型拆（erp_goods_other:A = 部件分类库）：标签用「<类型>资料」；
     不带类型的那一项展示全表（设备/工模具/刀具/板件/外购件） */
  if (table === 'erp_goods_other') {
    return type ? ((BASIC_TYPE_LABEL[type] || type) + '资料') : '其他货品（全部）';
  }
  const m = basicMetaOf(table);
  return m ? m.label.split(' ')[0] : table;
}
function basicPkKey(row, meta) {
  return (meta.pk || []).map((k) => String(row[k] == null ? '' : row[k]).trim()).join('|')
    || ('__row_' + (row.__seq || 0));
}

/* ---- 物料库列字典：单位 / 币种 / 颜色（后端下发，前端只渲染） ----
   2026-11-25 用户实报「这些字段的下拉都没了」：新基础数据页把所有列统一画成
   input，丢掉了旧页的单位/币种下拉、颜色选择、ERP 状态中文标签。这里按列类型
   从后端返回的 *_options 画控件，不在前端维护第二套字典或状态枚举。 */
function basicColorDisplay(o) {
  const code = String((o && o.code) || '').trim();
  const name = String((o && o.name) || '').trim();
  if (name && code) return name + '（' + code + '）';
  return name || code;
}

function basicBuildColorDatalist() {
  let list = document.getElementById('basicColorList');
  if (!list) {
    list = document.createElement('datalist');
    list.id = 'basicColorList';
    document.body.appendChild(list);
  }
  list.innerHTML = basicState.colorOptions.map((o) => {
    const display = basicColorDisplay(o);
    return display ? '<option value="' + esc(display) + '"></option>' : '';
  }).join('');
}

async function ensureBasicColors() {
  if (basicState.colorOptions.length || basicState.colorLoading) return;
  basicState.colorLoading = true;
  try {
    const r = await API.dictColors();
    const rows = (r && r.rows) || [];
    basicState.colorOptions = rows.filter((o) => o && (o.code || o.name));
    basicState.colorPickMap = {};
    basicState.colorOptions.forEach((o) => {
      basicState.colorPickMap[basicColorDisplay(o)] = o;
    });
    basicBuildColorDatalist();
  } catch (e) {
    // 颜色字典读不到不阻断表格；用户仍可手填，保存链路不变
    console.warn('颜色字典读取失败', e);
  } finally {
    basicState.colorLoading = false;
  }
}

function basicUnitInfo(row, c) {
  const info = row && row._unit_info && row._unit_info[c];
  if (info) return info;
  const code = String((row && row[c]) || '').trim();
  const hit = basicState.unitByCode[code];
  if (hit) return hit;
  return { code: code, name: code, label: code ? 'ERP未对应' : '未填', color: code ? '#d97706' : '#94a3b8' };
}

function basicUnitSelectHtml(row, pk, c) {
  const info = basicUnitInfo(row, c);
  const cur = String((row && row[c]) || '').trim();
  let has = !cur;
  const opts = ['<option value=""' + (cur ? '' : ' selected') + '>（未填）</option>'];
  basicState.unitOptions.forEach((o) => {
    const code = String((o && o.code) || '').trim();
    if (!code) return;
    const name = String(o.name || code).trim();
    if (code === cur) has = true;
    opts.push('<option value="' + esc(code) + '"' + (code === cur ? ' selected' : '') + '>'
      + esc(name) + '</option>');
  });
  if (!has && cur) {
    opts.push('<option value="' + esc(cur) + '" selected>' + esc(cur) + '（库里原值）</option>');
  }
  const tip = '存库编号：' + (cur || '(空)') + ' ｜ ' + (info.label || '')
    + (info.erp_code ? (' → ERP ' + info.erp_code + (info.erp_name ? '(' + info.erp_name + ')' : '')) : '');
  return '<td data-col="' + esc(c) + '" style="padding:2px 4px">'
    + '<select class="basic-unit-select" data-k="' + esc(pk) + '" data-c="' + esc(c) + '"'
    + ' title="' + esc(tip) + '">' + opts.join('') + '</select>'
    + '<span class="basic-unit-dot" title="' + esc(info.label || '') + '"'
    + ' style="background:' + esc(info.color || '#94a3b8') + '"></span></td>';
}

function basicCurrencySelectHtml(row, pk, c) {
  const cur = String((row && row[c]) || '').trim();
  const options = basicState.currencyOptions || [];
  if (!options.length) return basicPlainCell(row, pk, c);
  let has = !cur;
  const opts = ['<option value=""' + (cur ? '' : ' selected') + '>（未填）</option>'];
  options.forEach((o) => {
    const code = String((o && o.code) || '').trim();
    if (!code) return;
    const name = String(o.name || code).trim();
    if (code === cur) has = true;
    opts.push('<option value="' + esc(code) + '"' + (code === cur ? ' selected' : '') + '>'
      + esc(name + ' ' + code) + '</option>');
  });
  if (!has && cur) {
    opts.push('<option value="' + esc(cur) + '" selected>' + esc(cur) + '（库里原值）</option>');
  }
  return '<td data-col="' + esc(c) + '" style="padding:2px 4px">'
    + '<select class="basic-currency-select" data-k="' + esc(pk) + '" data-c="' + esc(c) + '"'
    + ' title="下拉选择币种，存的是币种代码">' + opts.join('') + '</select></td>';
}

function basicPlainCell(row, pk, c) {
  const v = row[c] == null ? '' : String(row[c]);
  const shown = v;
  const size = Math.min(Math.max(String(shown).length + 1, 9), 30);
  return '<td data-col="' + esc(c) + '"><input data-k="' + esc(pk) + '" data-c="' + esc(c) + '" size="' + size
    + '" title="' + esc(v) + '" value="' + esc(shown) + '"></td>';
}

function basicColorCell(row, pk, c) {
  const name = String(row.clr_name == null ? '' : row.clr_name).trim();
  const code = String(row.clr_code == null ? '' : row.clr_code).trim();
  return '<td data-col="' + esc(c) + '" style="padding:2px 4px">'
    + '<input class="basic-color-input" data-k="' + esc(pk) + '" data-c="' + esc(c) + '"'
    + ' list="basicColorList" value="' + esc(name) + '" placeholder="选颜色" autocomplete="off"'
    + ' title="' + esc(code ? ('颜色代号：' + code) : '点这里选择颜色（数夫 COPM_ClrMst）') + '"></td>';
}

function basicColorCodeCell(row, c) {
  const code = String(row.clr_code == null ? '' : row.clr_code).trim();
  return '<td data-col="' + esc(c) + '" class="basic-ro basic-color-code" title="'
    + esc(code ? ('颜色代号：' + code) : '选择颜色名称后自动带出') + '">'
    + (code ? esc(code) : '—') + '</td>';
}

function basicErpStatusCell(row, c) {
  const raw = String(row._erp_status || row.erp_match_status || '').trim();
  // 中文文案和颜色都以后端 generic_table_api 的 erp_status_label/_erp_status_color 为准；
  // 前端不维护第二套状态枚举，后端缺字段时退回原始码便于排查。
  const label = String(row.erp_status_label || raw || '—').trim();
  const color = String(row._erp_status_color || '#94a3b8').trim();
  return '<td data-col="' + esc(c) + '" class="basic-ro basic-erp-status" title="' + esc(raw) + '">'
    + '<span class="basic-status-dot" style="background:' + esc(color) + '"></span>'
    + '<span style="color:' + esc(color) + '">' + esc(label) + '</span></td>';
}

/* ★ 2026-11-27 用户口径「不需要显示 1，后端返回 1：是，0：否」：
   页面只显示「是 / 否」，存库仍是 1 / 0（select 的 value 是原值），
   这样编辑保存不会把「是」写回库，一键推送的分流判定也不受影响。 */
function basicIfCategoryCell(row, pk, c) {
  const cur = String(row[c] == null ? '' : row[c]).trim();
  const opts = ['<option value=""' + (cur ? '' : ' selected') + '>（未标注）</option>',
    '<option value="1"' + (cur === '1' ? ' selected' : '') + '>是</option>',
    '<option value="0"' + (cur === '0' ? ' selected' : '') + '>否</option>'];
  if (cur && cur !== '1' && cur !== '0') {
    opts.push('<option value="' + esc(cur) + '" selected>' + esc(cur) + '（库内原值）</option>');
  }
  return '<td data-col="' + esc(c) + '" style="padding:2px 4px">'
    + '<select class="basic-ifcategory-select" data-k="' + esc(pk) + '" data-c="' + esc(c) + '"'
    + ' title="是 = 类货品（推送走订单 BOM）；否 = 非类（标准 BOM + 标准 BOR）">'
    + opts.join('') + '</select></td>';
}

async function ensureBasic() {
  if (basicState.loading) return;
  const panel = $('#basicPanel');
  if (!panel) return;
  if (!basicState.ready) {
    basicState.loading = true;
    try {
      const r = await API.tableMeta();
      basicState.meta = (r && r.tables) || [];
      basicState.ready = true;
      if (!basicState.key) basicState.key = 'goods_sort:0';
    } catch (e) {
      toast('基础数据表清单读取失败：' + e.message);
      basicState.loading = false;
      return;
    }
    basicState.loading = false;
  }
  renderBasicTables();
  if (basicState.key) await loadBasicRows(basicState.key);
}

function renderBasicTables() {
  const box = $('#basicTables');
  if (!box) return;
  const showSys = $('#basicSys') && $('#basicSys').checked;
  box.innerHTML = BASIC_GROUPS.map((g) => {
    const btn = g.items.map((key) => {
      const sel = key === basicState.key ? ' sel' : '';
      return '<button type="button" class="b-tab' + sel + '" data-key="' + esc(key)
        + '" title="' + esc(basicKeyLabel(key)) + '">' + esc(basicKeyLabel(key)) + '</button>';
    }).join('');
    return '<div class="basic-group"><b>' + esc(g.title) + '</b>' + btn + '</div>';
  }).join('') + (showSys ? ('<div class="basic-group"><b>系统表</b>'
    + BASIC_SYS_TABLES.map((t) => '<button type="button" class="b-tab'
      + (t === basicState.key ? ' sel' : '') + '" data-key="' + t + '">'
      + esc(basicKeyLabel(t)) + '</button>').join('') + '</div>') : '');
  $$('#basicTables .b-tab').forEach((b) => {
    b.onclick = () => loadBasicRows(b.dataset.key);
  });
}

async function loadBasicRows(key) {
  // 词典 / 接口连接是本页的两个非表格入口（同一套左目录 + 右侧视图）
  if (key === 'glossary' || key === 'conn') {
    basicState.key = key;
    basicState.dirty.clear();
    renderBasicTables();
    if (key === 'glossary') { setBasicView('glossary'); await loadGlossary(); }
    else { setBasicView('conn'); await loadConn(); }
    return;
  }
  setBasicView('table');
  const { table, type } = basicKeyParts(key);
  const meta = basicMetaOf(table);
  if (!meta) { toast('未知数据表：' + table); return; }
  const changed = key !== basicState.key;
  basicState.key = key;
  basicState.dirty.clear();
  // 换表 → 字段不同，已加的字段筛选必须清掉（否则筛的是别的表的列）；
  // 搜索词也必须清空，否则从物料库搜过的词会带到部件分类库，把新表筛成 0 行。
  if (changed) {
    basicState.page = 1;
    basicState.filters = [];
    basicState.q = '';
    const bq = $('#basicQ');
    if (bq) bq.value = '';
  }
  const typeCol = basicTypeCol(table);
  const typed = !!typeCol;
  const colorReady = (table === 'material_master') ? ensureBasicColors() : Promise.resolve();
  renderBasicFilterBar();
  $('#basicMeta').textContent = '读取中…';
  try {
    // 按类型拆标签页的表（类别树 / 货品其他类）行数不多：一次取全再按类型列过滤
    const params = {
      q: basicState.q,
      file: basicFileTarget(),
      filters: basicState.filters.length ? JSON.stringify(basicState.filters) : ''
    };
    const r = typed
      ? await API.tableRead(table, Object.assign({ page: 1, limit: 500 }, params))
      : await API.tableRead(table, Object.assign({ page: basicState.page, limit: basicState.limit }, params));
    let rows = (r && r.rows) || [];
    if (typed && type && type !== '0') {
      rows = rows.filter((x) => String(x[typeCol] == null ? '' : x[typeCol]) === type);
    }
    basicState.rows = rows;
    basicState.total = typed ? rows.length : Number((r && r.total) || rows.length);
    // 下拉字典由后端随读表响应下发；前端只做 code → name 的显示映射
    basicState.unitOptions = Array.isArray(r && r.unit_options) ? r.unit_options : [];
    basicState.unitByCode = {};
    basicState.unitOptions.forEach((o) => {
      const code = String((o && o.code) || '').trim();
      if (code) basicState.unitByCode[code] = o;
    });
    basicState.currencyOptions = Array.isArray(r && r.currency_options) ? r.currency_options : [];
    basicState.sortOptions = Array.isArray(r && r.sort_options) ? r.sort_options : [];
    await colorReady;
    renderBasicTables();
    renderBasicTable();
  } catch (e) {
    $('#basicMeta').textContent = '读取失败';
    $('#basicBody').innerHTML = '<tr><td class="basic-empty" colspan="1">读取失败：' + esc(e.message) + '</td></tr>';
  }
}

function basicVisibleCols(meta) {
  const hidden = new Set(meta.hidden || []);
  return (meta.cols || []).filter((c) => !hidden.has(c));
}

/* ---- 按文件过滤 + 字段筛选（2026-11-25 用户实报「物料库没法按文件过滤、筛选字段都没了」） ----
   后端能力本来就有：/api/table/{table} 的 file= 按图纸上下文过滤（FILE_FILTER 映射）、
   本轮新增 filters=JSON 字段筛选（列名白名单 + 值包含匹配，SQL 层 AND，total 同步）。
   前端只做：勾「只显示当前文件」、加/删筛选条件、把参数透传过去。 */
function basicFileTarget() {
  const key = String((typeof state !== 'undefined' && state && state.key) || '').trim();
  return (basicState.fileFilter && key) ? key : '';
}

function renderBasicFilterBar() {
  const bar = $('#basicFilterBar');
  if (!bar) return;
  const { table } = basicKeyParts(basicState.key);
  const meta = basicMetaOf(table);
  const wrap = $('#basicFileWrap');
  const sep = $('#basicFileSep');
  const only = $('#basicFileOnly');
  const hint = $('#basicFileHint');
  const canFile = !!(meta && meta.file_filter);
  const key = String((typeof state !== 'undefined' && state && state.key) || '').trim();
  if (wrap) wrap.hidden = !canFile;
  if (sep) sep.hidden = !canFile;
  if (only) {
    only.disabled = !canFile || !key;
    only.checked = !!(canFile && key && basicState.fileFilter);
  }
  if (hint) hint.textContent = (meta && meta.file_filter)
    ? ((key ? key : '未选择图纸') + (canFile ? '' : '（该表不支持按文件过滤）')) : '';
  const sel = $('#basicFieldSel');
  if (sel) {
    const cols = meta ? basicVisibleCols(meta) : [];
    const cur = sel.value;
    sel.innerHTML = cols.map((c) => '<option value="' + esc(c) + '">'
      + esc(basicColLabel(meta, c)) + '</option>').join('');
    if (cur && cols.indexOf(cur) >= 0) sel.value = cur;
    sel.disabled = !cols.length;
  }
  const valInp = $('#basicFieldVal');
  if (valInp) valInp.disabled = !(meta && meta.cols && meta.cols.length);
  const addBtn = $('#basicFieldAdd');
  if (addBtn) addBtn.disabled = !(meta && meta.cols && meta.cols.length);
  const chips = $('#basicFilterChips');
  if (chips) {
    chips.innerHTML = basicState.filters.map((f, i) => '<span class="bf-chip">'
      + esc(meta ? basicColLabel(meta, f.col) : f.col) + ' 含 ' + esc(f.val)
      + '<button type="button" class="bf-del" data-i="' + i + '" title="移除">×</button></span>').join('');
    $$('#basicFilterChips .bf-del').forEach((b) => {
      b.onclick = async () => {
        basicState.filters.splice(Number(b.dataset.i), 1);
        basicState.page = 1;
        await loadBasicRows(basicState.key);
      };
    });
  }
}
// ★ meta.labels 是**按 cols 顺序的数组**（不是 {列名: 中文}），必须按索引取，
//   否则列头会退回英文列名（实测 goods_sort / material_master 都是数组）。
function basicColLabel(meta, c) {
  const i = (meta.cols || []).indexOf(c);
  const labels = meta.labels || [];
  const v = Array.isArray(labels) ? labels[i] : (labels && labels[c]);
  return v || c;
}

/* 操作列：除了删除，物料库还要承接旧页行内的「📤 推」与 ERP 状态徽标。
   ★ 能不能推（can_push）、当前状态（_erp_status）全由后端
     read_response 富化下发（common/generic_table_api.py），前端只按位渲染，不自己解释枚举。 */
function basicRowOpsHtml(row, table, pk) {
  const del = '<button type="button" class="row-del" data-k="' + esc(pk) + '">删除</button>';
  if (table !== 'material_master') return del;
  const mk = String(row && row.match_key || '').trim();
  if (!mk) return del;
  const st = String(row._erp_status || row.erp_match_status || '').trim();
  let ops = '';
  if (st === 'erp_pushed') {
    ops = '<span class="bop-badge ok" title="ERP编码 ' + esc(String(row.material_code || '(未取到)'))
      + '">✅ 已推ERP</span>';
  } else if (st === 'erp_synced') {
    ops = '<span class="bop-badge sync" title="ERP已有此料 ' + esc(String(row.material_code || ''))
      + '">🟢 已同步</span>';
  } else if (st === 'erp_failed') {
    ops = '<a class="bop bop-warn" data-push-mk="' + esc(mk) + '" title="上次推失败，点重试">❌ 推失败重试</a>';
  }
  if (row.can_push && !ops) {
    ops = '<a class="bop bop-push" data-push-mk="' + esc(mk) + '" title="推这条材料到 ERP（按住 Shift 预览 payload）">📤 推</a>';
  }
  return ops ? (ops + del) : del;
}

function renderBasicTable() {
  const { table, type } = basicKeyParts(basicState.key);
  const meta = basicMetaOf(table);
  if (!meta) return;
  const cols = basicVisibleCols(meta);
  const head = $('#basicHead');
  const body = $('#basicBody');
  const typeCol = basicTypeCol(table);
  const typed = !!typeCol;

  head.innerHTML = '<tr>' + cols.map((c) => '<th>' + esc(basicColLabel(meta, c)) + '</th>').join('')
    + '<th class="basic-op-col" style="width:' + (table === 'material_master' ? 176 : 64) + 'px">操作</th></tr>';

  if (!basicState.rows.length) {
    const why = [];
    if (basicState.q) why.push('搜索：' + basicState.q);
    if (basicState.filters.length) why.push('字段筛选 ' + basicState.filters.length + ' 条');
    if (basicFileTarget()) why.push('只显示当前文件：' + basicFileTarget());
    body.innerHTML = '<tr><td colspan="' + (cols.length + 1) + '" class="basic-empty">这张表还没有数据'
      + (why.length ? '（' + esc(why.join(' · ')) + '）' : '') + '</td></tr>';
  } else {
    body.innerHTML = basicState.rows.map((row) => {
      const pk = basicPkKey(row, meta);
      const dirty = basicState.dirty.has(pk) ? ' dirty' : '';
      const cells = cols.map((c) => {
        const v = row[c] == null ? '' : String(row[c]);
        const isType = typeCol && c === typeCol;
        const isEnabled = table === 'purchased_item_dict' && c === 'enabled';
        /* 按类型拆的表：类型列只读显示中文（值仍是 A/1/3 这类代码）。
           以前渲染成可编辑 input，值被换成「部件分类库」这类中文，
           用户一改这行就把它写回 fGoodsType，脏数据；类型由标签页决定，不需要手改 */
        if (isType) {
          return '<td class="basic-ro" title="' + esc(v) + '">'
            + esc(BASIC_TYPE_LABEL[v] || v) + '</td>';
        }
        if (table === 'material_master' && c === 'clr_code') return basicColorCodeCell(row, c);
        if (table === 'material_master' && c === 'clr_name') return basicColorCell(row, pk, c);
        if (table === 'material_master' && c === 'erp_match_status') return basicErpStatusCell(row, c);
        if (c === 'fIfCategory') return basicIfCategoryCell(row, pk, c);
        const unitCols = BASIC_UNIT_COLS[table] || [];
        if (unitCols.indexOf(c) >= 0 && basicState.unitOptions.length) {
          return basicUnitSelectHtml(row, pk, c);
        }
        const curCols = BASIC_CURRENCY_COLS[table] || [];
        if (curCols.indexOf(c) >= 0 && basicState.currencyOptions.length) {
          return basicCurrencySelectHtml(row, pk, c);
        }
        const shown = isEnabled ? ((v === 'True' || v === 'true' || v === '1') ? '1' : '0') : v;
        return basicPlainCell(Object.assign({}, row, { [c]: shown }), pk, c);
      }).join('');
      return '<tr data-k="' + esc(pk) + '" class="basic-row' + dirty + '">' + cells
        + '<td class="basic-op-col">' + basicRowOpsHtml(row, table, pk) + '</td></tr>';
    }).join('');
    // 单元格始终可编辑（旧页也是直接改单元格），编辑即进 dirty，点「保存修改」才算写库
    $$('#basicBody .basic-row').forEach((tr) => {
      const k = tr.dataset.k;
      if (k && k.indexOf('__row_') === 0) tr.classList.add('basic-row-new');
    });
  }

  const pager = $('#basicPageInfo');
  if (pager) pager.textContent = typed ? ('共 ' + basicState.total + ' 行')
    : (basicState.page + ' / ' + Math.max(1, Math.ceil(basicState.total / basicState.limit)));
  const prev = $('#basicPrev');
  const next = $('#basicNext');
  if (prev) prev.disabled = typed || basicState.page <= 1;
  if (next) next.disabled = typed || basicState.page >= Math.max(1, Math.ceil(basicState.total / basicState.limit));
  $('#basicMeta').textContent = basicKeyLabel(basicState.key) + ' · ' + basicState.total + ' 行'
    + (meta.system ? (basicState.key.indexOf('erp_goods_') === 0
      ? ' · ERP 同步会覆盖' : ' · 系统表（解析时会被覆盖）') : '');
  $('#basicHint').textContent = basicState.dirty.size
    ? ('未保存 ' + basicState.dirty.size + ' 行 —— 点「保存修改」写库') : '';
  // 新增按钮文案随表切换：ERP 货品表走「弹窗 + 推 ERP」，其它表仍是本地插行
  const addBtn = $('#basicAdd');
  if (addBtn) {
    const erpKind = ERP_GOODS_KIND[table];
    addBtn.textContent = erpKind ? '➕ 新增货品资料（推 ERP）' : '➕ 新增一行';
    addBtn.title = erpKind
      ? ('弹窗填写资料并立即推送 ERP（' + (erpKind === 'product' ? 'FGData_Inter' : 'PtData_Inter') + '）')
      : '在当前表新增一行，改完点「保存修改」写库';
  }
  bindBasicEditing();
}

function bindBasicEditing() {
  // 普通文本 input 走 input；单位/币种 select 与颜色 datalist 走 change。
  $$('#basicBody [data-k][data-c]').forEach((el) => {
    const isColor = el.classList.contains('basic-color-input');
    const ev = (el.tagName === 'SELECT' || isColor) ? 'change' : 'input';
    el.addEventListener(ev, () => {
      const { table } = basicKeyParts(basicState.key);
      const meta = basicMetaOf(table);
      const k = el.dataset.k;
      const c = el.dataset.c;
      const row = basicState.dirty.get(k)
        || Object.assign({}, basicState.rows.find((x) => basicPkKey(x, meta) === k) || {});
      if (c === 'clr_name') {
        const baseRow = basicState.rows.find((x) => basicPkKey(x, meta) === k);
        const prev = String((baseRow && baseRow.clr_name) == null ? '' : baseRow.clr_name).trim();
        const raw = String(el.value || '').trim();
        if (ev === 'change') {
          const hit = basicState.colorPickMap[raw];
          if (hit) {
            row.clr_name = String(hit.name || '').trim();
            row.clr_code = String(hit.code || '').trim();
            el.value = row.clr_name;
          } else {
            row.clr_name = raw;
            // 清空或改成一个字典里没有的名字 → 代号不能继续沿用，避免名称/代号错配
            if (!raw || raw !== prev) row.clr_code = '';
          }
          const codeCell = el.closest('tr') && el.closest('tr').querySelector('td[data-col="clr_code"]');
          if (codeCell) {
            codeCell.textContent = row.clr_code || '—';
            codeCell.title = row.clr_code ? ('颜色代号：' + row.clr_code) : '选择颜色名称后自动带出';
          }
        } else {
          row.clr_name = raw;
        }
      } else {
        row[c] = el.value;
      }
      basicState.dirty.set(k, row);
      const tr = el.closest('tr');
      if (tr) tr.classList.add('dirty');
      $('#basicHint').textContent = '未保存 ' + basicState.dirty.size + ' 行 —— 点「保存修改」写库';
    });
  });
  $$('#basicBody .row-del').forEach((b) => {
    b.onclick = () => deleteBasicRow(b.dataset.k);
  });
  // 物料库行内「📤 推」（旧页 data-push-mk 的等价实现）
  $$('#basicBody [data-push-mk]').forEach((a) => {
    a.onclick = (e) => {
      e.preventDefault();
      pushOneMaterial(a.dataset.pushMk, !!e.shiftKey);
    };
  });
}

/* ===== 基础数据 › 物料库行内推 ERP（旧页「📤 推」回归，2026-11-25）=====
   ★ 用户口径：只留推送。能不能推（can_push）、当前状态（_erp_status）
     由后端富化下发（common/generic_table_api.py），前端只发请求、画结果。 */
async function pushOneMaterial(mk, dryRun) {
  if (!mk) return;
  if (!dryRun && !confirm('推「' + mk + '」这条材料到数夫 ERP RmData_Inter？\n'
    + '（推成功后 ERP 生成的编码会写回该行「ERP编码」列）')) return;
  try {
    const r = await API.erpPushMaterial({ match_key: mk, dry_run: !!dryRun });
    if (dryRun) {
      toast('dry-run：即将推 ' + ((r && r.count) || 0) + ' 条到 RmData_Inter，未真推 ERP');
      return;
    }
    if (r && r.ok) {
      toast('✅ 已推送 ' + ((r.count) || 0) + ' 条 · 回写 ' + ((r.written) || 0) + ' 个 ERP 编码');
    } else {
      const why = (r && (r.error || (r.response && r.response.ErrorMessage))) || '?';
      toast('❌ 推送失败：' + String(why).slice(0, 180));
    }
    await loadBasicRows(basicState.key);
  } catch (e) {
    toast('网络错误：' + e.message);
  }
}

function addBasicRow() {
  const { table, type } = basicKeyParts(basicState.key);
  // ★ 2026-11-25（用户口径「新增得跟之前一样弹窗页面推送给 ERP」）：
  //   产品资料 / 部件资料是 ERP 同步表，本地插空行会被下次同步覆盖 ——
  //   改成弹窗填资料，保存即推 ERP（产品 FGData_Inter / 部件 PtData_Inter）。
  const erpKind = ERP_GOODS_KIND[table];
  if (erpKind) { openGoodsAdd(erpKind); return; }
  const meta = basicMetaOf(table);
  if (!meta) return;
  const row = {};
  (meta.cols || []).forEach((c) => { row[c] = ''; });
  // 外购件词典新行：先给 NOT NULL 字段业务默认值，用户只补规范名/同义词即可
  if (table === 'purchased_item_dict') {
    row.enabled = '1'; row.part_type = '五金'; row.category = '五金'; row.usage_unit = '个';
  }
  /* 按类型拆的表：新增行直接带上当前标签页的类型值（如部件分类库 = A），
     否则存回库时类型为空，导出的行在任何标签页里都看不到 */
  const typeCol = basicTypeCol(table);
  if (typeCol && type) row[typeCol] = type;
  row.__isNew = true;
  row.__seq = ++basicState.newSeq;
  basicState.rows.unshift(row);
  basicState.dirty.set(basicPkKey(row, meta), row);
  renderBasicTable();
  // 新增行默认可编辑
  $$('#basicBody .basic-row').forEach((tr) => {
    if (tr.dataset.k.indexOf('__row_') === 0) {
      $$('input', tr).forEach((inp) => { inp.readOnly = false; });
    }
  });
}

async function saveBasicRows() {
  const { table } = basicKeyParts(basicState.key);
  const meta = basicMetaOf(table);
  if (!meta || !basicState.dirty.size) { toast('没有要保存的修改'); return; }
  const rows = Array.from(basicState.dirty.values());
  const bad = rows.filter((r) => (meta.pk || []).some((k) => !String(r[k] == null ? '' : r[k]).trim()));
  if (bad.length) {
    toast('有 ' + bad.length + ' 行主键为空：' + (meta.pk || []).join(' / ') + '，补完再保存');
    return;
  }
  const btn = $('#basicSave');
  if (btn) { btn.disabled = true; btn.textContent = '保存中…'; }
  let ok = 0;
  const errs = [];
  for (const row of rows) {
    const payload = Object.assign({}, row);
    delete payload.__isNew;
    delete payload.__seq;
    try {
      await API.tableUpsert(table, payload);
      ok += 1;
    } catch (e) {
      errs.push((row[(meta.pk || [])[0]] || '?') + '：' + e.message);
    }
  }
  if (btn) { btn.disabled = false; btn.textContent = '💾 保存修改'; }
  if (errs.length) {
    toast('保存 ' + ok + ' 行成功，' + errs.length + ' 行失败：' + errs[0]);
  } else {
    toast('✅ 已保存 ' + ok + ' 行');
  }
  await loadBasicRows(basicState.key);
}

async function deleteBasicRow(k) {
  const { table } = basicKeyParts(basicState.key);
  const meta = basicMetaOf(table);
  const row = basicState.rows.find((x) => basicPkKey(x, meta) === k);
  if (!row) return;
  if (row.__isNew) {
    basicState.dirty.delete(k);
    basicState.rows = basicState.rows.filter((x) => basicPkKey(x, meta) !== k);
    renderBasicTable();
    return;
  }
  const pk = {};
  (meta.pk || []).forEach((c) => { pk[c] = row[c]; });
  if (!window.confirm('删除这一行？\n' + (meta.pk || []).map((c) => c + '=' + (row[c] == null ? '' : row[c])).join('  '))) return;
  try {
    await API.tableDelete(table, pk);
    toast('已删除 1 行');
    await loadBasicRows(basicState.key);
  } catch (e) {
    toast('删除失败：' + e.message);
  }
}

/* --------------------------------------------------------------------------
   基础数据 › 新增货品资料（弹窗 + 推 ERP，2026-11-25）
   用户口径：「新增得跟之前一样弹窗页面推送给 ERP」。产品资料走 FGData_Inter、
   部件资料走 PtData_Inter；这两张是 ERP 同步表，本地插空行下次同步就被覆盖，
   所以新增必须走弹窗 → 预览 → 立即推 ERP，成功后补一份本地副本给表格看。
   后端复用既有 POST /api/erp/push_manual（biz_goods_save：必填补齐
   fBusinessUnit/fGoodsOUnit/fSrcType，代号与单位先在本地校验）。
   -------------------------------------------------------------------------- */
const ERP_GOODS_KIND = { erp_goods_product: 'product', erp_goods_part: 'part' };
const goodsState = { kind: '', refs: null, busy: false };

function goodsRefs() { return goodsState.refs || { units: [], sorts: [] }; }

async function loadGoodsRefs() {
  const [u, s] = await Promise.all([API.erpUnitDict(), API.goodsSortList()]);
  goodsState.refs = {
    units: ((u && u.rows) || []).map((x) => ({ code: String(x.code || ''), name: String(x.name || '') }))
      .filter((x) => x.code),
    sorts: ((s && s.rows) || []).map((x) => ({
      code: String(x.fsortcode || ''), name: String(x.fsortname || ''), type: String(x.fgoodstype || '')
    })).filter((x) => x.code)
  };
  return goodsState.refs;
}

function goodsSortItems(kind) {
  const gt = kind === 'product' ? '1' : '3';
  return goodsRefs().sorts.filter((x) => x.type === gt)
    .map((x) => ({ value: x.code, text: (x.name || x.code) + '（' + x.code + '）' }));
}
function goodsUnitItems() {
  return goodsRefs().units.map((x) => ({ value: x.code, text: (x.name || x.code) + '（' + x.code + '）' }));
}

function goodsFields(kind) {
  const now = new Date();
  const edition = now.getFullYear() + '.' + String(now.getMonth() + 1).padStart(2, '0');
  const f = [
    { f: 'fGoodsCode', label: '货品代号', req: 1, ph: '英文/数字/-_，不超过 35 字符，例如 S9030-ZD-120x250' },
    { f: 'fGoodsName', label: '货品名称', req: 1, ph: kind === 'product' ? '例如 圆弧切角边柜' : '例如 左侧板' },
    { f: 'fSortCode', label: '货品类别', combo: 'sort', ph: kind === 'product' ? '选产品类别（可搜编号/名称）' : '选部件类别（可搜编号/名称）',
      note: '只存类别编号；没选时后端按名称解析/兜底' },
    { f: 'fSizeDesc', label: '规格', ph: '例如 120×250×4t' },
    { f: 'fStdUnit', label: '标准单位', req: 1, combo: 'unit', value: 'SET', note: '接口必传；点输入框选单位（可搜中文/代号）' },
    { f: 'fBusinessUnit', label: '交易单位', req: 1, combo: 'unit', value: 'SET', note: '接口必传；默认跟随标准单位' },
    { f: 'fGoodsOUnit', label: '库存单位', combo: 'unit', ph: '留空 = 同标准单位' },
    { f: 'fStdToBusUnit', label: '单位换算比率', value: '1' },
    { f: 'fSrcType', label: '来源类型', select: [['0', '0 自制'], ['1', '1 外购'], ['2', '2 客户提供']], value: '0',
      note: '接口字典 0-自制 1-外购 2-客户提供' },
    { f: 'fIfCategory', label: '是否类货品', select: [['0', '0 非类货品'], ['1', '1 类货品（可挂下阶 BOM）']], value: '0',
      note: 'ERP 铁律：非类货品的子件不能是类货品；要当父件/独立建 BOM 才勾 1' }
  ];
  if (kind === 'product') {
    f.push({ f: 'fProFlag', label: '生产策略', select: [['O', 'O 按本订单生产'], ['F', 'F 按预测计划生产'], ['P', 'P 采购'], ['N', 'N 不生产']],
      value: 'O', note: '产品必传，默认 O' });
  }
  f.push({ f: 'fAlias', label: '别名', ph: '可选' });
  f.push({ f: 'fClrCode', label: '颜色代号', ph: '留空=不传' });
  f.push({ f: 'fRmQltCode', label: '材质代号', ph: '留空=不传' });
  if (kind === 'product') f.push({ f: 'fEdition', label: '版本', value: edition });
  f.push({ f: 'fRemark', label: '备注', ph: '可选' });
  return f;
}

function goodsFormHtml(kind) {
  return goodsFields(kind).map((x) => {
    const star = x.req ? ' <i style="color:#b91c1c;font-style:normal">*</i>' : '';
    const label = '<b>' + esc(x.label) + star + '</b>';
    let ctrl;
    if (x.select) {
      ctrl = '<select data-f="' + x.f + '">' + x.select.map((o) => '<option value="' + esc(o[0]) + '"'
        + (String(x.value) === String(o[0]) ? ' selected' : '') + '>' + esc(o[1]) + '</option>').join('') + '</select>';
    } else {
      ctrl = '<input type="text" data-f="' + x.f + '" value="' + esc(x.value || '') + '"'
        + (x.ph ? ' placeholder="' + esc(x.ph) + '"' : '') + ' autocomplete="off">';
    }
    return '<label>' + label + ctrl + '</label>'
      + (x.note ? '<div class="sf-note">' + esc(x.note) + '</div>' : '');
  }).join('');
}

async function openGoodsAdd(kind) {
  const isProd = kind === 'product';
  const api = isProd ? 'FGData_Inter' : 'PtData_Inter';
  goodsState.kind = kind;
  goodsState.busy = false;
  purgeFancy('goods');
  $('#goodsModalTitle').textContent = isProd ? '新增产品资料' : '新增部件资料';
  $('#goodsModalHint').innerHTML = '推送到数夫 ERP <code>' + api + '</code>；带 <b style="color:#b91c1c">*</b> 必填，'
    + '没填的选填字段不上送（交给 ERP 默认值）。单位 / 类别可直接输入搜索，回车选中。';
  $('#goodsFormHint').textContent = '正在加载单位 / 类别字典…';
  $('#goodsPre').hidden = true;
  $('#goodsPre').textContent = '';
  $('#goodsForm').innerHTML = goodsFormHtml(kind);
  $('#goodsModal').classList.add('show');
  try {
    await loadGoodsRefs();
  } catch (e) {
    $('#goodsFormHint').textContent = '字典加载失败：' + e.message + '（仍可手填代号）';
  }
  if (goodsState.kind !== kind) return;
  // 单位 / 类别走全站共用 fsel（文本模式：输入即搜，候选「名称（代号）」两行显示）
  goodsFields(kind).forEach((x) => {
    if (!x.combo) return;
    const el = $('[data-f="' + x.f + '"]', $('#goodsForm'));
    if (el) initFancyCombo(el, { scope: 'goods', items: x.combo === 'unit' ? goodsUnitItems : () => goodsSortItems(kind) });
  });
  // 标准单位改了 → 交易 / 库存单位还是旧值就跟着走
  const std = $('[data-f="fStdUnit"]', $('#goodsForm'));
  const bus = $('[data-f="fBusinessUnit"]', $('#goodsForm'));
  const ou = $('[data-f="fGoodsOUnit"]', $('#goodsForm'));
  if (std && bus) {
    let last = std.value;
    std.addEventListener('input', () => {
      const v = std.value.trim();
      if (!bus.value.trim() || bus.value.trim() === last) bus.value = v;
      if (ou && ou.value.trim() === last) ou.value = v;
      last = v;
    });
  }
  $('#goodsFormHint').textContent = goodsRefs().units.length
    ? (goodsSortItems(kind).length + ' 个可选类别 · ' + goodsRefs().units.length + ' 个单位')
    : '单位字典为空（可先去「同步 → 单位」拉取）';
  const code = $('[data-f="fGoodsCode"]', $('#goodsForm'));
  if (code) code.focus();
}

function closeGoodsModal() {
  $('#goodsModal').classList.remove('show');
  $('#goodsPre').hidden = true;
  purgeFancy('goods');
  goodsState.busy = false;
}

function goodsValue(f) {
  const el = $('[data-f="' + f + '"]', $('#goodsForm'));
  return el ? String(el.value || '').trim() : '';
}

function goodsCollect() {
  const item = {};
  goodsFields(goodsState.kind).forEach((x) => {
    const v = goodsValue(x.f);
    if (v) item[x.f] = v;
  });
  // ★ 2026-11-26：fIfCategory 由表单「是否类货品」收集（原来硬编码 0，全被当非类货品）
  if (!item.fIfCategory) item.fIfCategory = '0';
  item.fIfUse = '1';
  return item;
}

function goodsValidate(item) {
  const miss = [];
  if (!item.fGoodsCode) miss.push('货品代号');
  if (!item.fGoodsName) miss.push('货品名称');
  if (!item.fStdUnit) miss.push('标准单位');
  if (!item.fBusinessUnit) miss.push('交易单位');
  if (miss.length) { toast('⚠ 必填没填：' + miss.join('、')); return false; }
  if (!/^[\x21-\x7E]+$/.test(item.fGoodsCode)) { toast('⚠ 货品代号只能用英文/数字/-_，不能有中文或空格'); return false; }
  if (item.fGoodsCode.length > 35) { toast('⚠ 货品代号不能超过 35 个字符'); return false; }
  const codes = goodsRefs().units.map((x) => x.code.toUpperCase());
  if (codes.length) {
    const bad = ['fStdUnit', 'fBusinessUnit', 'fGoodsOUnit']
      .filter((k) => item[k] && codes.indexOf(item[k].toUpperCase()) < 0);
    if (bad.length) {
      toast('⚠ 单位「' + item[bad[0]] + '」不在 ERP 单位字典里，请点输入框重新选择（' + bad.length + ' 个不合规）');
      return false;
    }
  }
  return true;
}

async function goodsSend(dry) {
  if (goodsState.busy) return;
  const kind = goodsState.kind;
  const item = goodsCollect();
  if (!goodsValidate(item)) return;
  if (!dry && !item.fSortCode) {
    const ok = window.confirm(kind === 'product'
      ? '没选产品类别，推送时会按名称解析/兜底绑定「其它」产品类别，确认继续？'
      : '没选部件类别，ERP 会建一条无类别资料（后续 BOM/算价查不到），确认继续？');
    if (!ok) return;
  }
  const btn = dry ? $('#goodsPreview') : $('#goodsSubmit');
  const other = dry ? $('#goodsSubmit') : $('#goodsPreview');
  const old = btn.textContent;
  goodsState.busy = true;
  btn.disabled = true;
  if (other) other.disabled = true;
  btn.textContent = dry ? '生成预览…' : '推送中…';
  try {
    const r = await API.erpPushManual({ kind: kind, items: [item], dry_run: !!dry });
    const pre = $('#goodsPre');
    pre.hidden = false;
    pre.textContent = JSON.stringify(dry ? r.payload : { request: r.payload, response: r.erp_response }, null, 2);
    if (dry) {
      $('#goodsFormHint').textContent = (r.warnings || []).length ? ('⚠ ' + r.warnings.join('；')) : '预览完成，以上即发送内容';
      toast('✅ 预览完成，下方就是要发送的内容');
    } else if (r && r.ok) {
      // 推送成功 → 补一份本地副本，表格当场能看到（下次同步 ERP 会再刷，值相同）
      const table = kind === 'product' ? 'erp_goods_product' : 'erp_goods_part';
      try { await API.tableUpsert(table, item); } catch (e) { /* 本地副本失败不影响已推成功 */ }
      toast('✅ ' + (r.message || '已推送 ERP'), 5000);
      closeGoodsModal();
      await loadBasicRows(basicState.key);
    } else {
      $('#goodsFormHint').textContent = (r && r.message) || 'ERP 未接受';
      toast('❌ ' + ((r && r.message) || 'ERP 未接受'), 6000);
    }
  } catch (e) {
    $('#goodsFormHint').textContent = e.message;
    toast('❌ ' + e.message, 6000);
  } finally {
    goodsState.busy = false;
    btn.disabled = false;
    btn.textContent = old;
    if (other) other.disabled = false;
  }
}

/* --------------------------------------------------------------------------
   词典 + 接口 / 连接（基础数据页的两个原生维护入口，2026-11-25）
   - 词典：GET /api/glossary；保存 POST /api/glossary {id, group_key?, words}。
     词表 id → 规则字段的映射在后端（锁纹理词住在 nesting、贵重五金词住在
     purchase_loss），前端只提交「这组词有哪些」，不回写整份规则 dict。
   - 连接：ERP 各段地址 / 表单号 / 账号走 /api/erp/config（留空=继承通用接口，
     密码留空=不改）；数据库 / 存储 / 日志是 /api/app-config 的只读快照。
   -------------------------------------------------------------------------- */
const glossaryState = { items: null, loading: false, q: '' };
const connState = { erp: null, app: null, loading: false };

/* 词表按「它服务哪个判定」归位，规则页顶部就地改，不再单独占一页。
   数据仍是 /api/glossary 同一份、同一写通道，只是展示位置不同：
     · 判定规则页 —— 身份词：这条线是什么件（构件/材料/表面）、声明工艺词
     · 派生材料规则页 —— 材料口径词：能不能派生（门禁）、板件识别、拆串/计价（三张构件词） */
const SCOPE_CARD_IDS = {
  craft_rules: ['type_words', 'material_words', 'surface_words', 'decl_process_words'],
  material_rules: ['purchased_words', 'selfmade_words', 'panel_words',
    'panel_part_words', 'form_words', 'door_part_words'],
};
const SCOPE_CARD_ALL = [].concat.apply([], Object.keys(SCOPE_CARD_IDS).map((k) => SCOPE_CARD_IDS[k]));

/* 词表卡片的按钮绑定（词典页与两个规则页共用，避免各处各写一套） */
function bindGlossarySaves(root) {
  if (!root) return;
  $$('.gg-save', root).forEach((b) => {
    b.onclick = () => {
      const ta = $('textarea[data-id="' + b.dataset.id + '"][data-group="' + b.dataset.group + '"]', root);
      if (ta) saveGlossaryWords(b.dataset.id, b.dataset.group, ta, b);
    };
  });
  $$('.gl-save', root).forEach((b) => {
    b.onclick = () => {
      const ta = $('textarea[data-id="' + b.dataset.id + '"]', root);
      if (ta) saveGlossaryWords(b.dataset.id, '', ta, b);
    };
  });
  $$('.rates-save', root).forEach((b) => {
    b.onclick = () => saveGlossaryRates(b.dataset.id, b);
  });
  $$('.gg-open-table', root).forEach((b) => {
    b.onclick = () => loadBasicRows(b.dataset.table);
  });
  bindGlossaryTable(root);
}

/* 规则页顶部口径块：同一个 DOM 容器，按当前分类换一组卡片 */
async function loadScopeCards() {
  const box = $('#rulesScope');
  if (!box) return;
  const ids = SCOPE_CARD_IDS[rulesState.cat] || [];
  if (!ids.length) { box.hidden = true; box.innerHTML = ''; return; }
  box.hidden = false;
  if (!glossaryState.items) {
    box.innerHTML = '<div class="basic-empty">读取口径词表…</div>';
    await loadGlossary(false);
  }
  renderScopeCards();
}

function renderScopeCards() {
  const box = $('#rulesScope');
  if (!box) return;
  const ids = (SCOPE_CARD_IDS[rulesState.cat] || []).filter((id) => (glossaryState.items || {})[id]);
  box.hidden = !ids.length;
  if (!ids.length) { box.innerHTML = ''; return; }
  const desc = rulesState.cat === 'craft_rules'
    ? '判定口径（先认件再判工序）：<b>构件类型词</b>决定这行算不算构件，'
      + '<b>材料品种词</b>决定按什么计价，<b>表面工艺词</b>只走工序链；改完点保存立即生效。'
    : '派生口径（先过门禁再拆料）：<b>外购/自制词</b>决定这行能不能派生，'
      + '<b>板件识别词</b>决定算不算板材，三张<b>构件词</b>决定拆串与计价口径；'
      + '已解析过的图纸要重新解析才按新口径出数。';
  /* 口径词表默认收起：4~6 组词表展开后 123+127 词会把规则表挤到首屏外，
     规则页的主角是下面那张表，词表按需展开（同一份 /api/glossary 数据、同一写通道） */
  box.innerHTML = '<div class="glossary-desc">' + desc + '</div>'
    + '<details class="glossary-fold"><summary>口径词表 · ' + ids.length + ' 组 · 点开改词</summary>'
    + ids.map((id) => glossaryCardHTML(id, glossaryState.items[id])).join('')
    + '</details>';
  bindGlossarySaves(box);
}

function setBasicView(view) {
  const table = view === 'table';
  const show = { basicToolbar: table, basicFilterBar: table, basicScroll: table, basicPager: table,
    glossaryView: view === 'glossary', connView: view === 'conn' };
  Object.keys(show).forEach((id) => { const el = $('#' + id); if (el) el.hidden = !show[id]; });
}

async function loadGlossary(force) {
  if (!glossaryState.items || force) {
    if (glossaryState.loading) return;
    glossaryState.loading = true;
    $('#glossaryMeta').textContent = '读取中…';
    try {
      const r = await API.glossary();
      glossaryState.items = (r && r.glossary) || {};
    } catch (e) {
      $('#glossaryMeta').textContent = '读取失败';
      toast('词典读取失败：' + e.message);
      glossaryState.loading = false;
      return;
    }
    glossaryState.loading = false;
  }
  renderGlossary();
}

function renderGlossary() {
  const items = glossaryState.items || {};
  const q = glossaryState.q.trim().toLowerCase();
  const ids = Object.keys(items).filter((id) => {
    // 已归位到「判定规则 / 派生材料规则」页的词表，词典页不再重复列
    // （见 SCOPE_CARD_IDS：身份词归判定页，材料口径词归派生材料页）
    if (SCOPE_CARD_ALL.indexOf(id) >= 0) return false;
    if (!q) return true;
    const it = items[id] || {};
    const hay = [it.title, it.desc, (it.words || []).join(' '),
      (it.groups || []).map((g) => (g.name || g.key) + ' ' + (g.words || []).join(' ')).join(' ')]
      .join(' ').toLowerCase();
    return hay.indexOf(q) >= 0;
  });
  const list = $('#glossaryList');
  list.innerHTML = ids.length
    ? ids.map((id) => glossaryCardHTML(id, items[id] || {})).join('')
    : '<div class="basic-empty">没有匹配的词表</div>';
  bindGlossarySaves(list);
  const editable = Object.keys(items).filter((id) => {
    const k = (items[id] || {}).kind;
    return k === 'editable' || k === 'rates' || k === 'table';
  }).length;
  const rateGroups = Object.keys(items).filter((id) => (items[id] || {}).kind === 'rates').length;
  $('#glossaryMeta').textContent = '共 ' + Object.keys(items).length + ' 组 · 可编辑 ' + editable
    + ' 组' + (rateGroups ? '（含费用比例 ' + rateGroups + '）' : '') + ' · 显示 ' + ids.length + ' 组';
  $('#glossaryHint').textContent = '词表改的是「解析期判定」：改完重新解析才影响已落库图纸；'
    + '外购件词典已落库 purchased_item_dict，就在这张卡片上改（规范名/同义词/类型/分类/单位/数量规则/启用），点「保存全部」即写库。'
    + '其余「代码内置」的组要给改 common/part_type_words.py 才不会随发版丢失。'
    + '身份词（构件类型 / 材料品种 / 表面工艺 / 声明工艺）已归到「判定规则」页，'
    + '材料口径词（外购自制 / 板件识别 / 板件·型材·门类构件）已归到「派生材料规则」页（同一份数据，就地可改）。'
    + '费用比例按百分比填写，保存后报价自动标记待重算。';
}

function glossaryCardHTML(id, item) {
  const editable = item.kind === 'editable';
  const isTable = item.kind === 'table';
  const isRates = item.kind === 'rates';
  const badge = isRates ? '<span class="glossary-badge edit">费率</span>'
    : isTable ? '<span class="glossary-badge edit">可编辑 · 数据表</span>'
    : '<span class="glossary-badge ' + (editable ? 'edit' : 'ro') + '">'
      + (editable ? '可编辑' : '代码内置') + '</span>';
  const head = '<div class="glossary-head"><b>' + esc(item.title || id) + '</b>' + badge
    + '<code>' + esc(id) + '</code></div>'
    + '<div class="glossary-desc">' + esc(item.desc || '') + '</div>';
  if (isRates) {
    const rows = (item.items || []).map((it) => '<label class="glossary-rate">'
      + '<b>' + esc(it.label) + '</b>'
      + '<input type="number" data-id="' + esc(id) + '" data-k="' + esc(it.k)
      + '" step="0.1" min="0" max="100" value="' + esc(it.pct) + '">'
      + '<span class="glossary-rate-unit">' + esc(it.unit || '%') + '</span>'
      + (it.tag ? '<span class="gg-tag">' + esc(it.tag) + '</span>' : '')
      + '</label>').join('');
    return '<div class="glossary-card rates">' + head
      + '<div class="glossary-rates">' + rows + '</div>'
      + '<div class="glossary-foot"><span class="glossary-count">'
      + (item.source === 'db' ? '当前取自数据库' : '当前取自引擎配置')
      + '</span><button type="button" class="btn primary rates-save" data-id="' + esc(id)
      + '">💾 应用费用比例</button></div></div>';
  }
  if (item.groups) {
    /* ★ 2026-11-25（用户实报「规则页面没法在上面进行编辑」）：外购件词典原来只能
       看 chips，要改得跳「数据表」页。后端已把整表行带下来（item.rows），
       这里就地渲染成可编辑表格，保存仍走 API.tableUpsert（不另开写库通道）。 */
    if (isTable && Array.isArray(item.rows) && item.rows.length) {
      return glossaryTableCardHTML(id, item, head);
    }
    const groups = item.groups.map((g) => {
      const words = g.words || [];
      const title = esc(g.name || g.key || '')
        + (g.category ? '<span class="gg-tag">' + esc(g.category) + '</span>' : '')
        + (g.unit ? '<span class="gg-tag">' + esc(g.unit) + '</span>' : '');
      if (!editable) {
        return '<div class="glossary-group"><div class="gg-title">' + title + '</div>'
          + '<div class="glossary-words">' + (words.length
            ? words.map((w) => '<span class="glossary-word">' + esc(w) + '</span>').join('')
            : '<span class="glossary-word muted">（空）</span>') + '</div></div>';
      }
      return '<div class="glossary-group"><div class="gg-title">' + title
        + '<button type="button" class="btn gg-save" data-id="' + esc(id) + '" data-group="'
        + esc(g.key) + '">保存</button></div>'
        + '<textarea class="glossary-ta" data-id="' + esc(id) + '" data-group="' + esc(g.key) + '">'
        + esc(words.join('，')) + '</textarea></div>';
    }).join('');
    return '<div class="glossary-card">' + head + groups
      + (isTable
        ? '<div class="glossary-foot"><span class="glossary-count">'
          + (item.table ? '表 ' + esc(item.table) + ' · ' + (item.groups || []).length + ' 类' : '')
          + '</span><button type="button" class="btn primary gg-open-table" data-table="'
          + esc(item.table || '') + '">✎ 打开外购件词典编辑</button></div>'
        : '')
      + '</div>';
  }
  const words = item.words || [];
  if (!editable) {
    return '<div class="glossary-card">' + head
      + '<div class="glossary-words">' + words.map((w) => '<span class="glossary-word">' + esc(w) + '</span>').join('')
      + '</div></div>';
  }
  return '<div class="glossary-card">' + head
    + '<textarea class="glossary-ta" data-id="' + esc(id) + '">' + esc(words.join('，')) + '</textarea>'
    + '<div class="glossary-foot"><span class="glossary-count">' + words.length + ' 个词</span>'
    + '<button type="button" class="btn primary gl-save" data-id="' + esc(id) + '">💾 保存这组词</button>'
    + '</div></div>';
}

/* ---- 外购件词典：词典页就地编辑（行 = purchased_item_dict 一行） ---- */
const PURCHASED_PART_TYPES = ['五金', '电工', '玻璃石材', '软体', '胶漆', '包材'];
const PURCHASED_CATS = ['五金', '辅材'];

function glossaryTableCardHTML(id, item, head) {
  const rows = item.rows || [];
  const opts = (list, cur) => '<option value=""></option>' + list.map((x) =>
    '<option' + (String(x) === String(cur || '') ? ' selected' : '') + '>' + esc(x) + '</option>').join('');
  const body = rows.map((r) => '<tr class="gtd-row" data-old="' + esc(r.canon_name || '') + '">'
    + '<td><input class="gtd-name" value="' + esc(r.canon_name || '') + '" title="规范名（BOM 显示名）"></td>'
    + '<td><input class="gtd-syn" value="' + esc(r.synonym_csv || '') + '" title="同义词，用 | 分隔"></td>'
    + '<td><select class="gtd-pt">' + opts(PURCHASED_PART_TYPES, r.part_type) + '</select></td>'
    + '<td><select class="gtd-cat">' + opts(PURCHASED_CATS, r.category) + '</select></td>'
    + '<td><input class="gtd-unit" value="' + esc(r.usage_unit || '') + '" size="3"></td>'
    + '<td><input class="gtd-qty" value="' + esc(r.qty_rule_id || '') + '" size="5"></td>'
    + '<td style="text-align:center"><input type="checkbox" class="gtd-en"'
    + (String(r.enabled) === '1' ? ' checked' : '') + '></td>'
    + '<td><button type="button" class="btn gtd-del">删除</button></td></tr>').join('');
  return '<div class="glossary-card">' + head
    + '<div class="glossary-table-wrap"><table class="glossary-table"><thead><tr>'
    + '<th style="width:18%">规范名</th><th style="width:26%">同义词（｜分隔）</th>'
    + '<th style="width:11%">类型</th><th style="width:8%">分类</th>'
    + '<th style="width:6%">单位</th><th style="width:8%">数量规则</th>'
    + '<th style="width:5%">启用</th><th style="width:7%">操作</th></tr></thead>'
    + '<tbody>' + body + '</tbody></table></div>'
    + '<div class="glossary-foot"><span class="glossary-count">表 ' + esc(item.table || '')
    + ' · <b class="gtd-count">' + rows.length + '</b> 类</span>'
    + '<button type="button" class="btn gtd-add">＋ 新增一类</button>'
    + '<button type="button" class="btn primary gtd-save">💾 保存全部</button></div></div>';
}

function bindGlossaryTable(list) {
  $$('.glossary-table .gtd-row', list).forEach((tr) => {
    $$('input, select', tr).forEach((el) => {
      const mark = () => tr.classList.add('dirty');
      el.addEventListener('input', mark);
      el.addEventListener('change', mark);
    });
  });
  $$('.gtd-add', list).forEach((b) => {
    b.onclick = () => {
      const tbody = $('.glossary-table tbody', b.closest('.glossary-card'));
      if (!tbody) return;
      const tr = document.createElement('tr');
      tr.className = 'gtd-row dirty';
      tr.dataset.old = '';
      tr.innerHTML = '<td><input class="gtd-name" placeholder="规范名"></td>'
        + '<td><input class="gtd-syn" placeholder="同义词1|同义词2"></td>'
        + '<td><select class="gtd-pt">' + PURCHASED_PART_TYPES.map((x) =>
          '<option>' + esc(x) + '</option>').join('') + '</select></td>'
        + '<td><select class="gtd-cat">' + PURCHASED_CATS.map((x) =>
          '<option>' + esc(x) + '</option>').join('') + '</select></td>'
        + '<td><input class="gtd-unit" value="个" size="3"></td>'
        + '<td><input class="gtd-qty" size="5"></td>'
        + '<td style="text-align:center"><input type="checkbox" class="gtd-en" checked></td>'
        + '<td><button type="button" class="btn gtd-del">删除</button></td>';
      tbody.insertBefore(tr, tbody.firstChild);
      $$('input, select', tr).forEach((el) => {
        el.addEventListener('input', () => tr.classList.add('dirty'));
        el.addEventListener('change', () => tr.classList.add('dirty'));
      });
      $('.gtd-del', tr).onclick = () => deletePurchasedRow($('.gtd-del', tr));
      $('.gtd-name', tr).focus();
    };
  });
  $$('.gtd-del', list).forEach((b) => { b.onclick = () => deletePurchasedRow(b); });
  $$('.gtd-save', list).forEach((b) => { b.onclick = () => savePurchasedDict(b); });
}

async function deletePurchasedRow(btn) {
  const card = btn.closest('.glossary-card');
  const tr = btn.closest('.gtd-row');
  const name = String(tr.dataset.old || '').trim();
  if (!name) { tr.remove(); return; }          // 未保存的新行：直接移除
  if (!window.confirm('从外购件词典删除「' + name + '」？删掉后解析不再按它识别。')) return;
  btn.disabled = true;
  try {
    await API.tableDelete('purchased_item_dict', { canon_name: name });
    toast('已删除「' + name + '」');
    await loadGlossary(true);
  } catch (e) {
    toast('删除失败：' + e.message);
    btn.disabled = false;
  }
}

async function savePurchasedDict(btn) {
  const card = btn.closest('.glossary-card');
  const rows = $$('.gtd-row', card).filter((tr) => tr.classList.contains('dirty'));
  if (!rows.length) { toast('没有修改'); return; }
  const items = [];
  const names = new Set();
  let bad = '';
  rows.forEach((tr) => {
    const name = String($('.gtd-name', tr).value || '').trim();
    if (!name) { bad = bad || '规范名不能为空'; return; }
    if (names.has(name)) { bad = bad || ('规范名重复：' + name); return; }
    // 与没改动的行同名的会被 upsert 覆盖掉别人，先拦下（改名同理）
    if ($$('.gtd-row', card).some((t2) => t2 !== tr
        && String($('.gtd-name', t2).value || '').trim() === name)) {
      bad = bad || ('规范名已存在，换一个：' + name); return;
    }
    names.add(name);
    items.push({
      old: String(tr.dataset.old || '').trim(),
      row: {
        canon_name: name,
        synonym_csv: String($('.gtd-syn', tr).value || '').trim(),
        part_type: String($('.gtd-pt', tr).value || '').trim(),
        category: String($('.gtd-cat', tr).value || '').trim(),
        usage_unit: String($('.gtd-unit', tr).value || '').trim(),
        qty_rule_id: String($('.gtd-qty', tr).value || '').trim(),
        enabled: $('.gtd-en', tr).checked ? 1 : 0
      }
    });
  });
  if (bad) { toast(bad); return; }
  btn.disabled = true;
  const oldText = btn.textContent;
  btn.textContent = '保存中…';
  try {
    for (const it of items) {
      if (it.old && it.old !== it.row.canon_name) {       // 改名：先删旧行再插新行
        await API.tableDelete('purchased_item_dict', { canon_name: it.old });
      }
      await API.tableUpsert('purchased_item_dict', it.row);
    }
    toast('已保存 ' + items.length + ' 类外购件（下次解析生效）');
    await loadGlossary(true);
  } catch (e) {
    toast('保存失败：' + e.message);
    btn.disabled = false;
    btn.textContent = oldText;
  }
}

async function saveGlossaryRates(id, btn) {
  const rates = {};
  const bad = [];
  $$('#glossaryList input[data-id="' + id + '"]').forEach((inp) => {
    const v = Number(inp.value);
    if (!isFinite(v) || v < 0 || v > 100) bad.push(inp.dataset.k);
    else rates[inp.dataset.k] = v;
  });
  if (bad.length) { toast('费用比例要填 0~100 的百分比：' + bad.join('、')); return; }
  btn.disabled = true;
  const old = btn.textContent;
  btn.textContent = '保存并重算中…';
  try {
    const r = await API.glossarySave({ id: id, rates: rates });
    toast((r && r.msg) || '已保存');
    await loadGlossary(true);
  } catch (e) {
    toast('保存失败：' + e.message);
  } finally {
    btn.disabled = false;
    btn.textContent = old;
  }
}

async function saveGlossaryWords(id, groupKey, ta, btn) {
  const words = String(ta.value || '').split(/[，,、;；\n]+/).map((s) => s.trim()).filter(Boolean);
  if (!words.length) { toast('词不能为空'); return; }
  btn.disabled = true;
  try {
    const r = await API.glossarySave({ id: id, group_key: groupKey || '', words: words });
    toast((r && r.msg) || '已保存');
    await loadGlossary(true);
    renderScopeCards();        // 规则页顶部的同一张卡片同步刷新
  } catch (e) {
    toast('保存失败：' + e.message);
  } finally {
    btn.disabled = false;
  }
}

async function loadConn(force) {
  if (connState.erp && !force) { renderConn(); return; }
  if (connState.loading) {
    if (!force) return;
    // 强制刷新时等上一轮请求结束，再发新一轮；否则会用旧响应覆盖刚保存的状态
    for (let i = 0; i < 100 && connState.loading; i++) {
      await new Promise((r) => setTimeout(r, 100));
    }
    if (connState.loading) return;
  }
  connState.loading = true;
  $('#connMeta').textContent = '读取中…';
  const [erp, app] = await Promise.allSettled([API.erpConfig(), API.appConfig()]);
  if (erp.status === 'fulfilled') connState.erp = erp.value || null;
  else toast('ERP 配置读取失败：' + (erp.reason && erp.reason.message || ''));
  if (app.status === 'fulfilled') connState.app = app.value || null;
  else toast('系统配置读取失败：' + (app.reason && app.reason.message || ''));
  connState.loading = false;
  renderConn();
}

function renderConn() {
  const erp = connState.erp || {};
  const rows = erp.rows || [];
  const app = connState.app || {};
  const cfg = app.config || {};
  const list = $('#connList');
  list.innerHTML = '<div class="conn-note">ERP 连接（IP / 账号 / 密码 / 账套）统一在顶部「共用集成」维护一次，'
    + '下面各段只填业务参数（请求路径 / 表单号 / 接口号）。'
    + '配置文件：<code>' + esc(erp.file || '—') + '</code></div>'
    + rows.map(connErpCard).join('')
    + connAccountSetsCard(erp.account_sets || [], erp.account_set || '')
    + connSystemCard(cfg, app.version);
  $$('#connList .conn-save').forEach((b) => {
    b.onclick = () => saveErpSection(b.dataset.sec, b);
  });
  $$('#connList .conn-clear').forEach((b) => {
    b.onclick = () => clearErpSection(b.dataset.sec, b);
  });
  $$('#connList .conn-toggle').forEach((cb) => {
    cb.onchange = () => setErpSectionEnabled(cb);
  });
  $$('#connList select[data-app-sec="db"][data-k="trusted_connection"]').forEach((sel) => {
    sel.onchange = syncSystemAuthFields;
  });
  const accBtn = $('#connAccountSave');
  if (accBtn) accBtn.onclick = () => saveAccountSets(accBtn);
  const sysBtn = $('#connSystemSave');
  if (sysBtn) sysBtn.onclick = () => saveSystemConfig(sysBtn);
  syncSystemAuthFields();
  const onN = rows.filter((r) => r.enabled !== false).length;
  $('#connMeta').textContent = 'ERP ' + rows.length + ' 段（启用 ' + onN + '） · 数据库 '
    + ((cfg.db && cfg.db.database) || '—')
    + (erp.account_set ? ' · ' + erp.account_set : '')
    + (connVersionText(app.version) !== '—' ? ' · 版本 ' + connVersionText(app.version) : '');
}

function connVersionText(v) {
  if (!v) return '—';
  if (typeof v === 'string') return v === 'unknown' ? '—' : v;
  const ver = (v.app_version || v.version || v.name || '');
  return [(ver === 'unknown' ? '' : ver), v.baseline || '',
    v.release_date || v.built || ''].filter(Boolean).join(' ') || '—';
}

function connErpCard(r) {
  const sh = r.shared || {};
  const enabled = r.enabled !== false;
  const dis = enabled ? '' : ' disabled';
  const fields = (r.fields || []).map((f) => {
    const isPwd = f.k === 'password';
    return '<label><b>' + esc(f.label) + '</b><input type="' + (isPwd ? 'password' : 'text')
      + '" data-sec="' + esc(r.section) + '" data-k="' + esc(f.k) + '" value="'
      + esc(isPwd ? '' : (f.value || '')) + '" placeholder="' + esc(isPwd ? (r.has_password ? '已配置，留空不改' : '未设置') : '') + '"'
      + dis + '></label>';
  }).join('');
  // ★ 2026-11-26：连接三件套已抽到顶部共用集成，子段只显示「生效连接」摘要；
  //   历史遗留的本段独立值仍在业务侧优先，这里显式标出来并可一键清空。
  const ownConn = sh.own && Object.keys(sh.own).some((k) => sh.own[k]);
  const sharedLine = (r.section === 'erp_api' || r.section === 'image_share') ? '' :
    '<div class="conn-shared">共用连接：<b>' + esc(sh.base_url || '未设置 IP/地址')
    + '</b><span>账号 ' + esc(sh.username || '未设置')
    + '</span><span>' + (sh.has_password ? '密码已配置' : '密码未设置') + '</span>'
    + (ownConn ? '<span class="conn-shared-warn">本段另有独立连接值，会覆盖上方共用设置</span>' : '')
    + '</div>';
  return '<div class="conn-card' + (enabled ? '' : ' is-off') + '" data-sec="' + esc(r.section) + '">'
    + '<div class="conn-head"><b>' + esc(r.label) + '</b><span class="conn-key">'
    + esc(r.section) + '</span>' + (r.buttons ? '<span class="conn-tag">' + esc(r.buttons) + '</span>' : '')
    + '<label class="conn-switch" title="禁用后：读接口回落 SQL，写接口不可用"><input type="checkbox" class="conn-toggle" data-sec="'
    + esc(r.section) + '"' + (enabled ? ' checked' : '') + '><span>启用</span></label>'
    + '</div>' + sharedLine + '<div class="conn-fields">' + fields + '</div>'
    + '<div class="conn-acts"><button type="button" class="btn primary conn-save" data-sec="'
    + esc(r.section) + '"' + dis + '>保存本段</button>'
    + (ownConn ? '<button type="button" class="btn conn-clear" data-sec="' + esc(r.section)
        + '"' + dis + '>清空本段独立连接</button>' : '')
    + '<span class="conn-state"></span></div></div>';
}

function connAccountSetsCard(sets, current) {
  // ★ 2026-11-26（用户口径）：只要一个账套字段，填什么就显示什么；不做账套列表。
  return '<div class="conn-card conn-accset">'
    + '<div class="conn-head"><b>账套</b><span class="conn-key">erp_api.account_set</span></div>'
    + '<div class="conn-fields">'
    + '<label><b>账套名称</b><input id="connAccountSet" type="text" value="' + esc(current)
    + '" placeholder="填了才显示在顶栏「本地服务 8011」后面，留空即不显示"></label>'
    + '</div><div class="conn-acts"><button type="button" class="btn primary" id="connAccountSave">保存账套</button>'
    + '<span class="conn-state" id="connAccountState"></span></div>'
    + '<div class="conn-note">只做标识与展示（含顶栏），不参与取数；需要切连接时改上方 IP/账号。</div></div>';
}

async function saveAccountSets(btn) {
  const el = $('#connAccountSet');
  const name = String(el && el.value || '').trim();
  btn.disabled = true;
  const old = btn.textContent;
  btn.textContent = '保存中…';
  try {
    const r = await API.accountSetsSave(name ? [name] : [], name);
    toast(name ? ('已保存账套：' + name) : '已清空账套');
    applyAccountSetBadge(name);          // 先用本次提交值立即刷新顶栏（不等二次请求）
    connState.erp = null;
    await loadConn(true);
    await loadAccountSetBadge();         // 再以服务端为准（no-store，不吃缓存）
  } catch (e) {
    toast('保存账套失败：' + e.message);
  } finally {
    btn.disabled = false;
    btn.textContent = old;
  }
}

function applyAccountSetBadge(cur) {
  const el = $('#engineAccountSet');
  if (!el) return;
  const v = String(cur || '').trim();
  el.textContent = v || '';
  el.title = v ? ('账套：' + v) : '账套（基础数据 › 接口/连接 里填写）';
}

async function loadAccountSetBadge() {
  if (!$('#engineAccountSet')) return;
  try {
    const r = await API.accountSets();
    applyAccountSetBadge((r && r.current) || '');
  } catch (e) { /* 静默：顶栏徽标读不到不影响主流程 */ }
}

function connSystemCard(cfg, version) {
  const db = cfg.db || {};
  const storage = cfg.storage || {};
  const logs = cfg.logs || {};
  const files = cfg.config_files || {};
  const authWin = db.trusted_connection !== false;
  const pwdSet = String(db.password || '').indexOf('*') >= 0;
  const inp = (sec, k, label, value, cls, type) => '<label class="sys-field' + (cls ? ' ' + cls : '') + '"><b>'
    + esc(label) + '</b><input type="' + (type || 'text') + '" data-app-sec="' + esc(sec) + '" data-k="' + esc(k)
    + '" value="' + esc(value == null ? '' : value) + '"></label>';
  const pwd = '<label class="sys-field sys-sql-field"><b>密码</b><input type="password" data-app-sec="db"'
    + ' data-k="sa_password" value="" placeholder="' + esc(pwdSet ? '已配置，留空不改' : '未设置') + '"></label>';
  return '<div class="conn-card sys-edit-card">'
    + '<div class="conn-head"><b>数据库 / 存储 / 日志</b><span class="conn-key">app-config</span>'
    + '<span class="conn-tag">可修改</span></div><div class="sys-edit-grid">'
    + inp('db', 'driver', '数据库驱动', db.driver)
    + inp('db', 'server', '服务器', db.server)
    + inp('db', 'database', '数据库', db.database)
    + '<label class="sys-field"><b>认证方式</b><select data-app-sec="db" data-k="trusted_connection">'
    + '<option value="1"' + (authWin ? ' selected' : '') + '>Windows 集成登录</option>'
    + '<option value="0"' + (authWin ? '' : ' selected') + '>SQL 账号</option></select></label>'
    + '<label class="sys-field sys-sql-field"><b>SQL 账号</b><input type="text" data-app-sec="db"'
    + ' data-k="sa_user" value="' + esc(db.sa_user || '') + '"></label>'
    + pwd
    + inp('db', 'timeout', '连接超时（秒）', db.timeout, '', 'number')
    + inp('db', 'login_timeout', '登录超时（秒）', db.login_timeout, '', 'number')
    + inp('storage', 'result_root', '结果目录', storage.result_root)
    + inp('storage', 'export_dir', '导出目录', storage.export_dir)
    + inp('storage', 'cache_dir', '缓存目录', storage.cache_dir)
    + inp('storage', 'docs_dir', '文档目录', storage.docs_dir)
    + inp('storage', 'upload_dir', '上传目录', storage.upload_dir)
    + inp('logs', 'dir', '日志目录', cfg.logs_dir)
    + '<label class="sys-field"><b>日志自动清理</b><select data-app-sec="logs" data-k="auto_clean">'
    + '<option value="1"' + (logs.auto_clean !== false ? ' selected' : '') + '>开启</option>'
    + '<option value="0"' + (logs.auto_clean === false ? ' selected' : '') + '>关闭</option></select></label>'
    + inp('logs', 'retention_days', '日志保留（天）', logs.retention_days, '', 'number')
    + inp('logs', 'max_total_mb', '日志上限（MB）', logs.max_total_mb, '', 'number')
    + '</div><div class="conn-acts"><button type="button" class="btn primary" id="connSystemSave">保存系统配置</button>'
    + '<span class="conn-state" id="connSystemState"></span></div>'
    + '<div class="conn-note">数据库改动保存后立即写入配置；已缓存的连接池/引擎需重启服务才完全切换到新库。'
    + '按域拆分的配置文件：'
    + (Object.keys(files).length
      ? Object.keys(files).map((k) => esc(k) + (files[k] ? ' ✔' : ' ✘')).join(' · ')
      : '—')
    + (cfg.legacy_config_exists ? ' · 仍在兼容读取旧 config_app.json' : '') + '</div></div>';
}

function syncSystemAuthFields() {
  const sel = $('#connList select[data-app-sec="db"][data-k="trusted_connection"]');
  if (!sel) return;
  const win = String(sel.value) === '1';
  $$('#connList .sys-sql-field input').forEach((el) => { el.disabled = win; });
}

async function saveSystemConfig(btn) {
  const patch = { db: {}, logs: {}, storage: {} };
  $$('#connList [data-app-sec]').forEach((el) => {
    const sec = el.dataset.appSec;
    const k = el.dataset.k;
    if (!patch[sec] || !k) return;
    let v = String(el.value == null ? '' : el.value);
    if (k === 'sa_password' && !v.trim()) return;      // 留空 = 不改密码
    if (el.type === 'password') v = v.trim();
    patch[sec][k] = v;
  });
  if (!Object.keys(patch.db).length && !Object.keys(patch.storage).length
      && !Object.keys(patch.logs).length) { toast('没有可保存的配置'); return; }
  btn.disabled = true;
  const old = btn.textContent;
  btn.textContent = '保存中…';
  const setState = (msg) => { const el = $('#connSystemState'); if (el) el.textContent = msg; };
  setState('');
  try {
    const r = await API.appConfigSave(patch);
    await loadConn(true);                       // 先刷新真实配置，避免用户看到旧值又点保存
    const n = Object.keys((r && r.written) || {}).reduce((a, k) => a + ((r.written[k] || []).length), 0);
    toast('已保存系统配置（' + n + ' 项）');
    setState('已保存，数据库改动重启后完全生效');
  } catch (e) {
    toast('保存系统配置失败：' + e.message);
    setState('保存失败：' + e.message);
  } finally {
    btn.disabled = false;
    btn.textContent = old;
  }
}

async function setErpSectionEnabled(cb) {
  const section = cb.dataset.sec;
  const enabled = !!cb.checked;
  cb.disabled = true;
  try {
    await API.erpConfigEnabled(section, enabled);
    toast(enabled ? ('已启用 ' + section) : ('已禁用 ' + section + '（读接口回落 SQL）'));
    connState.erp = null;
    await loadConn(true);
  } catch (e) {
    cb.checked = !enabled;
    cb.disabled = false;
    toast('切换接口状态失败：' + e.message);
  }
}

async function saveErpSection(section, btn) {
  const inputs = $$('#connList input[data-sec="' + section + '"][data-k]');
  const kv = {};
  inputs.forEach((inp) => {
    const v = String(inp.value || '').trim();
    if (!v) return;                      // 留空 = 不改（密码尤其如此）
    kv[inp.dataset.k] = v;
  });
  if (!Object.keys(kv).length) { toast('这一段没有改动'); return; }
  btn.disabled = true;
  try {
    const r = await API.erpConfigSave({ [section]: kv });
    toast('已保存 ' + section + '（' + Object.keys(kv).length + ' 个字段）');
    await loadConn(true);
  } catch (e) {
    toast('保存失败：' + e.message);
  } finally {
    btn.disabled = false;
  }
}

async function clearErpSection(section, btn) {
  if (!window.confirm('清空这一段自己的地址 / 账号 / 密码？\n清空后重新继承「ERP 通用接口」。')) return;
  btn.disabled = true;
  try {
    const r = await API.erpConfigClear(section);
    toast((r && r.msg) || ('已清空 ' + section));
    await loadConn(true);
  } catch (e) {
    toast('清空失败：' + e.message);
  } finally {
    btn.disabled = false;
  }
}

async function testErpConn() {
  const btn = $('#connTest');
  btn.disabled = true;
  const old = btn.textContent;
  btn.textContent = '测试中…';
  try {
    const r = await API.erpTest() || {};
    const bits = [];
    if (r.tcp) bits.push('TCP ' + (r.tcp.ok ? ('通 ' + r.tcp.ms + 'ms') : '不通'));
    if (r.http) bits.push('HTTP ' + (r.http.ok ? (r.http.status + ' ' + (r.http.ms || '') + 'ms') : '失败'));
    const bad = (r.sections || []).filter((s) => s && s.agrees_with_top === false);
    const text = (r.verdict || (r.ok ? '可通' : '未通过')) + (bits.length ? '（' + bits.join(' · ') + '）' : '')
      + (bad.length ? ' · 地址与顶行不一致的段：' + bad.map((s) => s.label || s.section).join('、') : '');
    $('#connHint').textContent = '测试结果：' + text + ((r.base_url) ? ' · 生效地址 ' + r.base_url : '');
    toast('ERP 连接：' + text);
  } catch (e) {
    $('#connHint').textContent = '测试失败：' + e.message;
    toast('测试失败：' + e.message);
  } finally {
    btn.disabled = false;
    btn.textContent = old;
  }
}

/* --------------------------------------------------------------------------
   设置子页（原生页，2026-11-25）
   解析规则 / 专家 · 技能 / 模型配置：不再 iframe 嵌旧站。
   规则走 /api/rules*（参数型的中文名 / 说明 / 单位由后端 param_items 给，
   条数与启用数由后端 summary 给）；技能读 /api/skills；模型走 /api/vlm/models*。
   -------------------------------------------------------------------------- */
const RULE_CATS = [
  { key: 'erp_code_rules', label: 'ERP编号匹配', kind: 'list', note: '产品/部件/材料统一按本地主数据匹配ERP编号；自定义规则优先，解析不调ERP接口' },
  { key: 'craft_rules', label: '判定规则', kind: 'list', note: '关键词 → 这是什么件 / 走哪些工序 / 制程 / ERP类别 / BOM模板；一条规则只判一件，不派生材料' },
  /* ★ 2026-12-03（用户口径「判定规则和派生材料规则分清楚」）：
     材料派生独立成 material_rules 表：一条规则 = 一条派生配方（基材 + N 条附加行）。
     和判定规则是两张表、两条写通道，同一张图纸两边各命中各的，互不覆盖。 */
  { key: 'material_rules', label: '派生材料规则', kind: 'list',
    note: '一条配方：哪些件 → 派生成几行什么材料（基材材料名 + 附加材料行 1..N）' },
  { key: 'skill_match_rules', label: '专家匹配规则', kind: 'list', note: '按文件名 / 图纸类型 / 图纸内容自动选默认专家；兜底规则保证不会空选' },
  { key: 'cad_geom_rules', label: '图纸几何', kind: 'param', note: '轮廓 / 直线 / 板厚阈值' },
  { key: 'cabinet_rules', label: '柜体几何计算', kind: 'param', note: '拆板 / 门 / 背板 / 层板构造尺寸' },
  { key: 'confirm_rules', label: '确认评分', kind: 'param', note: '匹配得分' },
  { key: 'manual_confirm_rules', label: '体检补录', kind: 'param', note: '体检弹窗的字段开关 / 列名 / 待确认词；改完下次体检即生效' },
  { key: 'dim_chain_rules', label: '尺寸链', kind: 'param', note: '板厚 / 容差 / 接缝' }
];
const GOODS_TYPE_LABEL = { 1: '产品', 2: '材料', 3: '部件' };

const rulesState = { cat: 'craft_rules', q: '', cache: {}, loading: false, editing: null,
  refs: { categories: [], templates: [], procs: [], routes: [], processRoutes: {} } };

function ruleCatOf(key) { return RULE_CATS.find((c) => c.key === key) || RULE_CATS[0]; }

async function openRules() {
  const cat = ruleCatOf(rulesState.cat);
  renderRuleCats();
  if (!rulesState.cache[cat.key]) await loadRuleCat(cat.key);
  else renderRules();
}

function renderRuleCats() {
  const box = $('#rulesCats');
  if (!box) return;
  const btn = (c) => {
    const d = rulesState.cache[c.key];
    const n = d ? (c.kind === 'list' ? (d.rules || []).length : (d.param_items || []).length) : '';
    return '<button type="button" class="r-cat' + (c.key === rulesState.cat ? ' sel' : '') + '" data-cat="'
      + esc(c.key) + '" title="' + esc(c.note) + '">' + esc(c.label)
      + (n !== '' ? '<span class="n">' + n + '</span>' : '') + '</button>';
  };
  box.innerHTML = ['list', 'param'].map((kind) => {
    const items = RULE_CATS.filter((c) => c.kind === kind);
    if (!items.length) return '';
    return '<div class="basic-group"><b>' + (kind === 'list' ? '规则' : '参数') + '</b>'
      + items.map(btn).join('') + '</div>';
  }).join('');
  $$('#rulesCats .r-cat').forEach((b) => {
    b.onclick = async () => {
      rulesState.cat = b.dataset.cat;
      renderRuleCats();
      if (!rulesState.cache[b.dataset.cat]) await loadRuleCat(b.dataset.cat);
      else renderRules();
    };
  });
}

async function loadRuleCat(cat) {
  $('#rulesMeta').textContent = '读取中…';
  const catMeta = ruleCatOf(cat);
  try {
    const r = await API.rulesCat(catMeta.key);
    rulesState.cache[cat] = r || {};
    rulesState.cat = cat;
    renderRuleCats();
    renderRules();
  } catch (e) {
    $('#rulesMeta').textContent = '读取失败';
    toast('规则读取失败：' + e.message);
  }
}

function ruleSearchText(x) {
  if (!x || typeof x !== 'object') return '';
  const bits = [x.id, x.name, x.category_name, x.category_code, x.description, x.note,
    x.bom_template_name, x.bom_template_code, (x.tags || []).join(' '), x.usage_mode || '',
    x.goods_type == null ? '' : (GOODS_TYPE_LABEL[x.goods_type] || x.goods_type),
    x.match_by ? (MATCH_BY_LABEL[x.match_by] || x.match_by) : '',
    x.match_field ? (ERP_MATCH_FIELD_LABEL[x.match_field] || x.match_field) : '',
    x.match_type ? (ERP_MATCH_TYPE_LABEL[x.match_type] || x.match_type) : '',
    x.code, x.pattern, (x.patterns || []).join(' '),
    erpRuleConditions(x).map(erpConditionText).join(' '),
    (x.modes || []).join(' '),
    (x.expert_ids || []).map((id) => skillLabel(id)).join(' ')]
    .filter(Boolean);
  const kw = (x.match && x.match.keywords) || x.keywords || (x.condition && x.condition.keywords) || [];
  const procs = (x.process && x.process.standard_processes) || [];
  return bits.concat(kw).concat(procs).join(' ');
}

const MATCH_BY_LABEL = { filename: '文件名', mode: '图纸类型', content: '图纸内容', default: '兜底默认' };
const ERP_MATCH_FIELD_LABEL = {
  name: '名称', material: '物料键', spec: '规格', part_no: '件号/图号',
  match_key: '业务键', part_type: '部件类型', sort_code: '分类编号', any: '全字段'
};
const ERP_MATCH_TYPE_LABEL = { exact: '精确', contains: '包含', prefix: '开头是', regex: '正则' };
const ERP_MATCH_LOGIC_LABEL = { all: '全部满足', any: '满足任一' };
const ERP_MASTER_LABEL = {
  name: '名称', drawing_no: '图号', thickness: '厚度', color: '颜色', spec: '规格',
  length: '长度', width: '宽度', height: '高度'
};
function erpRuleMasterFields(x) {
  const r = x || {};
  if (String(r.match_mode || '') !== 'master' && !Array.isArray(r.master_fields)) return [];
  const out = [];
  (Array.isArray(r.master_fields) ? r.master_fields : ['name']).forEach((f) => {
    const k = String(f || '').trim().toLowerCase();
    if (ERP_MASTER_LABEL[k] && out.indexOf(k) < 0) out.push(k);
  });
  // ★ 2026-12-02 用户口径「勾哪个条件就用哪个条件匹配」：不再自动补名称。
  return out;
}
function erpRuleMasterText(x) {
  return erpRuleMasterFields(x).map((f) => ERP_MASTER_LABEL[f]).join(' + ');
}

/* ERP 编号规则的多条件：新规则读 conditions；旧规则把顶层单条件当一条。 */
function erpRuleConditions(x) {
  const r = x || {};
  const raw = Array.isArray(r.conditions) ? r.conditions : [];
  const out = [];
  raw.forEach((c) => {
    if (!c || typeof c !== 'object') return;
    const pats = Array.isArray(c.patterns) ? c.patterns
      : String(c.patterns || c.pattern || '').split(/[，,、;；\n]+/);
    const clean = pats.map((p) => String(p || '').trim()).filter(Boolean);
    if (!clean.length) return;
    out.push({
      match_field: String(c.match_field || 'name'),
      match_type: String(c.match_type || 'exact'),
      patterns: clean
    });
  });
  if (out.length) return out;
  if (r.match_field || r.patterns || r.pattern) {
    const pats = Array.isArray(r.patterns) ? r.patterns : [r.pattern || ''];
    const clean = pats.map((p) => String(p || '').trim()).filter(Boolean);
    if (clean.length) {
      return [{
        match_field: String(r.match_field || 'name'),
        match_type: String(r.match_type || 'exact'),
        patterns: clean
      }];
    }
  }
  return [];
}

function erpRuleLogic(x) {
  return String((x && x.match_logic) || 'all') === 'any' ? 'any' : 'all';
}

function erpConditionText(c) {
  const fld = ERP_MATCH_FIELD_LABEL[c.match_field] || c.match_field || '名称';
  const typ = ERP_MATCH_TYPE_LABEL[c.match_type] || c.match_type || '精确';
  return fld + typ + '：' + (c.patterns || []).join('、');
}

const ERP_COND_FIELD_OPTIONS = [
  ['name', '名称'], ['material', '物料键'], ['spec', '规格'],
  ['part_no', '件号/图号'], ['match_key', '业务键'], ['part_type', '部件类型'],
  ['sort_code', '分类编号'], ['any', '全字段']
];
const ERP_COND_TYPE_OPTIONS = [
  ['exact', '精确相等'], ['contains', '包含'], ['prefix', '开头是'], ['regex', '正则']
];

function erpConditionRowHTML(c, idx) {
  const row = c || {};
  const field = String(row.match_field || 'name');
  const type = String(row.match_type || 'exact');
  const pats = Array.isArray(row.patterns) ? row.patterns.join('，') : String(row.patterns || '');
  return '<div class="erp-cond-row" data-cond-row="' + esc(idx) + '">'
    + '<select data-cf="match_field">' + ERP_COND_FIELD_OPTIONS.map((o) => '<option value="' + esc(o[0])
      + '"' + (o[0] === field ? ' selected' : '') + '>' + esc(o[1]) + '</option>').join('') + '</select>'
    + '<select data-cf="match_type">' + ERP_COND_TYPE_OPTIONS.map((o) => '<option value="' + esc(o[0])
      + '"' + (o[0] === type ? ' selected' : '') + '>' + esc(o[1]) + '</option>').join('') + '</select>'
    + '<input type="text" data-cf="patterns" value="' + esc(pats)
      + '" placeholder="多个关键词用逗号分隔" autocomplete="off">'
    + '<button class="erp-cond-del" type="button" title="删除这条条件">×</button>'
    + '</div>';
}



function skillLabel(id) {
  const sid = String(id || '');
  const rows = (UPLOAD_SKILLS || []).concat((typeof skillsState !== 'undefined' && skillsState.list) || []);
  const s = rows.find((x) => String(x.id) === sid);
  return s ? ((s.avatar ? s.avatar + ' ' : '') + (s.name || sid)).trim() : sid;
}

function renderRules() {
  const cat = ruleCatOf(rulesState.cat);
  const d = rulesState.cache[cat.key] || {};
  const list = $('#rulesList');
  if (!list) return;
  // 规则页顶部的口径词表（判定页 = 身份词，派生材料页 = 材料口径词；其余分类收起）
  loadScopeCards();
  const q = rulesState.q.trim().toLowerCase();
  if (cat.kind === 'param') {
    const items = (d.param_items || []).filter((p) => !q
      || ((p.label || '') + ' ' + (p.desc || '') + ' ' + (p.key || p.path || '')).toLowerCase().indexOf(q) >= 0);
    list.innerHTML = items.length ? items.map((p) => {
      const key = p.key || p.path || '';
      const ctrl = p.control || 'text';
      const val = p.value == null ? '' : (Array.isArray(p.value) ? p.value.join(',') : p.value);
      let input;
      if (ctrl === 'bool') {
        input = '<input type="checkbox" data-k="' + esc(key) + '"' + (p.value ? ' checked' : '') + '>';
      } else if (ctrl === 'select') {
        const opts = (p.options || []).map((o) => '<option value="' + esc(o.value) + '"'
          + (String(val) === String(o.value) ? ' selected' : '') + '>' + esc(o.label) + '</option>').join('');
        input = '<select data-k="' + esc(key) + '">' + opts + '</select>';
      } else {
        input = '<input type="text" value="' + esc(val) + '" data-k="' + esc(key) + '">';
      }
      return '<div class="rule-param" data-key="' + esc(key) + '">'
        + '<div class="rp-label">' + esc(p.label) + '</div>'
        + '<div class="rp-desc">' + esc(p.desc || '') + '</div>'
        + '<div class="rp-input">' + input
        + '<span class="rp-unit">' + esc(p.unit || '') + '</span>'
        + '<button type="button" class="btn param-save" data-k="' + esc(key) + '">保存</button></div></div>';
    }).join('')
      : '<div class="basic-empty">没有匹配的参数</div>';
    $$('#rulesList .param-save').forEach((b) => {
      b.onclick = () => saveRuleParam(cat.key, b.dataset.k, b);
    });
    $('#rulesMeta').textContent = cat.label + ' · ' + (d.param_items || []).length + ' 项'
      + (d.missing_labels && d.missing_labels.length ? ' · 缺少中文说明 ' + d.missing_labels.length + ' 项' : '');
    $('#rulesHint').textContent = '改完点「保存」立即生效；参数值直接进解析流程。';
    $('#rulesAdd').disabled = true;
    return;
  }
  $('#rulesAdd').disabled = false;
  const allRows = d.rules || [];
  const rankById = new Map(allRows.map((x, i) => [String(x.id), i + 1]));
  const rows = allRows.filter((x) => !q || ruleSearchText(x).toLowerCase().indexOf(q) >= 0);
  const legend = cat.key === 'craft_rules'
    ? '<div class="rule-legend"><b>命中顺序</b>'
      + '<span class="rp-band hot">≤10 最高</span>'
      + '<span class="rp-band high">11–30 高</span>'
      + '<span class="rp-band mid">31–60 中</span>'
      + '<span class="rp-band low">60+ 低</span>'
      + '<em>数字越小越先命中 · 同优先级按列表顺序 · 停用规则沉底</em></div>'
    : '';
  list.innerHTML = rows.length
    ? legend + rows.map((x) => ruleRowHTML(cat.key, x, rankById.get(String(x.id)))).join('')
    : '<div class="basic-empty">' + (q ? '没有匹配的规则' : '这一类还没有规则') + '</div>';
  $$('#rulesList .rule-row').forEach((row) => {
    const id = row.dataset.id;
    const cb = $('input[type=checkbox]', row);
    if (cb) cb.onchange = () => toggleRule(cat.key, id, cb.checked, cb);
    const edit = $('.rule-edit', row);
    if (edit) edit.onclick = () => openRuleEdit(cat.key, id);
    const del = $('.rule-del', row);
    if (del) del.onclick = () => deleteRule(cat.key, id, row);
  });
  const s = d.summary || {};
  $('#rulesMeta').textContent = cat.label + ' · ' + (s.total != null ? s.total : rows.length)
    + ' 条 · 启用 ' + (s.enabled != null ? s.enabled : '—');
  $('#rulesHint').textContent = q
    ? '搜索命中 ' + rows.length + ' 条；勾选框直接启停。'
    : (cat.key === 'skill_match_rules'
      ? '勾选框直接启停；点「编辑」改匹配依据 / 关键词 / 默认专家 / 优先级。数字越小越先命中，第一条命中即停。'
      : (cat.key === 'erp_code_rules'
        ? '内置兜底：产品/部件按名称+长宽高唯一匹配，材料按键/名称+库内尺寸唯一匹配。自定义规则优先；可按关键词条件，也可按「名称 / 名称+厚度 / 名称+颜色…」与本地 ERP 主数据字段对照，编号唯一才带出（不猜）；解析不调 ERP 接口。'
        : (cat.key === 'material_rules'
          ? '一条规则 = ①看图纸哪段字 ②填关键词 ③子表填派生成哪些行（材料 / 部件 / 外购 + ERP编号 + 用量计算）。'
            + '第一行是基材（留空或 {material} = 用图纸材质）；这条规则同时就是该件的材料判定，'
            + '工序也在这里（列表上「制程」那一行）。判定规则页不再放材料规则。'
          : '勾选框直接启停；点「编辑」改关键词 / ERP类别 / 工序 / 制程 / BOM模板 / 优先级。列表已按优先级升序排列（数字越小越先命中，第一条命中即停）。')));
}

/* 材料派生规则的一行：① 看图纸哪段字 + 关键词 → ③ 派生成哪些行（子表）。
   工序/分类/模板属判定侧，此页不摊开（要看点「编辑」或在判定规则页看同一条）。 */
function matRuleRowHTML(x, rank) {
  const prio = rulePriorityInfo(x);
  const FIELD_LABEL = { name: '部件名称', material: '部件材质',
    name_or_material: '名称或材质', name_or_material_or_spec: '名称 / 材质 / 规格' };
  const fld = String((x.match && x.match.field) || 'name_or_material_or_spec');
  const kw = ((x.match && x.match.keywords) || []).filter(Boolean);
  const all = kw.length === 1 && String(kw[0]).trim() === '*';
  const facts = ['看图纸「' + (FIELD_LABEL[fld] || fld) + '」，含 '
    + (all ? '任意字（*）' : kw.join(' / '))];
  if (x.material_type) facts.push('ERP材料分类：' + x.material_type);
  // ★ 2026-12-03（用户口径「材料的判定得跟派生融合」）：工序就在这条规则里，
  //   列表一行摘要让人看见——不再是判定规则页另一份改不动的副本。
  const _routes = (((x.process || {}).routes) || [])
    .map((g) => String((g && g.name) || '').trim()).filter(Boolean);
  if (_routes.length) facts.push('制程：' + _routes.join(' → '));
  else if (x.category_code) facts.push('分类：' + x.category_code + '（无加工制程）');
  if (x.generate === false) facts.push('命中也不派生');
  if (x.needs_leaf_only) facts.push('仅叶子件');
  const rows = (x.rows || []).filter((r) => r && (r.name || r.spec || r.unit));
  const FLAG = { '': '材料行', part: '部件行', purchase: '外购件' };
  const USE = { '': '自动', area: '面积', length: '长度', weight: '重量',
    part_qty: '按件', detail_qty: '原值' };
  const sub = '<table class="mat-sub"><thead><tr><th>#</th><th>材料</th><th>部件标识</th>'
    + '<th>ERP编号</th><th>用量计算</th></tr></thead><tbody>'
    + (rows.length ? rows : [{ name: '{material}' }]).map((r, i) => {
      const nm = String(r.name || '').trim();
      const show = (i === 0 && (!nm || nm === '{material}')) ? '图纸材质（{material}）' : (nm || '—');
      return '<tr><td>' + (i + 1) + '</td><td>' + esc(show) + '</td>'
        + '<td>' + esc(FLAG[r.part_flag || ''] || r.part_flag) + '</td>'
        + '<td' + (r.erp_code ? '' : ' class="dim"') + '>' + esc(r.erp_code || '自动匹配') + '</td>'
        + '<td>' + esc(USE[r.usage_mode || ''] || r.usage_mode) + '</td></tr>';
    }).join('') + '</tbody></table>';
  const off = x.enabled === false;
  const prioHtml = '<div class="rule-prio ' + prio.tone + '" title="优先级 '
    + esc(prio.detail || prio.value) + '；数字越小越先命中">'
    + (rank ? '<span class="rp-rank">#' + esc(rank) + '</span>' : '')
    + '<b>' + esc(prio.value) + '</b><span class="rp-unit">优先级</span></div>';
  return '<div class="rule-row' + (off ? ' off' : '') + '" data-id="' + esc(x.id) + '">'
    + '<input type="checkbox"' + (off ? '' : ' checked') + ' title="启用 / 停用">'
    + prioHtml
    + '<div class="rule-main"><div class="rule-title">' + esc(x.name || x.id)
    + '<code>' + esc(x.id) + '</code><span class="skill-tag">'
    + esc(off ? '已停用' : '启用中') + '</span></div>'
    + '<div class="rule-facts">' + facts.map((f) => '<span class="rule-fact">' + esc(f) + '</span>').join('') + '</div>'
    + sub
    + '</div><div class="rule-acts"><button type="button" class="btn rule-edit">编辑</button>'
    + '<button type="button" class="btn rule-del">删除</button></div></div>';
}

function ruleRowHTML(cat, x, rank) {
  // ★ 2026-12-03 晚（用户口径「设置得足够简单」）：材料派生走独立渲染 ——
  //   一行命中条件 + 一张材料子表，不再把工序/模板/货品类型全摊成 facts。
  if (cat === 'material_rules') return matRuleRowHTML(x, rank);
  const facts = [];
  const prio = rulePriorityInfo(x);
  // ★ 2026-11-25（用户实问「为啥前端没有形状预判规则和名称、材质规则」）：
  //   规则一直是同一份 craft_rules，但列表只显示「关键词」，看不出这条是按名称、
  //   按材质还是按规格在匹配。这里把规则的匹配依据原文标注出来，一眼能分清。
  const FIELD_LABEL = {
    name: '名称', material: '材质',
    name_or_material: '名称 / 材质',
    name_or_material_or_spec: '名称 / 材质 / 规格',
    category_code: 'ERP分类编码',
    category_code_or_name: 'ERP分类 / 名称',
    always: '全部行', always_leaf: '仅叶子行', shape: '几何形状'
  };
  const _byScope = x.match_by_scope || {};
  const _scopeMatch = (_byScope.process || _byScope.part_type || _byScope.material || x.match || {});
  const _fld = _scopeMatch.field || (x.match && x.match.field);
  if (_fld && FIELD_LABEL[_fld]) facts.push('匹配依据：' + FIELD_LABEL[_fld]);
  if (x.match_by && MATCH_BY_LABEL[x.match_by]) {
    facts.push('匹配依据：' + MATCH_BY_LABEL[x.match_by]);
  }
  if ((x.expert_ids || []).length) {
    facts.push('默认专家：' + x.expert_ids.map((id) => skillLabel(id)).join('、'));
  }
  if ((x.modes || []).length) facts.push('图纸类型：' + x.modes.join('、'));
  if (x.is_default) facts.push('兜底默认：未命中时使用');
  // 材料规则的关键词在顶层 match（独立表，不和工序共用一套条件）
  const kw = (x.match && x.match.keywords) || x.keywords
    || (x.condition && x.condition.keywords) || [];
  if (kw.length) {
    const _all = kw.length === 1 && String(kw[0]).trim() === '*';
    facts.push(_all ? '关键词：全部（*）' : '关键词：' + kw.join('、'));
  }
  /* 材料派生规则在上面的 matRuleRowHTML 里独立渲染（命中条件 + 材料子表）。 */
  // ★ 2026-12-03：制程拆成「1 投料 + N 加工」。事实按新模型两条写，
  //   加工制程按「制程 → 工序×次数」展示，一行一个制程。
  if (x.process && (x.process.feed_route || []).length) {
    facts.push('投料制程：' + String(x.process.feed_route));
  }
  if (x.process && (x.process.routes || []).length) {
    facts.push('加工制程：' + x.process.routes.map((g) => {
      const ps = (g.processes || []).map((p) => {
        const t = Math.max(1, Math.round(Number(p.times) || 1));
        return t > 1 ? (p.name + '×' + t) : p.name;
      });
      return String(g.name) + (ps.length ? '(' + ps.join('、') + ')' : '');
    }).join(' → '));
  }
  if (x.goods_type != null) {
    const _gt = Number(x.goods_type);
    facts.push((cat === 'erp_code_rules' ? '适用类型：' : '货品类型：')
      + (_gt === 0 ? '全部' : (GOODS_TYPE_LABEL[x.goods_type] || x.goods_type)));
  }
  if (cat === 'erp_code_rules') {
    const mf = erpRuleMasterFields(x);
    if (mf.length) {
      facts.push('字段对照：' + erpRuleMasterText(x) + '（与 ERP 主数据一致，编号唯一才匹配）');
    } else {
      const conds = erpRuleConditions(x);
      if (conds.length === 1) {
        facts.push('条件：' + erpConditionText(conds[0]));
      } else if (conds.length > 1) {
        facts.push('条件关系：' + (ERP_MATCH_LOGIC_LABEL[erpRuleLogic(x)] || erpRuleLogic(x)));
        conds.forEach((c, i) => facts.push('条件' + (i + 1) + '：' + erpConditionText(c)));
      }
      if (x.code) facts.push('ERP编号：' + x.code);
    }
  }
  if (x.category_name || x.category_code) {
    // ★ 2026-12-01（用户实报「判定规则的 ERP 类别没有了」）：规则名和类别名
    //   归一后经常同名，旧逻辑同名就省略「ERP类别」，看起来像没配分类。
    //   这里始终显示；规则名只是标题，ERP类别是实际落库的 sort_code 来源。
    facts.push('ERP类别：' + (x.category_name || x.category_code));
  } else if (x.goods_type != null && String(x.goods_type).trim() !== '') {
    // 规则本身没绑分类时也要显式说清楚，不能整条事实消失；
    // 这类规则保存后不会给 BOM 行补分类，需要在「编辑」里选类别。
    facts.push('ERP类别：未绑定');
  }
  if (x.bom_template_name || x.bom_template_code) facts.push('BOM模板：' + (x.bom_template_name || x.bom_template_code));
  if (x.usage_mode) {
    const um = ((rulesState.cache[cat] || {}).usage_modes || [])
      .find((m) => String(m.value == null ? '' : m.value) === String(x.usage_mode));
    facts.push('用量：' + (um ? um.label : x.usage_mode));
  }
  // 单范围只看左侧优先级块；多范围（材质/工序优先级不同）在事实里展开。
  if (prio.detail && prio.detail.indexOf('·') >= 0) facts.push('优先级：' + prio.detail);
  const desc = x.description || x.note || '';
  const off = x.enabled === false;
  const prioHtml = '<div class="rule-prio ' + prio.tone + '" title="优先级 '
    + esc(prio.detail || prio.value) + '；数字越小越先命中">'
    + (rank ? '<span class="rp-rank">#' + esc(rank) + '</span>' : '')
    + '<b>' + esc(prio.detail ? prio.value : '—') + '</b><span class="rp-unit">优先级</span></div>';
  return '<div class="rule-row' + (off ? ' off' : '') + '" data-id="' + esc(x.id) + '">'
    + '<input type="checkbox"' + (off ? '' : ' checked') + ' title="启用 / 停用">'
    + prioHtml
    + '<div class="rule-main"><div class="rule-title">' + esc(x.name || x.id) + '<code>' + esc(x.id) + '</code>'
    + '<span class="skill-tag">' + esc(off ? '已停用' : '启用中') + '</span></div>'
    + (desc ? '<div class="rule-desc">' + esc(desc) + '</div>' : '')
    + (facts.length ? '<div class="rule-facts">' + facts.map((f) => '<span class="rule-fact">' + esc(f) + '</span>').join('') + '</div>' : '')
    + '</div><div class="rule-acts"><button type="button" class="btn rule-edit">编辑</button>'
    + '<button type="button" class="btn rule-del">删除</button></div></div>';
}

async function toggleRule(cat, id, enabled, cb) {
  cb.disabled = true;
  try {
    await API.ruleUpdate(cat, id, { enabled: !!enabled });
    const row = rulesState.cache[cat] && (rulesState.cache[cat].rules || []).find((x) => x.id === id);
    if (row) row.enabled = !!enabled;
    toast(enabled ? '已启用「' + id + '」' : '已停用「' + id + '」');
  } catch (e) {
    cb.checked = !enabled;
    toast('保存失败：' + e.message);
  } finally {
    cb.disabled = false;
    await loadRuleCat(cat);
    refreshBomAfterRules();
  }
}

async function saveRuleParam(cat, key, btn) {
  const input = $('[data-k="' + key + '"]', $('#rulesList'));
  if (!input) return;
  let value;
  if (input.type === 'checkbox') {
    value = !!input.checked;
  } else {
    const raw = String(input.value).trim();
    if (!raw) { toast('参数不能为空'); return; }
    const num = Number(raw);
    value = Number.isFinite(num) && raw !== '' ? num : raw;
  }
  btn.disabled = true;
  try {
    await API.ruleUpdateParam(cat, key, value);
    toast('已保存：' + key + ' = ' + value);
    await loadRuleCat(cat);
    refreshBomAfterRules();
  } catch (e) {
    toast('保存失败：' + e.message);
  } finally {
    btn.disabled = false;
  }
}

async function deleteRule(cat, id, row) {
  // 两张表各删各的：material_rules 里删掉不影响同 id 的判定规则（它们已经互不引用）
  if (!window.confirm('删除规则「' + id + '」？\n删掉后解析/建 BOM 不再走这条。')) return;
  try {
    await API.ruleDelete(cat, id);
    toast('已删除 ' + id);
    await loadRuleCat(cat);
    refreshBomAfterRules();
  } catch (e) {
    toast('删除失败：' + e.message);
  }
}

/* ---- 规则新增 / 编辑弹窗 ---- */
function ruleCategoryOptions(goodsType, keepCode, excludeMaterial) {
  const gt = String(goodsType == null ? '' : goodsType);
  const rows = rulesState.refs.categories || [];
  // ★ 2026-12-03（用户口径「判定规则不能设置材料的规则」）：材料分类编号是纯数字，
  //   部件/产品分类是字母开头（TY01/BCP01/CP001）。判定规则页只给部件/产品分类。
  const filtered = (gt ? rows.filter((c) => String(c.goods_type) === gt) : rows)
    .filter((c) => !(excludeMaterial && /^\d+$/.test(String(c.sort_code || '').trim())));
  const out = filtered.map((c) => [c.sort_code, c.name]);
  // ★ 2026-12-03：材料判定整批改判部件后，老规则绑的还是材料类目 —— 下拉里必须有它，
  //   否则 <select> 落回空值，存一次就把分类编号悄悄写没了（后端也放行沿用旧分类）。
  const keep = String(keepCode || '').trim();
  if (keep && !out.some((o) => String(o[0]) === keep)) {
    const hit = rows.find((c) => String(c.sort_code) === keep);
    out.unshift([keep, (hit ? String(hit.name) : keep) + '（历史值）']);
  }
  return out;
}

function rulePriority(x) {
  const r = x || {};
  if (r.priority != null && r.priority !== '') return String(r.priority);
  const pb = r.priority_by_scope || {};
  const vals = ['material', 'process', 'type']
    .map((k) => pb[k]).filter((v) => v != null).map((v) => Number(v)).filter(Number.isFinite);
  return vals.length ? String(Math.min.apply(null, vals)) : '';
}

/* 规则列表展示用：多范围规则显示最小优先级（最高优先），并保留每个范围的数值。 */
function rulePriorityInfo(x) {
  const r = x || {};
  const pb = (r.priority_by_scope && typeof r.priority_by_scope === 'object') ? r.priority_by_scope : {};
  const scopeLabel = { part_type: '分类', process: '工序', material: '材质', type: '类型' };
  const items = [];
  Object.keys(pb).forEach((k) => {
    const n = Number(pb[k]);
    if (Number.isFinite(n)) items.push({ scope: scopeLabel[k] || k, value: n });
  });
  if (!items.length && r.priority != null && r.priority !== '') {
    const n = Number(r.priority);
    if (Number.isFinite(n)) items.push({ scope: '', value: n });
  }
  const value = items.length ? Math.min.apply(null, items.map((it) => it.value)) : 999;
  const detail = items.map((it) => (it.scope ? it.scope + ' ' + it.value : String(it.value))).join(' · ');
  const tone = value <= 10 ? 'hot' : (value <= 30 ? 'high' : (value <= 60 ? 'mid' : 'low'));
  return { value, detail, tone };
}

function ruleTemplateOptions(current) {
  const rows = (rulesState.refs.templates || []).map((t) => [String(t.fbomtempcode || '').trim(), String(t.fbomtempname || t.fbomtempcode || '').trim()])
    .filter((x) => x[0]);
  const cur = String(current || '').trim();
  if (cur && !rows.some((x) => x[0] === cur)) rows.unshift([cur, cur]);
  return [['', '请选择 BOM 模板']].concat(rows);
}

// ★ 2026-11-25（用户口径「工序要能多选」）：工序是多选下拉——
//   同一部件可走多道工序，选项来自工序明细表（工序库 + 工艺路线明细），
//   已选项（含历史值）都要回填，不再只取第一条。
// ★ 2026-12-03（用户实报「选择孔位没帮我过滤孔位下的工序」）：候选按所在行选中的
//   加工制程过滤 —— 类别取后端 items[].categories（routing_detail 全量类别，一道工序
//   可归多个制程），process_routes 补别名；没选制程时给全量，行为与旧版一致。
//   主数据里没归制程的工序排在末尾并标「未归制程」：它们不属于别的制程，不能因为
//   选了制程就彻底选不到（否则这批工序永远进不了规则）。
function ruleProcessOptionsMulti(selected, route) {
  const cat = String(route || '').trim();
  const pmap = rulesState.refs.processRoutes || {};
  const seen = new Set();
  const hit = [];
  const free = [];
  (rulesState.refs.procs || []).forEach((x) => {
    const nm = String(x.name || '').trim();
    if (!nm || seen.has(nm)) return;
    const cats = (Array.isArray(x.categories) ? x.categories : []).map((c) => String(c || '').trim());
    const single = String(x.category || '').trim();
    if (single && cats.indexOf(single) < 0) cats.push(single);
    const alias = String(pmap[nm] || '').trim();
    if (alias && cats.indexOf(alias) < 0) cats.push(alias);
    if (cat && cats.length && cats.indexOf(cat) < 0) return;
    seen.add(nm);
    if (!cat) hit.push([nm, single ? (nm + '（' + single + '）') : nm]);
    else if (cats.length) hit.push([nm, nm]);
    else free.push([nm, nm + '（未归制程）', 1]);
  });
  const out = hit.concat(free);
  (selected || []).forEach((c) => {
    const v = String(c || '').trim();
    if (v && !seen.has(v)) { seen.add(v); out.push([v, v + (cat ? '（其他制程）' : '（历史值）')]); }
  });
  return out;
}

// 2026-11-30（用户口径「我说的是工序对应的制程」）：制程不是独立可选项；
// 只按所选工序从后端 process_routes（routing_detail.process_category）自动映射。
function ruleProcessRouteCategories(procs, fallback) {
  const map = rulesState.refs.processRoutes || {};
  const pool = rulesState.refs.procs || [];
  // ★ 2026-11-30（用户实报「判定规则里的制程名称对不上」）：规则里已经保存的
  //   route_categories 是人工选的主制程，必须优先显示；只有从未保存过时才按工序派生。
  //   否则「工序=开料/封边/排钻」会把已选的「机加工制程」覆盖成「开料」。
  const saved = (fallback || []).map((x) => String(x || '').trim()).filter(Boolean);
  if (saved.length) return saved;
  const out = [];
  (procs || []).forEach((name) => {
    const n = String(name || '').trim();
    if (!n) return;
    let cat = String(map[n] || '').trim();
    if (!cat) {
      const item = pool.find((x) => String((x && x.name) || '') === n);
      cat = String((item && item.category) || '').trim();
    }
    if (cat && out.indexOf(cat) < 0) out.push(cat);
  });
  return out;
}

function ruleRouteOptions(selected) {
  const out = [];
  const seen = new Set();
  (rulesState.refs.routes || []).forEach((x) => {
    const v = String((x && x.name) || x || '').trim();
    if (v && !seen.has(v)) { seen.add(v); out.push([v, v]); }
  });
  (selected || []).forEach((c) => {
    const v = String(c || '').trim();
    if (v && !seen.has(v)) { seen.add(v); out.push([v, v + '（历史值）']); }
  });
  return out;
}

/* 规则 → 加工制程子表数据：[{name, processes:[{name,times}]}]。
   新结构直接读 process.routes；旧结构（工序数组 + 单个制程）在这里归成同一形状，
   弹窗和保存都只认这一种，避免「工序字段 / 制程字段」两份数据互相覆盖。 */
function ruleRouteGroups(r, procs, times, routes) {
  const p = (r && r.process) || {};
  const rows = (p.routes || []).filter((g) => g && String(g.name || '').trim());
  if (rows.length) {
    return rows.map((g) => ({
      name: String(g.name || '').trim(),
      processes: (g.processes || []).map((x) => ({
        name: String((x && x.name) || x || '').trim(),
        times: Math.max(1, Math.round(Number((x && x.times) || 1)))
      })).filter((x) => x.name)
    }));
  }
  const list = (procs || []).map((n) => ({
    name: n, times: Math.max(1, Math.round(Number((times || {})[n]) || 1))
  }));
  if (!list.length) return [{ name: (routes && routes[0]) || '', processes: [] }];
  return [{ name: (routes && routes[0]) || '', processes: list }];
}

/* ★ 2026-12-03（用户口径「加工制程里还少了单价」）：单价取后端下发的全厂价目表
   （/api/rules/craft_rules 的 prices，与 BOM 加工费、BOR 台账同一张表）。
   前端只负责显示与回传，不在页面里算价。 */
function procPriceMap() {
  return (rulesState.refs && rulesState.refs.prices) || {};
}

function procPriceOf(name) {
  const v = procPriceMap()[String(name || '')];
  return v == null ? '' : String(v);
}

function rulePriceOf(box, name) {
  if (!box) return procPriceOf(name);
  if (!box._prices) box._prices = {};
  const k = String(name || '');
  return box._prices[k] != null ? String(box._prices[k]) : procPriceOf(k);
}

function rulePriceSync(box) {
  if (!box) return {};
  if (!box._prices) box._prices = {};
  $$('.rs-pick-price', box).forEach((inp) => {
    const v = String(inp.getAttribute('data-v') || '').trim();
    if (!v) return;
    const raw = String(inp.value || '').trim();
    if (raw === '') return;
    box._prices[v] = Math.max(0, Number(raw) || 0);
  });
  return box._prices;
}

/* 工序改价：唯一写入口还是 /api/process/price（写 full 价目表 + 清建树缓存），
   规则页不另开一条写路径，否则同一道工序两个价。 */
async function pushProcPrices(pairs) {
  const list = (pairs || []).filter((p) => p && p.name
    && Number.isFinite(Number(p.price))
    && Math.abs(Number(p.price) - Number(procPriceOf(p.name) || 0)) > 1e-9);
  if (!list.length) return true;
  try {
    const res = await request('/api/process/price', {
      method: 'POST',
      body: { prices: list.map((p) => ({ name: p.name, price: Number(p.price) })) }
    });
    if (!res || res.ok === false) {
      toast('工序单价写入失败：' + ((res && res.message) || '未知错误'));
      return false;
    }
    const map = procPriceMap();
    list.forEach((p) => { map[p.name] = Number(p.price); });
    toast('工序单价已写入价目表（全厂通用）：' + list.length + ' 道');
    return true;
  } catch (e) {
    toast('工序单价写入失败：' + (e.message || e));
    return false;
  }
}

/* 工序勾选控件（.rs-multi-wrap）的唯一渲染口：已选 chip + 次数框 + 搜索 + 勾选列表。
   加工制程子表的每一行都用它，initRulePickList 按 pbound 幂等绑定，加行不用重写事件。 */
function ruleProcOptsHTML(options, picked) {
  const on = picked || [];
  return (options || []).map((o) => '<label class="rs-opt"' + (o[2] ? ' data-free="1" style="display:none"' : '')
    + '><input type="checkbox" value="' + esc(o[0]) + '"'
    + (on.indexOf(o[0]) >= 0 ? ' checked' : '') + '><span>' + esc(o[1]) + '</span></label>').join('');
}

function ruleMultiHTML(picked, times, options, placeholder) {
  picked = picked || [];
  return '<div class="rs-multi-wrap pr-multi" data-f="route_procs"'
    + ' data-times="' + esc(encodeURIComponent(JSON.stringify(times || {}))) + '"'
    + ' data-order="' + esc(encodeURIComponent(JSON.stringify(picked))) + '">'
    + '<div class="rs-multi-picked is-empty">'
    + (placeholder || '未选工序：勾选下方列表即加入，取消勾选即移除') + '</div>'
    // 工序列表默认折叠（一行一个加工制程，三条展开会把弹窗撑到一屏外）；
    // 还没选工序的新行直接展开，省一次点击
    + '<details class="pr-pick"' + (picked.length ? '' : ' open') + '>'
    + '<summary>选择工序<span class="rs-multi-count"></span></summary>'
    + '<input type="text" class="rs-multi-search" placeholder="搜索工序名（未归制程的也能搜到）">'
    + '<div class="rs-multi-list">'
    + ruleProcOptsHTML(options, picked) + '</div></details></div>';
}

function procRouteRowHTML(g) {
  const name = String((g && g.name) || '');
  const ps = ((g && g.processes) || []).map((x) => String((x && x.name) || x || '').trim())
    .filter(Boolean);
  const times = {};
  ((g && g.processes) || []).forEach((x) => {
    const t = Math.max(1, Math.round(Number((x && x.times) || 1)));
    if (t > 1) times[String((x && x.name) || '')] = t;
  });
  const opts = [['', '— 选制程 —']].concat(ruleRouteOptions([name]))
    .map((o) => '<option value="' + esc(o[0]) + '"' + (o[0] === name ? ' selected' : '') + '>'
      + esc(o[1]) + '</option>').join('');
  return '<div class="pr-row">'
    + '<select class="pr-route">' + opts + '</select>'
    + ruleMultiHTML(ps, times, ruleProcessOptionsMulti(ps, name))
    + '<button type="button" class="btn pr-del" title="删除这个加工制程">✕</button></div>';
}

/* ★ 2026-12-03（用户实报「选择孔位没帮我过滤孔位下的工序」）：换制程即重算候选。
   已勾工序原样保留（不在新制程里的补「（其他制程）」条目，可自行取消），
   搜索框清空，避免旧关键词把新列表全过滤没了。 */
function refreshRouteProcOpts(row) {
  const box = row && $('.rs-multi-wrap', row);
  const list = box && $('.rs-multi-list', box);
  if (!list) return;
  const route = String((($('.pr-route', row) || {}).value) || '').trim();
  const picked = ruleOrderedPicked(box);
  list.innerHTML = ruleProcOptsHTML(ruleProcessOptionsMulti(picked, route), picked);
  const search = $('.rs-multi-search', box);
  if (search) search.value = '';
  list.dispatchEvent(new Event('change'));       // 交给 initRulePickList 的 sync 重算 chip / 计数
}

function initProcRoutes(form) {
  const box = $('.pr-rows', form || $('#ruleForm'));
  if (!box) return;
  const host = form || $('#ruleForm');
  // ★ 2026-12-03（用户口径「加投料制程同时插入到加工制程」）：选了投料制程，
  //   加工制程子表里就自动补一行同名制程（已存在不重复加），用户只需要勾工序。
  const feed = $('[data-field="feed_route"] select', host);
  if (feed && !feed.dataset.prbound) {
    feed.dataset.prbound = '1';
    feed.addEventListener('change', () => {
      const nm = String(feed.value || '').trim();
      if (!nm) return;
      const has = $$('.pr-row .pr-route', box).some((s) => String(s.value || '').trim() === nm);
      if (has) return;
      box.insertAdjacentHTML('beforeend', procRouteRowHTML({ name: nm, processes: [] }));
      const row = box.lastElementChild;
      initRulePickList(row);
    });
  }
  // ★ 2026-12-03（用户实报「删除加工制程和添加加工制程都操作不了」）：
  //   原来是 `host.onclick = ...`，只要同表单里还有别的委托（材料行增删等）后绑定，
  //   这里就被整个覆盖，pr-add / pr-del 全失效。改成 addEventListener + 标记去重，
  //   谁也不覆盖谁；同一个 host 重复初始化也只绑一次。
  if (!host.dataset.prclick) {
    host.dataset.prclick = '1';
    host.addEventListener('click', (e) => {
      if (e.target.closest('.pr-add')) {
        box.insertAdjacentHTML('beforeend', procRouteRowHTML({ name: '', processes: [] }));
        const row = box.lastElementChild;
        initRulePickList(row);
        const sel = row && $('.pr-route', row);
        if (sel) sel.focus();
        return;
      }
      if (e.target.closest('.pr-del')) {
        const row = e.target.closest('.pr-row');
        if (row) row.remove();
      }
    });
  }
  if (!box.dataset.rbound) {
    box.dataset.rbound = '1';
    box.addEventListener('change', (e) => {
      const sel = e.target.closest && e.target.closest('.pr-route');
      if (!sel) return;
      refreshRouteProcOpts(sel.closest('.pr-row'));
    });
  }
}

// ★ 2026-11-25（用户口径「勾选来就行了，取消勾选就取消掉」）：工序改成勾选列表——
//   勾上即加入、取消勾即移除，已选区可以逐个点 × 删（不用 Ctrl、不会点不掉）。
//   选项来自工序明细表（工序库 + 工艺路线明细），历史值全部回填。
// ★ 2026-11-26（用户口径「判定规则加个工序次数，交互简单点」）：
//   次数存在 process.times = {工序名: 次数}；1 次不落库，规则文件保持干净。
//   控件就在已选 chip 里：名称 [次数框] ×，勾上/取消勾选即增删。
function ruleTimesOf(box) {
  if (!box) return {};
  if (!box._times) {
    let raw = {};
    try {
      raw = JSON.parse(decodeURIComponent(String(box.dataset.times || '')) || '{}') || {};
    } catch (e) { raw = {}; }
    box._times = raw && typeof raw === 'object' ? raw : {};
  }
  return box._times;
}

function ruleTimesSync(box) {
  const times = ruleTimesOf(box);
  $$('.rs-pick-times', box).forEach((inp) => {
    const v = String(inp.getAttribute('data-v') || '').trim();
    if (!v) return;
    times[v] = Math.max(1, Math.min(99, Math.round(Number(inp.value) || 1)));
  });
  return times;
}

// ★ 2026-11-26：已选工序的输出顺序 = 「原顺序优先，新勾的追加末尾」。
//   勾选框在列表里按工序库顺序排，直接按 DOM 取会把工艺顺序打乱
//   （开料→封边→排钻 变成 封边→开料→排钻），BOM 行顺序也就跟着乱。
function ruleOrderedPicked(box) {
  if (!box) return [];
  const list = $('.rs-multi-list', box);
  const dom = $$('input[type=checkbox]:checked', list)
    .map((cb) => String(cb.value || '').trim()).filter(Boolean);
  const keep = (box._order && box._order.length) ? box._order : [];
  const out = [];
  keep.forEach((v) => { if (dom.indexOf(v) >= 0 && out.indexOf(v) < 0) out.push(v); });
  dom.forEach((v) => { if (out.indexOf(v) < 0) out.push(v); });
  return out;
}

function initRulePickList(root) {
  const rootEl = typeof root === 'string' ? $(root) : root;
  if (!rootEl) return;
  $$('.rs-multi-wrap[data-f]', rootEl).forEach((box) => {
    if (box.dataset.pbound) return;
    box.dataset.pbound = '1';
    if (!box._order) {
      let keep = [];
      try {
        keep = JSON.parse(decodeURIComponent(String(box.dataset.order || '[]'))) || [];
      } catch (e) { keep = []; }
      box._order = Array.isArray(keep) ? keep.map((z) => String(z || '').trim()).filter(Boolean) : [];
    }
    const list = $('.rs-multi-list', box);
    const picked = $('.rs-multi-picked', box);
    const count = $('.rs-multi-count', box);
    const search = $('.rs-multi-search', box);
    const vals = () => $$('input[type=checkbox]', list).map((cb) => String(cb.value || '').trim());
    const sync = () => {
      ruleTimesSync(box);
      rulePriceSync(box);
      const times = ruleTimesOf(box);
      const on = ruleOrderedPicked(box);
      if (picked) {
        picked.classList.toggle('is-empty', !on.length);
        picked.innerHTML = on.length
          ? on.map((v) => '<span class="rs-pick-chip">' + esc(v)
            + '<input type="number" class="rs-pick-times" data-v="' + esc(v)
            + '" min="1" max="99" step="1" value="' + esc(String(times[v] || 1))
            + '" title="这道工序做几次（1~99），1 次不影响加工费">'
            + '<i class="rs-pick-unit">次</i>'
            + '<input type="number" class="rs-pick-price" data-v="' + esc(v)
            + '" min="0" step="0.01" value="' + esc(rulePriceOf(box, v))
            + '" placeholder="单价" title="这道工序的加工单价（元/次），写的是全厂价目表，BOM 加工费与 BOR 台账同一口价">'
            + '<i class="rs-pick-unit">元</i>'
            + '<button type="button" class="rs-pick-del" data-v="' + esc(v) + '" title="移除">×</button></span>').join('')
          : '未选工序：勾选下方列表即加入；后面的两个框依次是「做几次」「单价（元/次）」';
      }
      if (count) count.textContent = on.length ? ('已选 ' + on.length + ' 道工序') : '';
    };
    if (list) list.addEventListener('change', sync);
    if (picked) {
      picked.addEventListener('input', (e) => {
        const el = e.target;
        if (!el || !el.classList) return;
        if (el.classList.contains('rs-pick-times')) ruleTimesSync(box);
        if (el.classList.contains('rs-pick-price')) rulePriceSync(box);
      });
      // 单价失焦/回车即落价目表（同一写入口），不用等整条规则保存
      picked.addEventListener('change', (e) => {
        const el = e.target;
        if (!el || !el.classList || !el.classList.contains('rs-pick-price')) return;
        const v = String(el.getAttribute('data-v') || '').trim();
        const raw = String(el.value || '').trim();
        if (!v || raw === '') return;
        pushProcPrices([{ name: v, price: Math.max(0, Number(raw) || 0) }]);
      });
      picked.addEventListener('click', (e) => {
        const btn = e.target.closest && e.target.closest('.rs-pick-del');
        if (!btn) return;
        const v = btn.getAttribute('data-v');
        const cb = $$('input[type=checkbox]', list).find((x) => String(x.value || '').trim() === v);
        if (cb) { cb.checked = false; sync(); }
      });
    }
    if (search) {
      search.addEventListener('input', () => {
        const q = String(search.value || '').trim().toLowerCase();
        $$('.rs-opt', list).forEach((row) => {
          // ★ 2026-12-03（用户实报「选择孔位没帮我过滤孔位下的工序」）：没搜索时只列
          //   本制程的工序；主数据里没归制程的工序默认藏起来，输关键词才连同一起搜。
          const free = row.dataset.free === '1';
          const textHit = !q || String(row.textContent || '').toLowerCase().indexOf(q) >= 0;
          const hit = q ? textHit : !free;
          // ★ 2026-11-25（用户实报「下拉搜索的不生效」）：`.rs-opt` 是 display:flex，
          //   `row.hidden = true` 只加 [hidden] 属性，被作者样式的 display 顶掉 → 搜了没反应。
          //   直接改 display，同时保留 hidden 属性做语义/兜底。
          row.hidden = !hit;
          row.style.display = hit ? '' : 'none';
        });
      });
    }
    sync();
  });
}

function ruleFields(cat, x) {
  const r = x || {};
  const rawKw = ((r.match && r.match.keywords) || r.keywords || (r.condition && r.condition.keywords) || []).join('，');
  // 纯分类编号规则的关键词固定=编号；材料分类兜底规则（category_code_or_name）
  // 关键词是真实材料名（刨花板/密度板…），必须可编辑。
  const catBound = String((r.match && r.match.field) || '') === 'category_code';
  const kw = catBound ? String(r.category_code || rawKw || '').trim() : rawKw;
  const fields = [
    { f: 'name', label: '名称', type: 'text', value: r.name || '', wide: true }
  ];
  if (cat === 'skill_match_rules') {
    const by = r.is_default ? 'default' : (r.match_by || 'filename');
    fields.push({ f: 'match_by', label: '匹配依据', type: 'select', value: by,
      options: [['filename', '文件名'], ['mode', '图纸类型'], ['content', '图纸内容'], ['default', '兜底默认']],
      tip: '文件名 / 图纸类型优先命中；都没命中才走兜底默认' });
    fields.push({ f: 'keywords', label: '关键词', type: 'text',
      value: (r.keywords || []).join('，'),
      tip: '文件名或图纸内容命中任一关键词即算；用逗号分隔，* 表示全部' });
    fields.push({ f: 'modes', label: '图纸类型', type: 'checks',
      value: (r.modes || []).map(String),
      options: [['cad', 'CAD 图纸（DWG / DXF / 矢量 PDF）'], ['vlm', 'VLM 视觉大模型'],
        ['img', '图片 / 扫描件'], ['genbom', '效果图推测 BOM']],
      tip: '匹配依据为「图纸类型」时生效，可多选' });
    const experts = (rulesState.refs.experts || []).map((x) => [
      String(x.id), ((x.avatar ? x.avatar + ' ' : '') + (x.name || x.id)).trim()]);
    fields.push({ f: 'expert_ids', label: '默认专家', type: 'checks',
      value: (r.expert_ids || []).map(String), options: experts,
      tip: '命中后先用这些专家；强制搭配（如沙发→软体/板式/五金）由后端自动补齐' });
    fields.push({ f: 'priority', label: '优先级', type: 'text',
      value: r.priority == null ? '' : String(r.priority), tip: '数字越小越先命中；第一条命中即停' });
    fields.push({ f: 'description', label: '说明', type: 'text', value: r.description || '',
      tip: '写清这条规则什么时候用，便于以后审计' });
    fields.push({ f: 'is_default', label: '兜底默认', type: 'check',
      value: r.is_default ? '1' : '', tip: '所有普通规则都没命中时使用；通常只保留一条' });
    fields.push({ f: 'enabled', label: '启用', type: 'check', value: r.enabled === false ? '' : '1' });
    return fields;
  }
  if (cat === 'erp_code_rules') {
    const _gt = r.goods_type == null ? '0' : String(r.goods_type);
    const _conds = erpRuleConditions(r);
    const _mf = erpRuleMasterFields(r);
    const _mode = _mf.length ? 'master' : 'conditions';
    fields.push({ f: 'goods_type', label: '适用类型', type: 'select', value: _gt,
      options: [['0', '全部类型'], ['1', '产品'], ['2', '材料'], ['3', '部件']],
      tip: '产品/部件/材料共用一个规则表；选「全部类型」时三类都生效' });
    fields.push({ f: 'match_mode', label: '匹配方式', type: 'select', value: _mode,
      options: [['conditions', '按关键词条件'], ['master', '按 ERP 主数据字段对照']],
      tip: '字段对照：图纸的「图号 / 名称 / 厚度 / 颜色…」与 ERP 主数据一致时，直接带出唯一编号；勾哪几项就只用哪几项，不自动加名称' });
    fields.push({ f: 'master_fields', label: '对照字段', type: 'checks',
      value: _mf.length ? _mf : ['name'],
      options: [['name', '名称'], ['drawing_no', '图号'],
        ['thickness', '厚度'], ['color', '颜色'], ['spec', '规格'],
        ['length', '长度'], ['width', '宽度']],
      tip: '勾哪几项就只用哪几项，不再强制加名称。图号走 ERP 图号主档（drawing_spec）唯一命中后，再用其余字段对货品档取编号；任一项为空或图号一对多都不算命中' });
    fields.push({ f: 'match_logic', label: '条件关系', type: 'select', value: erpRuleLogic(r),
      options: [['all', '全部满足（AND）'], ['any', '满足任一（OR）']],
      tip: '关键词条件怎么组合；单条件时这项不影响结果' });
    fields.push({ f: 'conditions', label: '关键词条件', type: 'erp_conditions',
      value: _conds.length ? _conds : [{ match_field: 'name', match_type: 'exact', patterns: [] }],
      tip: '每行一条条件；同一行多个关键词用逗号分隔，命中任意一个就算这条满足' });
    fields.push({ f: 'code', label: 'ERP编号', type: 'erp_code', value: r.code || '',
      tip: '从本地主数据弹窗选；选不到时可手工兜底。解析阶段不校验、不请求 ERP' });
    fields.push({ f: 'priority', label: '优先级', type: 'text',
      value: r.priority == null ? '100' : String(r.priority),
      tip: '数字越小越先命中；同一行第一条命中即停' });
    fields.push({ f: 'note', label: '说明', type: 'text', value: r.note || '',
      tip: '写清为什么加这条，便于以后核对' });
    fields.push({ f: 'enabled', label: '启用', type: 'check', value: r.enabled === false ? '' : '1' });
    return fields;
  }
  /* ★ 2026-12-03（用户口径「派生材料应该是个子表格」）：
     一条材料规则 = 命中条件 + 一张材料明细子表（基材 + 1..N 条附加行）。
     工序、ERP 分类、BOM 模板在「判定规则」页，这里一个都不出现。 */
  if (cat === 'material_rules') {
    /* ★ 2026-12-03 晚（用户实问「关键词是图纸里的字还是部件的材质」）：
       匹配依据挪到关键词**前面**，选项文案直说取的是图纸哪一段字，
       不再让人猜「材质」到底是图上的材质栏还是物料库里的分类。 */
    /* ★ 2026-12-04（用户口径「新增还是不够直观，分析下该如何分类合理」）：
       一条派生材料规则只回答三件事，弹窗按这三件事分块显示：
         ① 匹配哪一行 —— 取图纸哪段字 + 关键词
         ② 派生出哪些行 —— 材料明细子表（基材 + 附加料）
         ③ 落到哪里去 —— 投料制程 / ERP 材料分类
       优先级、启用这类调参收进「其它」，不占主视线。 */
    const FIELD_OPTS = [['name', '部件名称（图纸上的件名）'],
      ['material', '部件材质（图纸材质栏的字）'],
      ['name_or_material', '名称或材质（命中任一段）'],
      ['name_or_material_or_spec', '名称 / 材质 / 规格任一']];
    const field = String((r.match && r.match.field) || 'name_or_material_or_spec');
    const G1 = '① 匹配哪一行';
    const G2 = '② 派生出哪些行';
    const G3 = '③ 落到哪里去';
    const G4 = '其它';
    fields.push({ f: 'match_field', group: G1,
      groupHint: '从图纸这一行的原文里取哪一段来对关键词；不是物料库里的名字',
      label: '看图纸哪一段字', type: 'select',
      value: FIELD_OPTS.some((o) => o[0] === field) ? field : 'name_or_material_or_spec',
      options: FIELD_OPTS,
      tip: '想「按部件名称派生材料」就选部件名称；拿不准用「名称 / 材质 / 规格任一」' });
    fields.push({ f: 'keywords', group: G1, label: '命中关键词', type: 'text',
      value: ((r.match && r.match.keywords) || []).join('，'),
      tip: '逗号分隔，命中任一即算（第一条命中的规则生效）；写 * = 全部命中' });
    fields.push({ f: 'rows', group: G2,
      groupHint: '第一行是基材，第 2 行起是面料 / 海绵 / 封边条这类附加料',
      label: '派生成哪些行', type: 'mat_rows', wide: true,
      value: r.rows || [],
      tip: '基材名称留空或写 {material} = 用图纸材质，写死文字 = 固定材料名。'
        + '「部件标识」决定这一行落成材料 / 部件 / 外购，「ERP编号」留空=按主数据自动匹配，'
        + '「用量计算」留空=按物料库单位自动算' });
    /* ★ 2026-12-04（用户口径「派生材料规则里面都不应该有工序，只能投料制程」）：
       工序一律归「判定规则」页（craft_rules），派生出来的材料行在 BOM 里只有投料点。 */
    fields.push({ f: 'generate', group: G2, label: '启用派生', type: 'check',
      value: r.generate === false ? '' : '1',
      tip: '取消勾选 = 命中也不派生（外购件、软包衬板靠这个关掉）' });
    fields.push({ f: 'needs_leaf_only', group: G2, label: '仅叶子件', type: 'check',
      value: r.needs_leaf_only ? '1' : '',
      tip: '勾上 = 只有下面没有子件的行才派生，装配节点不重复派料' });
    fields.push({ f: 'feed_route', group: G3,
      groupHint: '这颗料最终挂在父阶的哪道加工制程上',
      label: '默认投料制程（父阶）', type: 'select',
      value: String((r.process && r.process.feed_route) || ''),
      options: [['', '— 不设置 —']].concat(ruleRouteOptions(
        [String((r.process && r.process.feed_route) || '')])),
      tip: '只作默认值：材料行本身不加工序，实际选择在 BOM 树的「投料制程」列' });
    fields.push({ f: 'material_type', group: G3, label: 'ERP材料分类', type: 'select',
      value: r.material_type || '',
      options: [['', '不分类']].concat((rulesState.refs.categories || [])
        .filter((c) => String(c.goods_type) === '2')
        .map((c) => [String(c.name || ''), String(c.name || '')])),
      tip: '只做分类标记，不影响材料名与单价' });
    fields.push({ f: 'priority', group: G4, label: '优先级', type: 'text',
      value: r.priority == null ? '100' : String(r.priority),
      tip: '数字越小越先命中；一条件只吃第一条命中的规则' });
    fields.push({ f: 'enabled', group: G4, label: '启用', type: 'check',
      value: r.enabled === false ? '' : '1' });
    return fields;
  }
  // ★ 2026-11-25（用户口径「ID 得自动生成」）：弹窗里不放 ID 输入框 ——
  //   新增留空由后端发号，编辑沿用原 id（显示在弹窗标题上，不作为可编辑字段）。
  if (cat === 'craft_rules') {
    const gt = r.goods_type != null ? String(r.goods_type) : '';
    // ★ 2026-11-25（用户口径「部件类型和分类是一个意思，没必要重复写代码」）：
    //   弹窗不再有独立的「部件类型」输入框 —— 它就是分类名，选分类即得；
    //   保存时同时写 category_code（编号）与 part_type（名称），后端字段不变。
    const procs = ((r.process && r.process.standard_processes) || [])
      .map((z) => (z && typeof z === 'object' ? String(z.name || '') : String(z || '')).trim())
      .filter(Boolean);
    const procTimesRaw = (r.process && r.process.times) || {};
    const savedRoutes = ((r.process && r.process.route_categories) || [])
      .map((z) => String(z || '').trim()).filter(Boolean);
    const routes = ruleProcessRouteCategories(procs, savedRoutes);
    /* ★ 2026-12-04（用户口径「新增还是不够直观，分析下该如何分类合理」）：
       一条判定规则只回答三件事，弹窗按三件事分块，不再十几个字段平铺：
         ① 匹配哪个件 —— 取图纸哪段字 + 关键词
         ② 判成什么   —— 货品类型 / ERP类别 / BOM模板
         ③ 走哪些工序 —— 加工制程 / 投料制程 / 用量计算 / 外购
       优先级、启用收进「其它」。
       另外补上「看图纸哪一段字」：后端 `_TEXT_FIELDS` 一直支持 match.field，
       但表单从来没给过选择器，新建规则一律落 name，页面上看不出按哪段字匹配。 */
    const MST_FIELD_OPTS = [
      ['name_or_material_or_spec', '名称 / 材质 / 规格任一'],
      ['name', '部件名称（件名）'],
      ['material', '部件材质（材质栏）'],
      ['spec', '规格'],
      ['part_type', '部件类型'],
      ['drawing_no', '图号']];
    const _mfCur = String((r.match && r.match.field) || '');
    const G1 = '① 匹配哪个件';
    const G2 = '② 判成什么';
    const G3 = '③ 走哪些工序';
    const G4 = '其它';
    fields.push({ f: 'match_field', group: G1,
      groupHint: '从图纸这一行的原文里取哪一段来对关键词',
      label: '看图纸哪一段字', type: 'select',
      value: MST_FIELD_OPTS.some((o) => o[0] === _mfCur) ? _mfCur : 'name_or_material_or_spec',
      options: MST_FIELD_OPTS,
      tip: '判定「这是什么件」用的原文段落。选中 ERP 分类后关键词会被分类编号接管，与这里无关' });
    fields.push({ f: 'keywords', group: G1, label: '关键词', type: 'text', value: kw,
      readonly: catBound,
      tip: catBound ? '该规则按 ERP 分类编号精确匹配，关键词固定等于分类编号'
        : '用逗号分隔；命中所选段落里任一个词即算' });
    fields.push({ f: 'goods_type', group: G2,
      groupHint: '命中后这一行算产品还是部件，落在哪个 ERP 分类',
      label: '货品类型', type: 'select', value: gt,
      options: [['', '不参与分类'], ['1', '产品'], ['3', '部件']],
      tip: '材料的判定不在这一页：材料的件名/材质/派生行/工序都在「派生材料规则」' });
    fields.push({ f: 'category_code', group: G2, label: 'ERP类别', type: 'select', value: r.category_code || '',
      options: [['', '不绑定分类']].concat(ruleCategoryOptions(gt, r.category_code, true)),
      tip: '只填这一处：选中分类即回填分类编号与名称（材料分类请到派生材料规则）' });
    fields.push({ f: 'bom_template_code', group: G2, label: 'BOM模板', type: 'select', value: r.bom_template_code || '',
      options: ruleTemplateOptions(r.bom_template_code || ''), tip: '只存模板编号，名称由 BOM 模板接口回填' });
    /* ★ 2026-12-03（用户口径「制程拆成投料制程 + 多个加工制程，加工制程挂 n 道工序」）：
       加工制程 = 这个件自己要做哪些工序（BOR 树按它展开）；
       投料制程 = 它的子件在哪道制程被投入（BOM 结构只显示它）。
       工序只存在于加工制程行里，不再单独挂一条「工序」字段，避免两份数据互相打架。
       顺序上先定加工制程，再定投料制程 —— 反过来的话没人知道能投到哪道。 */
    fields.push({ f: 'routes', group: G3,
      groupHint: '这个件自己做哪些工序；子件投料点由下一项决定',
      label: '加工制程', type: 'proc_routes', wide: true,
      value: ruleRouteGroups(r, procs, procTimesRaw, routes),
      tip: '一行一个加工制程：先选制程，再勾这道制程下的工序（后面的数字是「做几次」，1 次不用改）。'
        + '工序顺序按勾选先后，决定 BOM 行的工艺顺序' });
    fields.push({ f: 'feed_route', group: G3, label: '默认投料制程（父阶）', type: 'select',
      value: String((r.process && r.process.feed_route) || ''),
      options: [['', '— 不设置 —']].concat(ruleRouteOptions(
        [String((r.process && r.process.feed_route) || '')])),
      tip: '只作默认值：BOM 解析时按父阶已有加工制程校验，不命中就取父阶第一道；'
        + '投料制程不能新增，实际选择在 BOM 树的「投料制程」列' });
    // ★ 2026-12-01（用户口径「在判定规则里统一设置用量计算方式」）：
    //   选项由后端 /api/rules/craft_rules 的 usage_modes 下发，前端不写死。
    const usageModes = ((rulesState.cache[cat] || {}).usage_modes || [])
      .map((m) => [String(m.value == null ? '' : m.value), String(m.label || m.value || '')]);
    const usageValue = r.usage_mode == null ? '' : String(r.usage_mode);
    fields.push({ f: 'usage_mode', group: G3, label: '用量计算', type: 'select', value: usageValue,
      options: usageModes.length ? usageModes : [['', '自动（按类型/几何）']],
      tip: '命中这条规则的行按这里算用量；自动=沿用原逻辑（板材面积/线性长度/管棒重量/五金件数）' });
    // 材料规则默认勾外购件；已显式保存过的 false 仍按原值显示（不悄悄覆盖人工选择）。
    const purchaseVal = r.purchase != null ? (r.purchase ? '1' : '') : (gt === '2' ? '1' : '');
    fields.push({ f: 'purchase', group: G3, label: '外购件', type: 'check', value: purchaseVal,
      tip: '外购件不生成自制工序' });
    fields.push({ f: 'priority', group: G4, label: '优先级', type: 'text', value: rulePriority(r),
      tip: '数字越小越先命中' });
  } else {
    fields.push({ f: 'keywords', label: '关键词', type: 'text', value: kw, tip: '用逗号分隔' });
    fields.push({ f: 'priority', label: '优先级', type: 'text', value: r.priority == null ? '' : String(r.priority) });
  }
  fields.push({ f: 'enabled', label: '启用', type: 'check', value: r.enabled === false ? '' : '1' });
  return fields;
}

/* 材料明细子表：一行 = 一条派生结果（材料名 / 部件标识 / ERP编号 / 用量计算 / 规格 / 单位）。
   **第一行固定是基材行**（名称留空 / {material} = 取图纸材质），不能删；
   事件委托挂在弹窗表单上（每次开弹窗重赋值，不会堆监听）。 */
const MAT_FLAG_OPTS = [['', '材料行'], ['part', '部件行'], ['purchase', '外购件']];
const MAT_USE_OPTS = [['', '自动'], ['area', '面积 m²'], ['length', '长度 m'],
  ['weight', '重量 kg'], ['part_qty', '按件'], ['detail_qty', '明细栏原值']];

function matSelHTML(cls, key, opts, cur) {
  return '<select class="' + cls + '">' + opts.map((o) => '<option value="' + esc(o[0]) + '"'
    + (String(cur == null ? '' : cur) === o[0] ? ' selected' : '') + '>' + esc(o[1]) + '</option>').join('')
    + '</select>';
}

function matRowHTML(x, idx) {
  const v = (k) => esc((x && x[k]) || '');
  const base = Number(idx || 0) === 0;
  const name = base ? (String((x && x.name) || '').trim() || '{material}') : v('name');
  return '<tr class="mat-row' + (base ? ' mat-row-base' : '') + '">'
    + '<td class="mat-c-name"><span class="mat-cell"><input class="mat-name" autocomplete="off"'
    + ' placeholder="' + (base ? '{material} = 图纸材质' : '搜物料库或直接写') + '"'
    + ' value="' + esc(name) + '"><div class="mat-sug" hidden></div></span>'
    + (base ? '<i class="mat-tag">基材</i>' : '') + '</td>'
    + '<td>' + matSelHTML('mat-flag', 'part_flag', MAT_FLAG_OPTS, (x && x.part_flag) || '') + '</td>'
    + '<td><input class="mat-code" placeholder="自动匹配" value="' + v('erp_code') + '"></td>'
    + '<td>' + matSelHTML('mat-use', 'usage_mode', MAT_USE_OPTS, (x && x.usage_mode) || '') + '</td>'
    + '<td><input class="mat-spec" placeholder="' + (base ? '按板件尺寸' : '{width}mm') + '"'
    + ' value="' + v('spec') + '"' + (base ? ' disabled' : '') + '></td>'
    + '<td><input class="mat-unit" placeholder="m2/m/kg" value="' + v('unit') + '"'
    + (base ? ' disabled' : '') + '></td>'
    + '<td>' + (base ? '' : '<button type="button" class="btn mat-del" title="删除这一行">✕</button>') + '</td></tr>';
}

/* 物料库下拉：在名称格下面弹候选（/api/material/search，100 条分页，这里只要前 20） */
function matSugHTML(rows) {
  const arr = (rows || []).slice(0, 20);
  if (!arr.length) return '<div class="mat-sug-empty">物料库没有匹配项，可直接手写名称</div>';
  return arr.map((r) => {
    const key = String(r.match_key || r.name || '').trim();
    const nm = String(r.name || key).trim();
    const unit = String(r.usage_unit || '').trim();
    return '<button type="button" class="mat-sug-item" data-key="' + esc(key)
      + '" data-unit="' + esc(unit) + '"><b>' + esc(nm) + '</b>'
      + (key && key !== nm && key.indexOf(nm) !== 0 ? '<i>' + esc(key) + '</i>' : '')
      + (unit ? '<em>' + esc(unit) + '</em>' : '') + '</button>';
  }).join('');
}

function initMatRows(form) {
  const box = $('.mat-rows', form || $('#ruleForm'));
  if (!box) return;
  let timer = null;
  const hideSug = (except) => {
    $$('.mat-sug', box).forEach((s) => { if (s !== except) { s.hidden = true; s.innerHTML = ''; } });
  };
  const search = (inp) => {
    const cell = inp.closest('.mat-cell');
    const sug = cell && $('.mat-sug', cell);
    if (!sug) return;
    clearTimeout(timer);
    timer = setTimeout(async () => {
      const q = String(inp.value || '').trim();
      if (q === '{material}') { sug.hidden = true; return; }
      try {
        const d = await API.materialSearch(q, 1, 40);
        if (document.activeElement !== inp) return;
        sug.innerHTML = matSugHTML((d && d.rows) || []);
        hideSug(sug);
        sug.hidden = false;
      } catch (e) { sug.hidden = true; }
    }, 260);
  };
  form.onfocusin = (e) => {
    const inp = e.target.closest && e.target.closest('.mat-name');
    if (inp && box.contains(inp)) search(inp);
  };
  form.oninput = (e) => {
    const inp = e.target.closest && e.target.closest('.mat-name');
    if (inp && box.contains(inp)) search(inp);
  };
  form.onclick = (e) => {
    const item = e.target.closest('.mat-sug-item');
    if (item) {
      const cell = item.closest('.mat-cell');
      const inp = cell && $('.mat-name', cell);
      if (inp) inp.value = item.dataset.key || '';
      const unit = $('.mat-unit', item.closest('.mat-row'));
      if (unit && !unit.disabled && !String(unit.value || '').trim() && item.dataset.unit) {
        unit.value = item.dataset.unit;
      }
      hideSug();
      return;
    }
    if (!e.target.closest('.mat-cell')) hideSug();
    if (e.target.closest('.mat-add')) {
      box.insertAdjacentHTML('beforeend', matRowHTML({}, box.children.length));
      const inp = box.lastElementChild && $('.mat-name', box.lastElementChild);
      if (inp) inp.focus();
      return;
    }
    if (e.target.closest('.mat-del')) {
      const row = e.target.closest('.mat-row');
      if (row && !row.classList.contains('mat-row-base')) row.remove();
    }
  };
}

function initErpRuleEditor() {
  const form = $('#ruleForm');
  if (!form) return;
  const modeSel = $('[data-f="match_mode"]', form);
  if (modeSel) {
    const syncMode = () => {
      const master = String(modeSel.value || '') === 'master';
      $$('.rule-field', form).forEach((w) => {
        const f = String(w.dataset.field || '');
        if (f === 'match_logic' || f === 'conditions' || f === 'code') {
          w.style.display = master ? 'none' : '';
        }
        if (f === 'master_fields') w.style.display = master ? '' : 'none';
      });
      const hint = $('#ruleFormHint');
      if (master) {
        hint.textContent = '字段对照：编号自动取唯一命中的 ERP 主数据编号，不用手填；勾哪几项就只用哪几项，图号走 ERP 图号主档';
      } else if (String(hint.textContent || '').indexOf('字段对照：') === 0) {
        hint.textContent = '';
      }
      // ★ 2026-12-02 用户口径「勾哪个条件就用哪个条件匹配」：名称不再强制勾选。
    };
    modeSel.addEventListener('change', syncMode);
    syncMode();
  }
  const box = $('.erp-cond-box', form);
  if (box) {
    const list = $('.erp-cond-list', box);
    form.onclick = (e) => {
      const addBtn = e.target.closest('.erp-cond-add');
      if (addBtn && list) {
        list.insertAdjacentHTML('beforeend', erpConditionRowHTML(
          { match_field: 'name', match_type: 'exact', patterns: [] }, list.children.length));
        const last = list.lastElementChild;
        if (last) $$('select', last).forEach((s) => initFancySelect(s, { scope: 'rule', minOpts: 1 }));
        const inp = last && $('[data-cf="patterns"]', last);
        if (inp) inp.focus();
        return;
      }
      const delBtn = e.target.closest('.erp-cond-del');
      if (delBtn) {
        const row = delBtn.closest('.erp-cond-row');
        if (row) row.remove();
        if (list && !list.children.length) {
          list.insertAdjacentHTML('beforeend', erpConditionRowHTML(
            { match_field: 'name', match_type: 'exact', patterns: [] }, 0));
        }
        return;
      }
      if (e.target.closest('[data-erp-code-open]') || e.target.closest('[data-f="code"]')) openErpCodePicker();
    };
  }
}

async function openRuleEdit(cat, id) {
  const catMeta = ruleCatOf(cat);
  const d = rulesState.cache[cat] || {};
  const rule = id ? (d.rules || []).find((x) => x.id === id) : null;
  if (cat === 'skill_match_rules') {
    try {
      const r = await API.skills();
      rulesState.refs.experts = ((r && r.skills) || [])
        .filter((x) => x.applies === 'parse' && x.role === 'category');
    } catch (e) {
      rulesState.refs.experts = [];
      toast('专家列表读取失败：' + e.message);
    }
  }
  if (cat === 'craft_rules') {
    // 三份基础资料各自独立加载：任一接口慢/失败不能拖垮另外两个下拉
    const load = async (fn, apply) => {
      try { apply(await fn()); } catch (e) { toast('基础资料读取失败：' + e.message); }
    };
    await Promise.all([
      load(API.typeMatchCategories, (d) => { rulesState.refs.categories = (d && d.categories) || []; }),
      load(API.bomTemplates, (d) => { rulesState.refs.templates = (d && d.rows) || []; }),
      load(API.craftRuleOptions, (d) => {
        rulesState.refs.procs = (d && d.items) || [];
        rulesState.refs.routes = (d && d.routes) || [];
        rulesState.refs.processRoutes = (d && d.process_routes) || {};
        // 2026-12-03：加工制程子表每道工序的单价（全厂价目表，BOM/BOR 同源）
        rulesState.refs.prices = (d && d.prices) || {};
      })
    ]);
  }
  // 派生材料页：ERP 分类主数据 + 制程/工序（弹窗里的④投料制程 ⑤加工制程子表要用）
  if (cat === 'material_rules') {
    if (!(rulesState.refs.categories || []).length) {
      try {
        const d = await API.typeMatchCategories();
        rulesState.refs.categories = (d && d.categories) || [];
      } catch (e) { toast('ERP 分类读取失败：' + e.message); }
    }
    if (!(rulesState.refs.procs || []).length) {
      try {
        const d = await API.craftRuleOptions();
        rulesState.refs.procs = (d && d.items) || [];
        rulesState.refs.routes = (d && d.routes) || [];
        rulesState.refs.processRoutes = (d && d.process_routes) || {};
        rulesState.refs.prices = (d && d.prices) || {};
      } catch (e) { toast('工序资料读取失败：' + e.message); }
    }
  }
  rulesState.editing = { cat, id: id || '' };
  purgeFancy('rule');
  $('#ruleModalTitle').textContent = rule
    ? '编辑规则 · ' + catMeta.label + (rule.id ? ' · ' + rule.id : '')
    : '新增规则 · ' + catMeta.label + '（ID 自动生成）';
  $('#ruleFormHint').textContent = '';
  const fields = ruleFields(cat, rule);
  // ★ 2026-12-04（用户口径「新增不够直观，按三件事分类」）：字段带 `group` 时分块渲染，
  //   每块一个标题 + 一句「这块在回答什么」，一块内部仍走原来的两列栅格。
  const _one = (f) => {
    let inner = '';
    if (f.type === 'erp_conditions') {
      const rows = f.value || [];
      inner = '<div class="erp-cond-box" data-f="conditions">'
        + '<div class="erp-cond-list">' + rows.map((c, i) => erpConditionRowHTML(c, i)).join('') + '</div>'
        + '<button class="btn erp-cond-add" type="button">＋ 添加条件</button>'
        + '</div>' + (f.tip ? '<div class="sf-note">' + esc(f.tip) + '</div>' : '');
    } else if (f.type === 'erp_code') {
      inner = '<label><b>' + esc(f.label) + '</b><span class="erp-code-pick">'
        + '<input type="text" data-f="' + f.f + '" value="' + esc(f.value) + '" readonly '
        + 'placeholder="点「选择」从本地 ERP 主数据挑" autocomplete="off">'
        + '<button class="btn" type="button" data-erp-code-open>选择</button></span></label>'
        + (f.tip ? '<div class="sf-note">' + esc(f.tip) + '</div>' : '');
    } else if (f.type === 'check') {
      inner = '<label><b>' + esc(f.label) + '</b><input type="checkbox" data-f="' + f.f + '"'
        + (f.value ? ' checked' : '') + '></label>';
    } else if (f.type === 'checks') {
      const picked = f.value || [];
      inner = '<div class="rs-field"><b>' + esc(f.label) + '</b><div class="rs-multi-list" style="max-height:132px">'
        + (f.options || []).map((o) => '<label class="rs-opt"><input type="checkbox" data-f="' + f.f
          + '" value="' + esc(o[0]) + '"' + (picked.indexOf(o[0]) >= 0 ? ' checked' : '') + '>'
          + '<span>' + esc(o[1]) + '</span></label>').join('')
        + '</div></div>' + (f.tip ? '<div class="sf-note">' + esc(f.tip) + '</div>' : '');
    } else if (f.type === 'proc_routes') {
      // 加工制程子表：一行一个制程，行内就是这个制程的工序（勾选 + 次数）
      const gs = (f.value || []).length ? f.value : [{ name: '', processes: [] }];
      inner = '<div class="rs-field"><b>' + esc(f.label) + '</b><div class="pr-box">'
        + '<div class="pr-rows">' + gs.map(procRouteRowHTML).join('') + '</div>'
        + '<button type="button" class="btn pr-add">＋ 添加加工制程</button></div></div>'
        + (f.tip ? '<div class="sf-note">' + esc(f.tip) + '</div>' : '');
    } else if (f.type === 'mat_rows') {
      // 材料明细子表：一行 = 一条派生结果。第一行 = 基材（名称留空/{material} = 取图纸材质）
      const rows = (f.value || []).length ? f.value : [{ name: '', spec: '', unit: '' }];
      inner = '<div class="rs-field"><b>' + esc(f.label) + '</b><div class="mat-box">'
        + '<table class="mat-tb"><thead><tr><th>材料</th><th>部件标识</th><th>ERP编号</th>'
        + '<th>用量计算</th><th>规格</th><th>单位</th><th></th></tr></thead>'
        + '<tbody class="mat-rows" data-f="' + f.f + '">'
        + rows.map((x, i) => matRowHTML(x, i)).join('') + '</tbody></table>'
        + '<button type="button" class="btn mat-add">＋ 添加材料行</button></div></div>'
        + (f.tip ? '<div class="sf-note">' + esc(f.tip) + '</div>' : '');
    } else if (f.type === 'textarea') {
      inner = '<label><b>' + esc(f.label) + '</b><textarea class="rule-ta" data-f="' + f.f + '" rows="3">'
        + esc(f.value) + '</textarea></label>'
        + (f.tip ? '<div class="sf-note">' + esc(f.tip) + '</div>' : '');
    } else if (f.type === 'select') {
      inner = '<label><b>' + esc(f.label) + '</b><select data-f="' + f.f + '">'
        + f.options.map((o) => '<option value="' + esc(o[0]) + '"'
          + (String(f.value) === String(o[0]) ? ' selected' : '') + '>' + esc(o[1]) + '</option>').join('')
        + '</select></label>' + (f.tip ? '<div class="sf-note">' + esc(f.tip) + '</div>' : '');
    } else {
      inner = '<label><b>' + esc(f.label) + '</b><input type="text" data-f="' + f.f + '" value="'
        + esc(f.value) + '"' + (f.readonly ? ' readonly' : '') + '></label>'
        + (f.tip ? '<div class="sf-note">' + esc(f.tip) + '</div>' : '');
    }
    // 两列栅格：短字段成对排，工序多选独占整行，弹窗不用靠滚动看底部字段
    return '<div class="rule-field' + ((f.type === 'erp_conditions'
      || f.type === 'textarea' || f.wide
      || (f.type === 'checks' && f.f === 'master_fields')) ? ' rule-field-wide' : '')
      + '" data-field="' + esc(f.f) + '">'
      + inner + '</div>';
  };
  const _groups = [];
  fields.forEach((f) => {
    const _t = String(f.group || '');
    let _g = _groups.length ? _groups[_groups.length - 1] : null;
    if (!_g || _g.title !== _t) {
      _g = { title: _t, hint: String(f.groupHint || ''), items: [] };
      _groups.push(_g);
    }
    _g.items.push(f);
  });
  $('#ruleForm').innerHTML = _groups.map((g) => (g.title
    ? '<div class="rule-group"><div class="rule-group-hd"><b>' + esc(g.title) + '</b>'
      + (g.hint ? '<span>' + esc(g.hint) + '</span>' : '') + '</div>'
      + '<div class="rule-group-bd">' + g.items.map(_one).join('') + '</div></div>'
    : g.items.map(_one).join(''))).join('');
  // 货品类型变了，ERP 类别下拉必须跟着换一组（只保留仍属于新类型的选中项）
  const gtSel = $('[data-f="goods_type"]', $('#ruleForm'));
  const catSel = $('[data-f="category_code"]', $('#ruleForm'));
  const kwEl = $('[data-f="keywords"]', $('#ruleForm'));
  const purchaseEl = $('[data-f="purchase"]', $('#ruleForm'));
  const syncCategoryKeyword = () => {
    if (!catSel || !kwEl) return;
    if (kwEl.readOnly) {
      kwEl.value = String(catSel.value || '').trim();
    } else if (!kwEl.value.trim() && catSel.value) {
      // 只选了分类、没写关键词：默认就是分类编号规则，避免空关键词命中不了
      kwEl.value = String(catSel.value).trim();
    }
  };
  if (purchaseEl) {
    purchaseEl.addEventListener('change', () => { purchaseEl.dataset.touched = '1'; });
  }
  if (catSel) catSel.addEventListener('change', syncCategoryKeyword);
  if (gtSel && catSel) {
    gtSel.onchange = () => {
      const cur = catSel.value;
      catSel.innerHTML = [['', '请选择 ERP 类别']].concat(ruleCategoryOptions(gtSel.value))
        .map((o) => '<option value="' + esc(o[0]) + '">' + esc(o[1]) + '</option>').join('');
      catSel.value = ruleCategoryOptions(gtSel.value).some((o) => o[0] === cur) ? cur : '';
      // 材料默认外购；用户手动改过外购件后不再自动覆盖
      if (purchaseEl && !purchaseEl.dataset.touched) purchaseEl.checked = gtSel.value === '2';
      syncCategoryKeyword();
    };
  }
  syncCategoryKeyword();
  // 统一走全站共用 fsel 下拉（规则弹窗里必须也有搜索 + 同一套面板样式）
  initFancySelects('#ruleForm', { scope: 'rule', minOpts: 1 });
  // 工序是多选勾选列表（fsel 只管单选下拉），单独挂勾选同步 + 搜索
  initRulePickList('#ruleForm');
  initProcRoutes($('#ruleForm'));
  initErpRuleEditor();
  initMatRows($('#ruleForm'));
  $('#ruleModal').classList.add('show');
}

function closeRuleModal() {
  $('#ruleModal').classList.remove('show');
  purgeFancy('rule');
}

/* 加工制程子表 → process.routes（判定页/派生材料页共用同一份收集逻辑）。
   standard_processes / times / route_categories 由后端从 routes 派生，前端不再各写一份。 */
function collectProcGroups(root) {
  const groups = [];
  $$('.pr-row', root).forEach((rowEl) => {
    const nm = String((($('.pr-route', rowEl) || {}).value) || '').trim();
    const box = $('.rs-multi-wrap', rowEl);
    const picked = ruleOrderedPicked(box);
    if (!nm || !picked.length) return;
    const times = ruleTimesSync(box);
    groups.push({
      name: nm,
      processes: picked.map((p) => ({
        name: p,
        times: Math.max(1, Math.min(99, Math.round(Number(times[p]) || 1))),
      })),
    });
  });
  return groups;
}

async function saveRuleForm() {
  const ctx = rulesState.editing;
  if (!ctx) return;
  const get = (f) => {
    const el = $('[data-f="' + f + '"]', $('#ruleForm'));
    if (!el) return undefined;
    return el.type === 'checkbox' ? el.checked : String(el.value).trim();
  };
  const getChecks = (f) => $$('[data-f="' + f + '"]', $('#ruleForm'))
    .filter((el) => el.checked).map((el) => String(el.value || '').trim()).filter(Boolean);
  // ID 不在表单里：编辑沿用当前规则 id，新增留空交由后端发号
  const id = String(ctx.id || '').trim();
  const kw = String(get('keywords') || '').split(/[，,、\s]+/).filter(Boolean);
  const catSel = $('[data-f="category_code"]', $('#ruleForm'));
  const catName = (catSel && catSel.selectedOptions && catSel.selectedOptions[0])
    ? String(catSel.selectedOptions[0].textContent || '').trim() : '';
  const body = { name: get('name') || catName || id || get('keywords') || '新规则', enabled: !!get('enabled') };
  if (id) body.id = id;
  if (ctx.cat === 'skill_match_rules') {
    const by = String(get('match_by') || 'filename');
    const isDefault = !!get('is_default') || by === 'default';
    const experts = getChecks('expert_ids');
    const modes = getChecks('modes');
    if (!experts.length) {
      $('#ruleFormHint').textContent = '至少要选一位默认专家';
      return;
    }
    if (by === 'filename' && !kw.length) {
      $('#ruleFormHint').textContent = '按文件名匹配时，关键词不能为空';
      return;
    }
    if (by === 'mode' && !modes.length) {
      $('#ruleFormHint').textContent = '按图纸类型匹配时，至少选一种类型';
      return;
    }
    if (by === 'content' && !kw.length) {
      $('#ruleFormHint').textContent = '按图纸内容匹配时，关键词不能为空';
      return;
    }
    body.name = String(get('name') || '').trim()
      || (isDefault ? '兜底默认' : ('专家匹配 · ' + (kw[0] || experts[0])));
    body.match_by = isDefault ? 'default' : by;
    body.keywords = isDefault ? [] : kw;
    body.modes = isDefault ? [] : modes;
    body.expert_ids = experts;
    body.is_default = isDefault;
    body.description = String(get('description') || '').trim();
    body.priority = get('priority') === '' ? (isDefault ? 999 : 50) : Number(get('priority'));
    body.enabled = !!get('enabled');
  } else if (ctx.cat === 'erp_code_rules') {
    const mode = String(get('match_mode') || 'conditions') === 'master' ? 'master' : 'conditions';
    if (mode === 'master') {
      const mf = getChecks('master_fields');
      // ★ 2026-12-02 用户口径「勾哪个条件就用哪个条件匹配」：不再强制补名称；
      //   一项都没勾 = 没有判据，直接拦下（否则后端会当成空条件规则跳过）。
      if (!mf.length) {
        $('#ruleFormHint').textContent = '对照字段至少要勾一项（名称 / 图号 / 厚度…）';
        return;
      }
      const label = mf.map((f) => ERP_MASTER_LABEL[f]).filter(Boolean).join(' + ');
      body.name = String(get('name') || '').trim() || ('字段对照：' + label);
      body.goods_type = Number(get('goods_type') || 0) || 0;
      body.match_mode = 'master';
      body.master_fields = mf;
      body.conditions = [];
      body.match_logic = 'all';
      body.code = '';
      body.match_field = '';
      body.match_type = '';
      body.patterns = [];
      body.pattern = '';
      body.priority = get('priority') === '' ? 100 : Number(get('priority'));
      body.note = String(get('note') || '').trim();
    } else {
      const code = String(get('code') || '').trim();
      if (!code) {
        $('#ruleFormHint').textContent = 'ERP编号不能为空：点「选择」从本地主数据里挑一个';
        return;
      }
      const conds = $$('.erp-cond-row', $('#ruleForm')).map((row) => {
        const fld = String(($('[data-cf="match_field"]', row) || {}).value || 'name');
        const typ = String(($('[data-cf="match_type"]', row) || {}).value || 'exact');
        const raw = String(($('[data-cf="patterns"]', row) || {}).value || '').trim();
        const pats = typ === 'regex' ? [raw] : raw.split(/[，,、;；\n]+/).map((x) => x.trim()).filter(Boolean);
        return { match_field: fld, match_type: typ, patterns: pats };
      }).filter((c) => c.patterns.length);
      if (!conds.length) {
        $('#ruleFormHint').textContent = '至少填一条匹配条件，且每条都要有匹配内容';
        return;
      }
      for (const c of conds) {
        if (c.match_type === 'regex') {
          try { new RegExp(c.patterns[0]); } catch (e) {
            $('#ruleFormHint').textContent = '正则条件不合法：' + e.message;
            return;
          }
        }
      }
      body.name = String(get('name') || '').trim() || code;
      body.goods_type = Number(get('goods_type') || 0) || 0;
      body.match_mode = 'conditions';
      body.master_fields = [];
      body.match_logic = String(get('match_logic') || 'all') === 'any' ? 'any' : 'all';
      body.conditions = conds;
      // 兼容旧读取方：顶层仍保留第一条条件
      body.match_field = conds[0].match_field;
      body.match_type = conds[0].match_type;
      body.patterns = conds[0].patterns;
      body.pattern = conds[0].patterns[0];
      body.code = code;
      body.priority = get('priority') === '' ? 100 : Number(get('priority'));
      body.note = String(get('note') || '').trim();
    }
  } else if (ctx.cat === 'material_rules') {
    /* ★ 2026-12-03（独立表）：整条规则都是材料派生，直接提交扁平字段。
       工序/分类在 craft_rules 里，表都不一样，不存在互相覆盖。
       rows 第一行就是基材行（名称留空 / {material} = 取图纸材质），后端按同样口径归一。 */
    const mt = String(get('material_type') || '').trim();
    body.name = String(get('name') || '').trim() || ('派生材料 · ' + (mt || kw[0] || '新规则'));
    body.match = {
      field: String(get('match_field') || 'name_or_material_or_spec'),
      keywords: kw,
    };
    body.generate = !!get('generate');
    body.material_type = mt;
    body.needs_leaf_only = !!get('needs_leaf_only');
    body.rows = $$('.mat-row', $('#ruleForm')).map((row) => ({
      name: String((($('.mat-name', row) || {}).value) || '').trim(),
      spec: String((($('.mat-spec', row) || {}).value) || '').trim(),
      unit: String((($('.mat-unit', row) || {}).value) || '').trim(),
      // ★ 2026-12-03 晚：一行不只回答「叫什么料」，还要回答「落成什么」
      part_flag: String((($('.mat-flag', row) || {}).value) || '').trim(),
      erp_code: String((($('.mat-code', row) || {}).value) || '').trim(),
      usage_mode: String((($('.mat-use', row) || {}).value) || '').trim(),
    }));
    body.priority = get('priority') === '' ? 100 : Number(get('priority'));
    /* ★ 2026-12-04（用户口径「派生材料规则里面都不应该有工序，只能投料制程」）：
       只提交投料制程偏好，不再提交 routes —— 加工工序归「判定规则」页。 */
    body.process = {
      feed_route: String(get('feed_route') || '').trim(),
    };
  } else if (ctx.cat === 'craft_rules') {
    const old = ctx.id
      ? ((rulesState.cache[ctx.cat] && rulesState.cache[ctx.cat].rules) || []).find((x) => x.id === ctx.id)
      : null;
    const oldMatch = (old && old.match) || {};
    const oldProc = (old && old.process) || {};
    const oldCodes = oldProc.process_codes || {};
    const groups = collectProcGroups($('#ruleForm'));
    const procs = [];
    groups.forEach((g) => g.processes.forEach((x) => {
      if (procs.indexOf(x.name) < 0) procs.push(x.name);
    }));
    const feedRoute = String(get('feed_route') || '').trim();
    const codes = {};
    procs.forEach((p) => { if (oldCodes[p]) codes[p] = oldCodes[p]; });
    const catCode = catSel ? String(catSel.value || '').trim() : '';
    // 纯分类编号规则保存时强制回正；材料分类兜底规则保留真实材料关键词，
    // 运行期先按分类编号命中，再按这些名称命中。
    const catBound = String(oldMatch.field || '') === 'category_code';
    /* ★ 2026-12-04：表单新增「看图纸哪一段字」，这里读它。两种情况不许被下拉冲掉：
       ① 分类编号绑定的规则（category_code）—— 下面的 catCode 分支会强制回正；
       ② 材料分类兜底规则（category_code_or_name）—— 关键词是真实材料名，下拉里没有
          这个选项，必须沿用旧值，否则编辑保存一次就把兜底口径改回 name。 */
    let matchField = String(oldMatch.field || '') === 'category_code_or_name'
      ? 'category_code_or_name'
      : (String(get('match_field') || '').trim() || oldMatch.field || 'name');
    let matchKeywords = kw;
    if (catCode) {
      const onlyCode = kw.length === 0 || (kw.length === 1 && String(kw[0]).trim() === catCode);
      if (catBound || (!id && onlyCode)) {
        matchField = 'category_code';
        matchKeywords = [catCode];
      } else if (!id && get('goods_type') === '2' && kw.length) {
        // 新建材料分类规则：关键词是真实材料名，同时保留分类编号兜底
        matchField = 'category_code_or_name';
        matchKeywords = kw;
      }
    } else if (matchField === 'category_code') {
      matchField = 'name';
    }
    body.match = { field: matchField, keywords: matchKeywords };
    // 部件类型已并入 ERP 分类：分类选中即取名称，不再保留独立的部件类型入口。
    if (catSel && catSel.value) {
      body.category_code = catSel.value;
      body.part_type = catName === '不绑定分类' ? '' : catName;
    } else {
      body.category_code = '';
      body.part_type = '';
    }
    if (get('goods_type')) body.goods_type = Number(get('goods_type'));
    body.bom_template_code = get('bom_template_code') || '';
    body.usage_mode = get('usage_mode') || '';
    body.process = { process_codes: codes, feed_route: feedRoute, routes: groups };
    if (get('priority') !== '') body.priority = Number(get('priority'));
    body.purchase = !!get('purchase');
    if (!ctx.id) {
      const scopes = [];
      if (body.category_code) scopes.push('part_type');
      if (procs.length) scopes.push('process');
      if (!scopes.length) scopes.push('type');   // 材料派生已独立成表，这里只会是判定规则
      body.scopes = scopes;
    }
  } else {
    body.condition = { field: 'process_name', keywords: kw };
    if (get('priority') !== '') body.priority = Number(get('priority'));
  }
  const btn = $('#ruleSave');
  btn.disabled = true;
  try {
    // 两张表各写各的：craft_rules = 判定，material_rules = 派生材料
    const res = ctx.id ? await API.ruleUpdate(ctx.cat, ctx.id, body)
      : await API.ruleAdd(ctx.cat, body);
    const savedId = (res && res.id) || id || '';
    closeRuleModal();
    toast('已保存 ' + savedId);
    await loadRuleCat(ctx.cat);
    refreshBomAfterRules();
  } catch (e) {
    $('#ruleFormHint').textContent = '保存失败：' + e.message;
  } finally {
    btn.disabled = false;
  }
}

async function resetRules() {
  if (!window.confirm('把全部规则恢复成出厂默认？\n当前手改的规则会全部被覆盖。')) return;
  try {
    const r = await API.rulesReset();
    rulesState.cache = {};
    toast((r && r.msg) || '已重置');
    await loadRuleCat(rulesState.cat);
    refreshBomAfterRules();
  } catch (e) {
    toast('重置失败：' + e.message);
  }
}

/* ★ 2026-11-25（用户口径「处理完数据直接刷新页面，不需要我手工点刷新」）：
   规则增删改之后，后台把当前这份 BOM 记录按新规则重跑一遍——tree 接口本身就会
   重算工序并回写 processes_json，所以回到 BOM 页看到的就是新工序，不用再点右上
   「刷新」。要点：
   · 只重算已有记录（state.key 为空说明还没打开 BOM，无需动作）；
   · 有未保存的手工改动时不刷，避免把用户手改冲掉（hasPendingChanges 是既有判定）；
   · keepUi 保住搜索词/筛选/折叠，silent 不弹全屏「读取 BOM 树」遮罩。
   后端只负责重算与落库，前端不参与任何工序计算。 */
async function refreshBomAfterRules() {
  if (!state.key) return;
  if (typeof hasPendingChanges === 'function' && hasPendingChanges()) {
    toast('规则已保存；当前有未保存的手工改动，先保存再看新工序');
    return;
  }
  try {
    await loadRecord(state.key, { keepUi: true, silent: true });
  } catch (e) {
    // 后台重算失败不影响规则保存结果，用户仍可手点「刷新」兜底
  }
}

/* ---- 专家 · 技能 ---- */
const skillsState = { list: [], categories: [], cat: '', scope: 'all', q: '', loading: false };

function skillChoices(applies) {
  try {
    const raw = localStorage.getItem('skill_' + applies);
    if (!raw) return [];
    if (raw.charAt(0) === '[') {
      const v = JSON.parse(raw);
      return Array.isArray(v) ? v : [];
    }
    return [raw];
  } catch (e) { return []; }
}
function setSkillChoices(applies, arr) {
  try { localStorage.setItem('skill_' + applies, JSON.stringify(arr || [])); } catch (e) { /* ignore */ }
}

async function openSkills() {
  if (skillsState.loading) return;
  if (skillsState.list.length) { renderSkills(); return; }
  skillsState.loading = true;
  $('#skillsMeta').textContent = '读取中…';
  try {
    const r = await API.skills();
    skillsState.list = (r && r.skills) || [];
    const cats = [];
    skillsState.list.forEach((x) => { const c = x.category || ''; if (c && cats.indexOf(c) < 0) cats.push(c); });
    skillsState.categories = cats;
    renderSkills();
  } catch (e) {
    $('#skillsMeta').textContent = '读取失败';
    toast('技能读取失败：' + e.message);
  } finally {
    skillsState.loading = false;
  }
}

function renderSkills() {
  const nav = $('#skillsCats');
  if (!nav) return;
  nav.innerHTML = '<div class="basic-group"><b>分类</b>'
    + '<button type="button" class="s-cat' + (!skillsState.cat ? ' sel' : '') + '" data-cat="">全部<span class="n">'
    + skillsState.list.length + '</span></button>'
    + skillsState.categories.map((c) => {
      const n = skillsState.list.filter((x) => (x.category || '') === c).length;
      return '<button type="button" class="s-cat' + (skillsState.cat === c ? ' sel' : '')
        + '" data-cat="' + esc(c) + '">' + esc(c) + '<span class="n">' + n + '</span></button>';
    }).join('') + '</div>';
  $$('#skillsCats .s-cat').forEach((b) => {
    b.onclick = () => { skillsState.cat = b.dataset.cat || ''; renderSkills(); };
  });

  const q = skillsState.q.trim().toLowerCase();
  const scope = skillsState.scope;
  const items = skillsState.list.filter((x) => {
    if (skillsState.cat && (x.category || '') !== skillsState.cat) return false;
    const applies = x.applies === 'model3d' ? 'model3d' : 'parse';
    if (scope !== 'all' && applies !== scope) return false;
    if (!q) return true;
    return (((x.name || '') + ' ' + (x.expert || '') + ' ' + (x.category || '') + ' '
      + (x.description || '') + ' ' + ((x.tags || []).join(' '))).toLowerCase()).indexOf(q) >= 0;
  });
  const grid = $('#skillsGrid');
  grid.innerHTML = items.length ? items.map((x) => {
    const applies = x.applies === 'model3d' ? 'model3d' : 'parse';
    const on = skillChoices(applies).indexOf(String(x.id)) >= 0;
    return '<div class="skill-card' + (on ? ' on' : '') + '" data-id="' + esc(x.id) + '" data-applies="'
      + applies + '"><div class="skill-head"><div class="skill-ava">' + esc(x.avatar || '技') + '</div>'
      + '<div style="min-width:0"><div class="skill-name">' + esc(x.name || x.id) + '</div>'
      + '<div class="skill-cat">' + esc(x.category || '') + '</div></div></div>'
      + '<div class="skill-desc">' + esc(x.description || '') + '</div>'
      + '<div class="skill-tags">' + (x.tags || []).map((t) => '<span class="skill-tag">' + esc(t) + '</span>').join('')
      + '</div><div class="skill-foot"><span class="skill-for">'
      + (applies === 'model3d' ? '用于：3D 重建' : '用于：开始解析') + '</span>'
      + '<button type="button" class="btn skill-method">方法</button>'
      + '<button type="button" class="btn' + (on ? '' : ' primary') + ' skill-pick">' + (on ? '✓ 已选用' : '＋ 选用') + '</button>'
      + '</div></div>';
  }).join('') : '<div class="basic-empty">没有匹配的技能</div>';
  $$('#skillsGrid .skill-card').forEach((card) => {
    const id = card.dataset.id;
    const applies = card.dataset.applies;
    $('.skill-method', card).onclick = (e) => { e.stopPropagation(); openSkillDetail(id); };
    $('.skill-pick', card).onclick = (e) => { e.stopPropagation(); pickSkill(id, applies); };
    card.onclick = () => openSkillDetail(id);
  });
  const active = skillsState.list.filter((x) => skillChoices(x.applies === 'model3d' ? 'model3d' : 'parse')
    .indexOf(String(x.id)) >= 0).length;
  $('#skillsMeta').textContent = '共 ' + skillsState.list.length + ' 个 · 显示 ' + items.length + ' 个 · 已选用 ' + active + ' 个';
  $('#skillsHint').textContent = '建议选用 1–2 个：解析面板和 3D 重建默认按这里的选用；单个技能可点「方法」看步骤、硬规则与自动校验。';
}

function pickSkill(id, applies) {
  const arr = skillChoices(applies);
  const at = arr.indexOf(String(id));
  if (at >= 0) arr.splice(at, 1); else arr.push(String(id));
  setSkillChoices(applies, arr);
  renderSkills();
  toast(at >= 0 ? '已取消选用「' + id + '」' : '已选用「' + id + '」，解析面板默认生效');
}

function skillInline(text) {
  return esc(String(text || ''))
    .replace(/\*\*(.+?)\*\*/g, '<b>$1</b>')
    .replace(/__([A-Za-z0-9_]+)__/g, '$1')
    .replace(/`([^`]+)`/g, '$1');
}

function skillPills(items) {
  const arr = (Array.isArray(items) ? items : []).map((x) => String(x || '').trim()).filter(Boolean);
  return arr.length ? '<div class="skill-chip-row">' + arr.map((x) => '<span class="skill-pill">' + esc(x) + '</span>').join('') + '</div>' : '';
}

function skillReadable(text) {
  const lines = String(text || '').replace(/\r/g, '').split('\n');
  const out = [];
  let listTag = '';
  let listItems = [];
  const flushList = () => {
    if (listItems.length) out.push('<' + listTag + '>' + listItems.join('') + '</' + listTag + '>');
    listTag = '';
    listItems = [];
  };
  const push = (html) => { flushList(); out.push(html); };
  lines.forEach((raw) => {
    const line = String(raw || '').trim();
    if (!line) { flushList(); return; }
    const sec = line.match(/^【([^】]+)】\s*(.*)$/);
    if (sec) {
      push('<h4>' + esc(sec[1]) + '</h4>');
      if (sec[2]) push('<p>' + skillInline(sec[2]) + '</p>');
      return;
    }
    const ord = line.match(/^(\d+)[.、)]\s*(.*)$/);
    if (ord) {
      if (listTag !== 'ol') { flushList(); listTag = 'ol'; }
      listItems.push('<li>' + skillInline(ord[2]) + '</li>');
      return;
    }
    const bullet = line.match(/^[-•·]\s+(.*)$/);
    if (bullet) {
      if (listTag !== 'ul') { flushList(); listTag = 'ul'; }
      listItems.push('<li>' + skillInline(bullet[1]) + '</li>');
      return;
    }
    const principle = line.match(/^(P\d+)\s*[：:.、]?\s*(.*)$/);
    if (principle) {
      push('<div class="sr-rule"><b>' + esc(principle[1]) + '</b><span>' + skillInline(principle[2]) + '</span></div>');
      return;
    }
    const labelled = line.match(/^([^：:]{2,18})：(.+)$/);
    if (labelled) {
      push('<p><b>' + esc(labelled[1]) + '</b>：' + skillInline(labelled[2]) + '</p>');
      return;
    }
    const head = line.match(/^([^：:]{2,24})：$/);
    if (head) { push('<h4>' + esc(head[1]) + '</h4>'); return; }
    push('<p>' + skillInline(line) + '</p>');
  });
  flushList();
  return out.join('');
}

function skillCheckText(c) {
  const labels = {
    std_part_no_proc: '标准件工序',
    unit_allow: '单位白名单',
    forbid_proc: '跨品类工序',
    required_field: '必填字段',
    no_empty_name: '名称非空'
  };
  const bits = [];
  if ((c.keywords || []).length) bits.push('识别：' + c.keywords.slice(0, 8).join('、') + (c.keywords.length > 8 ? '…' : ''));
  if ((c.units || []).length) bits.push('允许单位：' + c.units.join('、'));
  if ((c.procs || []).length) bits.push('禁止工序：' + c.procs.join('、'));
  return '<span class="skill-check"><em>' + esc(labels[c.type] || c.type || '自动校验') + '</em>'
    + '<span>' + esc(c.msg || ((c.units || []).length ? '单位必须落在允许范围内' : '')) + (bits.length ? '<br>' + esc(bits.join(' · ')) : '') + '</span></span>';
}

function skillMethodHTML(sk, method, rawPrompt) {
  const m = method || {};
  const steps = (m.steps || []).filter(Boolean);
  const materials = (m.materials || []).filter(Boolean);
  const units = (m.units && typeof m.units === 'object' && !Array.isArray(m.units)) ? Object.entries(m.units) : [];
  const procs = (m.procs || []).filter(Boolean);
  const rules = (m.rules || []).filter(Boolean);
  const examples = (m.examples || []).filter(Boolean);
  const checks = (m.checks || []).filter((x) => x && (x.type || x.msg));
  const triggers = (m.triggers || []).filter(Boolean);
  const sections = (m.sections || []).filter((x) => x && (x.body || x.title));
  const role = sk.role === 'strategy' ? '解析策略' : (sk.applies === 'model3d' ? '3D 专家' : '品类专家');
  const use = sk.applies === 'model3d' ? '用于 3D 重建' : '用于解析';
  const bits = [role, use, sk.category, sk.expert ? '角色：' + sk.expert : ''].filter(Boolean);
  let html = '<div class="skill-detail">'
    + '<div class="skill-detail-top"><div class="skill-detail-ava">' + esc(sk.avatar || '技') + '</div>'
    + '<div class="skill-detail-main"><h3 class="skill-detail-name">' + esc(sk.name || sk.id || '技能') + '</h3>'
    + '<p class="skill-detail-desc">' + esc(sk.description || '') + '</p>'
    + '<div class="skill-detail-badges">' + bits.map((x) => '<span class="rule-fact">' + esc(x) + '</span>').join('')
    + (sk.tags || []).map((x) => '<span class="skill-tag">' + esc(x) + '</span>').join('') + '</div></div></div>';

  if (m.goal) {
    html += '<div class="skill-section"><div class="skill-section-head"><h4>目标</h4></div>'
      + '<div class="skill-section-box skill-goal-box"><div class="skill-goal-text">' + skillInline(m.goal) + '</div></div></div>';
  }
  if (steps.length) {
    html += '<div class="skill-section"><div class="skill-section-head"><h4>工作步骤</h4><span>' + steps.length + ' 步 · 按顺序执行</span></div>'
      + '<div class="skill-section-box"><div class="skill-step-list">'
      + steps.map((x, i) => '<div class="skill-step"><span class="skill-step-no">' + (i + 1) + '</span>'
        + '<p class="skill-step-text">' + skillInline(x) + '</p></div>').join('')
      + '</div></div></div>';
  }
  if (materials.length || units.length) {
    html += '<div class="skill-section"><div class="skill-section-head"><h4>材料与计量口径</h4></div>'
      + '<div class="skill-section-box">';
    if (materials.length) html += '<div style="font-size:10.5px;color:#64748b;font-weight:700;margin-bottom:6px">涉及材料</div>' + skillPills(materials);
    if (units.length) html += '<div style="font-size:10.5px;color:#64748b;font-weight:700;margin:10px 0 6px">单位口径</div>'
      + '<div class="skill-unit-grid">' + units.map(([k, v]) => '<div class="skill-unit-row"><b>' + esc(k) + '</b><span>' + esc(v) + '</span></div>').join('') + '</div>';
    html += '</div></div>';
  }
  if (procs.length) {
    html += '<div class="skill-section"><div class="skill-section-head"><h4>工序范围</h4><span>' + procs.length + ' 项</span></div>'
      + '<div class="skill-section-box">' + skillPills(procs) + '</div></div>';
  }
  if (rules.length) {
    html += '<div class="skill-section"><div class="skill-section-head"><h4>硬规则</h4><span>冲突时优先遵守</span></div>'
      + '<div class="skill-section-box"><div class="skill-rule-list">'
      + rules.map((x) => '<div class="skill-rule"><i>!</i><span>' + skillInline(x) + '</span></div>').join('')
      + '</div></div></div>';
  }
  if (examples.length) {
    html += '<div class="skill-section"><div class="skill-section-head"><h4>示例</h4><span>照此格式输出</span></div>'
      + '<div class="skill-section-box"><ul class="skill-example-list">'
      + examples.map((x) => '<li class="skill-example">' + skillInline(x) + '</li>').join('') + '</ul></div></div>';
  }
  if (checks.length) {
    html += '<div class="skill-section"><div class="skill-section-head"><h4>自动校验</h4><span>' + checks.length + ' 项</span></div>'
      + '<div class="skill-section-box"><div class="skill-check-list">'
      + checks.map((c) => '<div>' + skillCheckText(c) + '</div>').join('') + '</div></div></div>';
  }
  if (triggers.length) {
    html += '<div class="skill-section"><div class="skill-section-head"><h4>适用图纸</h4><span>命中任一关键词即建议启用</span></div>'
      + '<div class="skill-section-box">' + skillPills(triggers) + '</div></div>';
  }
  if (sections.length) {
    html += '<div class="skill-section"><div class="skill-section-head"><h4>方法正文</h4></div>'
      + sections.map((sec) => '<div class="skill-section-box skill-readable" style="margin-top:7px">'
        + (sec.title ? '<h4>' + esc(sec.title) + '</h4>' : '')
        + skillReadable(sec.body || '') + '</div>').join('') + '</div>';
  }
  const hasStruct = m.goal || steps.length || materials.length || units.length || procs.length
    || rules.length || examples.length || checks.length || triggers.length || sections.length;
  if (!hasStruct && rawPrompt) {
    html += '<div class="skill-section"><div class="skill-section-head"><h4>方法正文</h4></div>'
      + '<div class="skill-section-box skill-readable">' + skillReadable(rawPrompt) + '</div></div>';
  }
  if (!hasStruct && !rawPrompt) {
    html += '<div class="basic-empty">后端没有返回可展示的方法内容。</div>';
  }
  html += '<p class="skill-source-note">' + (sections.length && !steps.length ? '方法正文由后端返回的策略章节整理；' : '方法由后端结构化字段生成；')
    + '展示口径与实际下发提示词一致，不再单独显示原始代码文本。</p></div>';
  return html;
}

async function openSkillDetail(id) {
  $('#skillModalTitle').textContent = '技能 · ' + id;
  $('#skillBody').innerHTML = '<div class="basic-empty">读取中…</div>';
  $('#skillModal').classList.add('show');
  try {
    const r = await API.skillDetail(id);
    const sk = (r && r.skill) || {};
    const method = (r && r.method) || sk.method || {};
    const rawPrompt = (r && r.rendered_prompt) || sk.prompt || '';
    $('#skillModalTitle').textContent = sk.name || id;
    $('#skillBody').innerHTML = skillMethodHTML(sk, method, rawPrompt);
    $('#skillBody').scrollTop = 0;
  } catch (e) {
    $('#skillBody').innerHTML = '<div class="basic-empty">读取失败：' + esc(e.message) + '</div>';
  }
}

/* ---- 模型配置 ---- */
const cfgState = { items: [], active: '', loading: false, editing: null };

async function openCfg() {
  if (cfgState.loading) return;
  cfgState.loading = true;
  $('#cfgMeta').textContent = '读取中…';
  try {
    const r = await API.vlmModels();
    cfgState.items = (r && r.items) || [];
    cfgState.active = (r && r.active_model) || '';
    renderCfg();
  } catch (e) {
    $('#cfgMeta').textContent = '读取失败';
    toast('模型读取失败：' + e.message);
  } finally {
    cfgState.loading = false;
  }
}

function renderCfg() {
  const body = $('#cfgBody');
  if (!body) return;
  body.innerHTML = cfgState.items.length ? cfgState.items.map((x) => {
    const isActive = !!x.is_default;
    const isImage = x.kind === 'image';
    return '<tr data-id="' + esc(x.id) + '"><td>' + esc(x.name || ('模型 ' + x.id))
      + (isActive ? ' <span class="cfg-badge">生效中</span>' : '') + '</td>'
      + '<td>' + esc(x.model || '')
      + (isImage ? ' <span class="cfg-badge cfg-badge-image">图像生成</span>' : '') + '</td>'
      + '<td style="max-width:280px;overflow:hidden;text-overflow:ellipsis">' + esc(x.base_url || '') + '</td>'
      + '<td class="cfg-key">' + esc(x.has_key ? '已配置' : '未配置')
      + (x.api_key_env ? ' · env:' + esc(x.api_key_env) : '') + '</td>'
      + '<td>' + (x.is_default ? '<span class="cfg-badge">默认</span>' : '—') + '</td>'
      + '<td><div class="cfg-row-act"><button type="button" class="btn cfg-select">选用</button>'
      + '<button type="button" class="btn cfg-ping">测试</button>'
      + '<button type="button" class="btn cfg-edit">编辑</button>'
      + '<button type="button" class="btn cfg-del">删除</button></div></td></tr>';
  }).join('') : '<tr><td colspan="6"><div class="basic-empty">还没有模型配置，点「新增模型」加一套</div></td></tr>';
  $$('#cfgBody tr[data-id]').forEach((tr) => {
    const id = Number(tr.dataset.id);
    $('.cfg-select', tr).onclick = () => selectModel(id);
    $('.cfg-ping', tr).onclick = () => pingModel(id, tr);
    $('.cfg-edit', tr).onclick = () => openModelEdit(id);
    $('.cfg-del', tr).onclick = () => deleteModel(id);
  });
  $('#cfgMeta').textContent = '共 ' + cfgState.items.length + ' 套 · 当前生效 ' + (cfgState.active || '未设置');
  $('#cfgHint').textContent = '「选用」写进当前进程立即生效；「测试」只探测不写配置。图像生成模型只能测试，不能选用为图纸解析 VLM。';
}

async function selectModel(id) {
  try {
    const r = await API.vlmModelSelect(id);
    if (r && r.ok === false) throw new Error(r.error || r.msg || '切换失败');
    toast((r && r.msg) || '已切换模型');
    await openCfg();
    UPLOAD_MODELS = [];           // 上传面板下次重新拉，避免拿着旧默认
  } catch (e) {
    toast('切换失败：' + e.message);
  }
}

async function pingModel(id, tr) {
  const btn = $('.cfg-ping', tr);
  if (btn) { btn.disabled = true; btn.textContent = '测试中…'; }
  try {
    const r = await API.vlmModelPing(id);
    toast((r && (r.msg || r.detail || r.error)) || ('连通：' + JSON.stringify(r).slice(0, 90)));
  } catch (e) {
    toast('测试失败：' + e.message);
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = '测试'; }
  }
}

async function deleteModel(id) {
  const item = cfgState.items.find((x) => Number(x.id) === id);
  if (!window.confirm('删除模型「' + ((item && item.name) || id) + '」？')) return;
  try {
    await API.vlmModelDelete(id);
    toast('已删除');
    await openCfg();
  } catch (e) {
    toast('删除失败：' + e.message);
  }
}

function openModelEdit(id) {
  const item = id ? cfgState.items.find((x) => Number(x.id) === id) : null;
  cfgState.editing = item ? Number(item.id) : 0;
  $('#modelModalTitle').textContent = item ? '编辑模型 · ' + (item.name || item.model) : '新增模型';
  $('#modelFormHint').textContent = '';
  const f = [
    { f: 'name', label: '名称', value: item ? item.name || '' : '' },
    { f: 'model', label: '模型名', value: item ? item.model || '' : '', tip: '如 deepseek-v4.1-flash' },
    { f: 'base_url', label: 'Base URL', value: item ? item.base_url || '' : '' },
    { f: 'api_key', label: 'API Key', value: '', tip: item ? '留空 = 沿用库里旧值' : '也可只用环境变量' },
    { f: 'api_key_env', label: 'Key 环境变量', value: item ? item.api_key_env || '' : '' },
    { f: 'note', label: '备注', value: item ? item.note || '' : '' }
  ];
  $('#modelForm').innerHTML = f.map((x) => '<label><b>' + esc(x.label) + '</b><input type="text" data-f="'
    + x.f + '" value="' + esc(x.value) + '"></label>' + (x.tip ? '<div class="sf-note">' + esc(x.tip) + '</div>' : '')
  ).join('') + '<label><b>默认</b><input type="checkbox" data-f="is_default"'
    + (item && item.is_default ? ' checked' : '') + '> 设为默认</label>'
    + '<label><b>思考模式</b><input type="checkbox" data-f="enable_thinking"'
    + (item && item.enable_thinking ? ' checked' : '') + '> 让模型先推理再出结论</label>';
  $('#modelModal').classList.add('show');
}

async function saveModelForm() {
  const get = (f) => {
    const el = $('[data-f="' + f + '"]', $('#modelForm'));
    if (!el) return '';
    return el.type === 'checkbox' ? el.checked : String(el.value).trim();
  };
  if (!get('model') || !get('base_url')) {
    $('#modelFormHint').textContent = '模型名和 Base URL 必填';
    return;
  }
  const body = {
    id: cfgState.editing || 0,
    name: get('name'),
    model: get('model'),
    base_url: get('base_url'),
    api_key: get('api_key'),
    api_key_env: get('api_key_env'),
    note: get('note'),
    is_default: !!get('is_default'),
    enable_thinking: !!get('enable_thinking')
  };
  const btn = $('#modelSave');
  btn.disabled = true;
  try {
    const r = await API.vlmModelSave(body);
    if (r && r.ok === false) throw new Error(r.error || r.msg || '保存失败');
    $('#modelModal').classList.remove('show');
    toast((r && r.msg) || '已保存模型');
    await openCfg();
    UPLOAD_MODELS = [];
  } catch (e) {
    $('#modelFormHint').textContent = '保存失败：' + e.message;
  } finally {
    btn.disabled = false;
  }
}

/* --------------------------------------------------------------------------
   知识库：DINOv2 图像向量 + FAISS Top3 图纸检索
   后端 /api/kb/* 负责扫描、提特征、建索引、检索；前端只渲染结果。
   -------------------------------------------------------------------------- */
const KB_STATE = {
  page: 1, limit: 12, total: 0, q: '', mode: 'search',
  busy: false, pollTimer: null, status: null, categories: []
};
const KB_SOURCE_LABEL = { history: '历史解析', upload: '上传目录', manual: '手工上传' };

function kbTypeValue() {
  const el = $('#kbCategory');
  return el ? String(el.value || '').trim() : '';
}

async function kbLoadCategories() {
  try {
    const data = await request('/api/kb/categories', { timeout: 30000 });
    KB_STATE.categories = data.rows || [];
    const dl = $('#kbCategoryOptions');
    if (dl) {
      dl.innerHTML = KB_STATE.categories.map((x) => {
        const label = x.code ? x.name + ' · ' + x.code : x.name;
        return '<option value="' + esc(x.name) + '" label="' + esc(label) + '"></option>';
      }).join('');
    }
  } catch (e) {
    // 类别选项读不到不影响检索/入库，类型仍可手输。
    KB_STATE.categories = [];
  }
}

function kbSourceText(s) {
  return KB_SOURCE_LABEL[s] || '历史图纸';
}

function kbSyncButtons() {
  const busy = !!KB_STATE.busy;
  const building = !!(KB_STATE.status && KB_STATE.status.building);
  ['#kbSearchBtn', '#kbAddBtn'].forEach((sel) => {
    const el = $(sel);
    if (el) el.disabled = busy;
  });
  const rebuild = $('#kbRebuildBtn');
  if (rebuild) rebuild.disabled = busy || building;
}

function kbSetBusy(on, text) {
  KB_STATE.busy = !!on;
  kbSyncButtons();
  const hint = $('#kbHint');
  if (hint && text) hint.textContent = text;
}

function kbRenderStatus(st) {
  KB_STATE.status = st || {};
  const s = st || {};
  if ($('#kbStat')) {
    let head = '已索引 ' + (s.count || 0) + ' 张图纸图片';
    if (s.building) head = '索引构建中 ' + (s.processed || 0) + ' / ' + (s.total || 0);
    // 构建中也把三类来源显示出来，用户上传的图不会“看不见”。
    const parts = [head, '历史 ' + (s.history_count || 0),
      '手工 ' + (s.manual_count || 0), '上传 ' + (s.upload_count || 0)];
    $('#kbStat').textContent = parts.join(' · ');
  }
  if ($('#kbMeta')) {
    $('#kbMeta').textContent = s.model
      ? s.model + ' · ' + (s.dim || 384) + ' 维 · FAISS'
      : '读取索引状态…';
  }
  if ($('#kbHint')) {
    if (s.error) $('#kbHint').textContent = '索引异常：' + s.error;
    else if (s.building) $('#kbHint').textContent = '正在扫描历史图纸并提取 DINOv2 特征，完成后自动刷新…';
    else if (s.built_at) $('#kbHint').textContent = '索引构建于 ' + s.built_at + ' · 向量库 ' + (s.vector_backend || 'FAISS');
    else $('#kbHint').textContent = '还没有索引，点「重建历史索引」生成。';
  }
  kbSyncButtons();
}

function kbSchedulePoll() {
  if (KB_STATE.pollTimer) clearTimeout(KB_STATE.pollTimer);
  if (!KB_STATE.status || !KB_STATE.status.building) return;
  KB_STATE.pollTimer = setTimeout(async () => {
    try {
      const st = await request('/api/kb/status', { timeout: 30000 });
      kbRenderStatus(st);
      if (st.building) kbSchedulePoll();
      else {
        await kbLoadGallery(false);
        if (st.error) $('#kbHint').textContent = '索引异常：' + st.error;
      }
    } catch (e) {
      $('#kbHint').textContent = '读取索引状态失败：' + e.message;
      kbSchedulePoll();
    }
  }, 4000);
}

async function kbWaitReady(timeoutMs) {
  const started = Date.now();
  let st = KB_STATE.status;
  while (st && st.building) {
    if (Date.now() - started > (timeoutMs || 300000)) {
      throw new Error('索引构建耗时过长，请稍后刷新');
    }
    kbSetBusy(true, '索引构建中 ' + (st.processed || 0) + ' / ' + (st.total || 0) + '，请稍候…');
    await new Promise((r) => setTimeout(r, 3000));
    st = await request('/api/kb/status', { timeout: 30000 });
    kbRenderStatus(st);
  }
  return st;
}

async function openKnowledge() {
  kbSetBusy(false, '读取知识库状态…');
  try {
    await kbLoadCategories();
    const st = await request('/api/kb/status', { timeout: 30000 });
    kbRenderStatus(st);
    if (st.count) {
      // 重建期间也先展示现有索引里的图，避免整页空白。
      await kbLoadGallery(false);
    } else {
      $('#kbGallery').innerHTML = '<div class="kb-empty">还没有图纸图片，点「重建历史索引」或手工上传一张。</div>';
      $('#kbGalleryMeta').textContent = '0 张';
    }
    if (st.building) {
      kbSchedulePoll();
      $('#kbHint').textContent = '正在扫描历史图纸并提取 DINOv2 特征，完成后自动刷新…';
    }
  } catch (e) {
    $('#kbHint').textContent = '读取知识库失败：' + e.message;
  }
}

function kbCard(item, showScore) {
  const score = showScore && item.similarity != null
    ? '<span class="kb-score">相似度 ' + esc(item.similarity) + '%</span>'
    : '';
  const category = item.category
    ? '<span class="kb-cat">' + esc(item.category) + '</span>'
    : '<span class="kb-cat muted">未分类</span>';
  const del = '<button class="kb-del" type="button" data-kb-del="' + esc(item.id)
    + '" title="从知识库删除这张图">✕</button>';
  return '<a class="kb-card" href="' + esc(item.image_url) + '" target="_blank" rel="noopener">'
    + del
    + '<img loading="lazy" src="' + esc(item.thumb_url) + '" alt="' + esc(item.drawing_name || item.name || '') + '">'
    + '<div class="kb-card-body">'
    + '<div class="kb-card-name">' + esc(item.drawing_name || item.name || '未命名图纸') + '</div>'
    + '<div class="kb-card-sub">' + category + ' ' + esc(item.label || item.name || '') + ' · '
    + esc(kbSourceText(item.source))
    + (item.mtime ? ' · ' + esc(item.mtime) : '') + '</div>'
    + score + '</div></a>';
}

/* --------------------------------------------------------------------------
   舆情管理 · 以图搜同款（2026-11-26）
   后端 Playwright + 系统 Edge 跑各平台「以图搜图」，前端只做渲染与交互：
   平台勾选 / 图片上传（拿 token）/ 触发搜索 / 结果卡片。
   -------------------------------------------------------------------------- */
const SRC_STATE = { token: '', name: '', platforms: [], results: {}, kb: null };

async function openSourcing() {
  initSourcingEvents();
  renderSrcPlatforms();
  renderSrcResults();
  loadSrcPlatforms();                       // 不 await：面板先出来，平台清单后台填
  if (SRC_STATE.job) srcPollJob();
}

function initSourcingEvents() {
  if (initSourcingEvents.done) return;
  initSourcingEvents.done = true;
  const pick = () => $('#srcFile').click();
  $('#srcPickBtn').onclick = pick;
  $('#srcDrop').onclick = pick;
  $('#srcFile').onchange = (e) => {
    const f = (e.target.files || [])[0];
    if (f) srcUpload(f);
    e.target.value = '';
  };
  ['dragenter', 'dragover'].forEach((ev) => $('#srcDrop').addEventListener(ev, (e) => {
    e.preventDefault(); e.stopPropagation(); $('#srcDrop').classList.add('drag');
  }));
  ['dragleave', 'drop'].forEach((ev) => $('#srcDrop').addEventListener(ev, (e) => {
    e.preventDefault(); e.stopPropagation(); $('#srcDrop').classList.remove('drag');
  }));
  $('#srcDrop').addEventListener('drop', (e) => {
    const f = (e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files[0]) || null;
    if (f) srcUpload(f);
  });
  $('#srcRunBtn').onclick = srcRun;
  // 登录集中到一个按钮 + 弹窗；结果卡/结果页都不再裸跳外链
  $('#srcLoginBtn').onclick = openSrcLogin;
  $('#srcLoginClose').onclick = closeSrcLogin;
  $('#srcLoginDone').onclick = closeSrcLogin;
}

// 登录集中到一个按钮 + 弹窗：账号密码在弹窗里打开的浏览器窗口填，登录态落 profile

function openSrcLogin() {
  renderSrcLoginList();
  $('#srcLoginModal').classList.add('show');
}

function closeSrcLogin() {
  $('#srcLoginModal').classList.remove('show');
  loadSrcPlatforms();
}

function renderSrcLoginList() {
  const box = $('#srcLoginList');
  if (!box) return;
  const list = SRC_STATE.platforms;
  if (!list.length) { box.innerHTML = '<div class="src-empty">读取平台状态…</div>'; return; }
  box.innerHTML = list.map((p) => {
    const running = p.login && p.login.running;
    const dot = p.logged_in ? '<span class="src-dot ok">已登录</span>' : '<span class="src-dot no">未登录</span>';
    return '<div class="src-plat">'
      + '<div class="src-chk"><b>' + esc(p.label) + '</b>' + dot + '</div>'
      + '<button type="button" class="btn mini" data-login="' + esc(p.key) + '"' + (running ? ' disabled' : '') + '>'
      + (running ? '窗口已开…' : (p.logged_in ? '重新登录' : '打开登录窗口')) + '</button>'
      + '</div>';
  }).join('');
  Array.from(box.querySelectorAll('[data-login]')).forEach((b) => {
    b.onclick = async () => {
      const old = b.textContent;
      b.disabled = true; b.textContent = '弹出中…';
      try {
        const r = await API.sourcingLogin(b.dataset.login);
        toast(r.msg || '已弹出浏览器，登录完成后关掉窗口即可');
        $('#srcLoginHint').textContent = '窗口已打开，登录完成后关掉它，状态会自动刷新';
        setTimeout(loadSrcPlatforms, 20000);
      } catch (err) {
        toast('登录启动失败：' + err.message);
      } finally {
        b.disabled = false; b.textContent = old;
      }
    };
  });
}

async function loadSrcPlatforms() {
  try {
    const r = await API.sourcingPlatforms();
    // 默认只勾已登录的平台；未登录的不给勾（登录后下次刷新自动勾上）
    SRC_STATE.platforms = (r.items || []).map((p) => Object.assign({}, p, { on: !!p.logged_in }));
  } catch (e) {
    SRC_STATE.platforms = [];
    $('#srcStat').textContent = '平台状态读取失败：' + e.message;
  }
  renderSrcPlatforms();
}

function renderSrcPlatforms() {
  const box = $('#srcPlatforms');
  if (!box) return;
  const list = SRC_STATE.platforms;
  if (!list.length) { box.innerHTML = '<span class="src-result-hint">读取平台状态…</span>'; return; }
  // 一行 chips：勾选 + 平台名 + 登录态圆点，替代原来的四行勾选卡
  box.innerHTML = list.map((p) => {
    const dot = p.logged_in ? 'ok' : 'no';
    const job = (p.login && p.login.running) ? ' running' : '';
    const locked = !p.logged_in;
    const on = !locked && !!p.on;
    const tip = (p.logged_in ? '已登录' : '未登录：点「🔑 登录」后才能勾选')
      + (p.note ? ' · ' + p.note : '');
    return '<label class="src-pick' + (on ? ' on' : '') + (locked ? ' locked' : '') + job + '" title="' + esc(tip) + '">'
      + '<input type="checkbox" data-pick="' + esc(p.key) + '"' + (on ? ' checked' : '')
      + (locked ? ' disabled' : '') + '>'
      + '<b>' + esc(p.label) + '</b><i class="src-pick-dot ' + dot + '"></i></label>';
  }).join('');
  Array.from(box.querySelectorAll('[data-pick]')).forEach((cb) => {
    cb.onchange = () => {
      const pf = SRC_STATE.platforms.find((x) => x.key === cb.dataset.pick);
      if (pf) pf.on = cb.checked;
      cb.closest('.src-pick').classList.toggle('on', cb.checked);
    };
  });
  $('#srcStat').textContent = '已登录 ' + list.filter((p) => p.logged_in).length + '/' + list.length
    + ' · 登录态存本机';
  if ($('#srcLoginModal').classList.contains('show')) renderSrcLoginList();
  srcPollLogin();
}

// 登录窗口开着时每 6s 刷一次平台状态，用户关窗后自动变成"已登录"
let srcPollTimer = null;
function srcPollLogin() {
  if (srcPollTimer) clearTimeout(srcPollTimer);
  const running = SRC_STATE.platforms.some((p) => p.login && p.login.running);
  if (!running) return;
  srcPollTimer = setTimeout(() => { loadSrcPlatforms(); }, 6000);
}

async function srcUpload(file) {
  if (!/^image\//.test(file.type || '')) { toast('只支持图片文件'); return; }
  if (file.size > 12 * 1024 * 1024) { toast('图片超过 12MB'); return; }
  $('#srcMeta').textContent = '上传中…';
  try {
    const r = await API.sourcingUpload(file);
    SRC_STATE.token = r.token;
    SRC_STATE.name = r.name;
    const img = $('#srcQueryImg');
    if (img.dataset.localUrl) URL.revokeObjectURL(img.dataset.localUrl);
    const url = URL.createObjectURL(file);
    img.dataset.localUrl = url;
    img.src = url;
    img.title = (r.name || '图片') + ' · ' + Math.max(1, Math.round(r.bytes / 1024)) + 'KB';
    const thumb = $('#srcThumb');
    if (thumb) thumb.hidden = false;
    $('#srcMeta').textContent = '已就绪，勾平台后点「开始搜同款」';
    $('#srcRunBtn').disabled = false;
  } catch (e) {
    $('#srcMeta').textContent = '上传失败';
    toast('上传失败：' + e.message);
  }
}

async function srcRun() {
  const picks = Array.from($$('#srcPlatforms [data-pick]'))
    .filter((i) => i.checked && !i.disabled).map((i) => i.dataset.pick);
  if (!picks.length) { toast('没有已登录的平台可搜：点「🔑 登录」后再试'); return; }
  if (!SRC_STATE.token) { toast('先选择图片'); return; }
  const btn = $('#srcRunBtn');
  btn.disabled = true;
  SRC_STATE.results = {};
  SRC_STATE.kb = null;
  SRC_STATE.t0 = Date.now();
  renderSrcKb(null);
  renderSrcResults();
  $('#srcResultHint').textContent = '已提交后台任务（后台无头浏览器，不弹窗）…';
  try {
    const r = await API.sourcingStart({ token: SRC_STATE.token, platforms: picks, limit: 12, timeout: 60 });
    SRC_STATE.job = r.job_id;
    srcPollJob();
  } catch (e) {
    $('#srcResultHint').textContent = '提交失败：' + e.message;
    btn.disabled = false;
  }
}

let srcJobTimer = null;
function srcPollJob() {
  if (srcJobTimer) clearTimeout(srcJobTimer);
  const jid = SRC_STATE.job;
  if (!jid) return;
  API.sourcingJob(jid).then((j) => {
    SRC_STATE.results = j.state || {};
    SRC_STATE.kb = j.kb || null;
    renderSrcKb(SRC_STATE.kb);
    renderSrcResults();
    if (j.done) {
      SRC_STATE.job = '';
      $('#srcRunBtn').disabled = false;
      $('#srcResultHint').textContent = '完成 · 总用时 '
        + ((Date.now() - SRC_STATE.t0) / 1000).toFixed(1) + 's';
    } else {
      const running = Object.keys(SRC_STATE.results)
        .filter((k) => (SRC_STATE.results[k] || {}).running)
        .map((k) => SRC_STATE.results[k].label || k);
      $('#srcResultHint').textContent = '搜索中：' + (running.join(' / ') || '排队中');
      srcJobTimer = setTimeout(srcPollJob, 2000);
    }
  }).catch((e) => {
    $('#srcResultHint').textContent = '查询进度失败：' + e.message;
    $('#srcRunBtn').disabled = false;
  });
}

function srcImageUrl(raw) {
  let u = String(raw || '').trim();
  if (!u) return '';
  if (u.startsWith('//')) u = 'https:' + u;
  if (!/^https?:/i.test(u)) return '';
  return '/api/sourcing/img?url=' + encodeURIComponent(u);
}

// 销量显示口径：后端给精确数字，前端只做单位折算（不做统计判断）
function fmtSold(n) {
  const v = Number(n);
  if (!isFinite(v) || v < 0) return String(n);
  if (v >= 10000) return (v / 10000).toFixed(v % 10000 === 0 ? 0 : 1) + '万';
  return String(v);
}

function renderSrcKb(kb) {
  const strip = $('#srcKbStrip');
  if (!strip) return;
  const cards = $('#srcKbCards');
  const hint = $('#srcKbHint');
  if (!kb) { strip.hidden = true; cards.innerHTML = ''; hint.textContent = ''; return; }
  strip.hidden = false;
  if (kb.running) { hint.textContent = '知识库检索中…'; cards.innerHTML = ''; return; }
  const items = kb.results || [];
  if (!items.length) {
    hint.textContent = kb.ok ? '知识库里没有相似图' : (kb.error || '知识库暂不可用');
    cards.innerHTML = '';
    return;
  }
  hint.textContent = 'Top ' + items.length + (kb.model ? ' · ' + kb.model : '');
  cards.innerHTML = items.map((x) => kbCard(x, true)).join('');
  // kbCard 是知识库页共用的（那边可以懒加载）；这里首次渲染常处在滚动容器里，
  // lazy 判定不触发会让图一直空白，所以重设 src 强制立即加载。
  Array.from(cards.querySelectorAll('img')).forEach((im) => {
    const s = im.getAttribute('src');
    if (!s) return;
    im.loading = 'eager';
    im.removeAttribute('src');
    im.setAttribute('src', s);
  });
}

function renderSrcResults() {
  const box = $('#srcResults');
  if (!box) return;
  const res = SRC_STATE.results || {};
  const keys = Object.keys(res);
  if (!keys.length) {
    box.innerHTML = '<div class="src-empty"><i>🔎</i><b>还没有结果</b><span>选图 → 勾平台 → 开始搜同款</span></div>';
    return;
  }
  const stageText = {
    launch: '启动无头会话', open: '打开平台页', upload: '上传图片',
    wait: '等待结果', parse: '解析商品卡', cooldown: '平台冷却中', lock: '登录窗口占用',
  };
  const chipCls = {
    taobao: 'src-chip--taobao', jd: 'src-chip--jd',
    '1688': 'src-chip--1688', amazon: 'src-chip--amazon',
  };
  box.innerHTML = keys.map((k) => {
    const r = res[k] || {};
    const items = r.items || [];
    const label = esc(r.label || k);
    const status = r.running
      ? '搜索中…（' + esc(stageText[r.stage] || '处理中') + ' · 后台无头，不弹窗）'
      : (r.ok ? items.length + ' 条 · ' + (r.secs != null ? r.secs : '?') + 's'
              : esc(r.error || '无结果'));
    const jump = r.page_url
      ? '<button class="src-link src-page-btn" type="button" data-page="' + esc(r.page_url)
        + '" data-plat="' + esc(k) + '">平台结果页 ↗</button>'
      : '';
    const shotLink = r.shot
      ? '<a class="src-link" href="/api/sourcing/shot?token=' + encodeURIComponent(r.shot)
        + '" target="_blank" rel="noopener">平台截图 ↗</a>'
      : '';
    const head = '<div class="src-res-head"><div class="src-res-heading">'
      + '<span class="src-chip ' + (chipCls[k] || '') + '">' + label + '</span>'
      + '<b>' + label + '同款</b><span class="src-res-status">' + status + '</span></div>'
      + '<div class="src-res-links">' + jump + shotLink + '</div></div>';
    if (!items.length) {
      const empty = r.running ? '正在等待平台返回商品…' : (r.error || '没有识别到商品卡');
      return '<section class="src-res">' + head
        + '<div class="src-empty src-empty-card">' + esc(empty) + '</div></section>';
    }
    return '<section class="src-res">' + head + '<div class="src-card-grid">'
      + items.map((it, idx) => {
        const price = it.price != null
          ? '<span class="src-card-price">¥' + esc(String(it.price))
            + (it.price_max != null && Number(it.price_max) > Number(it.price) ? '<small> 起</small>' : '')
            + '</span>'
          : '<span class="src-card-price src-card-price--na">价格未取到</span>';
        const sold = it.sold_num != null
          ? '<span class="src-card-sold">已售 ' + esc(fmtSold(it.sold_num)) + '</span>'
          : (it.sold ? '<span class="src-card-sold">' + esc(it.sold) + '</span>' : '');
        const shopTxt = [it.shop, it.loc].filter(Boolean).join(' · ');
        const shop = shopTxt ? '<div class="src-card-shop">' + esc(shopTxt) + '</div>' : '';
        const media = it.img
          ? '<img src="' + esc(srcImageUrl(it.img)) + '" alt="" '
            + 'onerror="this.style.display=\'none\';this.parentElement.classList.add(\'src-img-failed\')">'
          : '<div class="src-card-noimg">暂无商品图</div>';
        return '<div class="src-card" role="button" tabindex="0" data-item="' + idx + '" data-plat="' + esc(k) + '">'
          + '<div class="src-card-media"><span class="src-card-rank">#' + (idx + 1) + '</span>'
          + media + '</div>'
          + '<div class="src-card-body"><div class="src-card-title" title="' + esc(it.title || '') + '">'
          + esc(it.title || '未命名商品') + '</div>'
          + shop
          + '<div class="src-card-foot">' + price + sold + '<span class="src-card-open">打开 ›</span></div>'
          + '</div></div>';
      }).join('') + '</div></section>';
  }).join('');
  bindSrcResultEvents();
}

function bindSrcResultEvents() {
  $$('#srcResults [data-item]').forEach((el) => {
    el.onclick = () => openSrcLink(el, el.dataset.plat, Number(el.dataset.item));
    el.onkeydown = (e) => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); el.click(); } };
  });
  $$('#srcResults [data-page]').forEach((el) => {
    el.onclick = async () => {
      try {
        const r = await API.sourcingOpen({ platform: el.dataset.plat, url: el.dataset.page });
        toast(r.msg || '已打开');
      } catch (e) { toast('打开失败：' + e.message); }
    };
  });
}

// 点卡片直接开平台原页：复用已登录 profile，省掉"先看详情再点打开"那一步
async function openSrcLink(el, plat, idx) {
  const items = ((SRC_STATE.results || {})[plat] || {}).items || [];
  const link = (items[idx] || {}).link;
  if (!link) { toast('这条没有商品链接'); return; }
  if (el.dataset.busy === '1') return;
  el.dataset.busy = '1';
  const tip = el.querySelector('.src-card-open');
  if (tip) tip.textContent = '打开中…';
  try {
    const r = await API.sourcingOpen({ platform: plat, url: link });
    toast(r.msg || '已用本机登录态打开');
  } catch (e) {
    toast('打开失败：' + (e.message || '未知原因'));
  } finally {
    delete el.dataset.busy;
    if (tip) tip.textContent = '打开 ›';
  }
}

function kbClearLocalPreview() {
  const img = $('#kbQueryImg');
  if (img && img.dataset.localUrl) {
    URL.revokeObjectURL(img.dataset.localUrl);
    delete img.dataset.localUrl;
  }
}

function kbShowLocalPreview(file) {
  const wrap = $('#kbQueryWrap');
  if (!wrap) return;
  kbClearLocalPreview();
  wrap.hidden = false;
  const img = $('#kbQueryImg');
  if (img) {
    img.src = URL.createObjectURL(file);
    img.dataset.localUrl = img.src;
  }
  $('#kbQueryName').textContent = file.name || '上传图片';
  $('#kbResultHint').textContent = '等待索引就绪…';
  $('#kbResults').innerHTML = '<div class="kb-empty">图片已读取，正在等待索引完成后检索…</div>';
}

function kbRenderResults(data) {
  const wrap = $('#kbQueryWrap');
  if (!wrap) return;
  kbClearLocalPreview();
  wrap.hidden = false;
  $('#kbQueryImg').src = data.query_preview || '';
  $('#kbQueryName').textContent = data.query_name || '上传图片';
  const results = data.results || [];
  $('#kbResultHint').textContent = results.length
    ? 'DINOv2 余弦相似度 · Top ' + results.length
    : '没有匹配结果';
  $('#kbResults').innerHTML = results.length
    ? results.map((x) => kbCard(x, true)).join('')
    : '<div class="kb-empty">没有相似图片，先重建索引或换一张图。</div>';
}

async function kbUpload(file, mode) {
  if (!file) return;
  if (!/^image\//i.test(file.type || '') && !/\.(png|jpg|jpeg|webp|bmp)$/i.test(file.name || '')) {
    $('#kbHint').textContent = '只支持 PNG / JPG / WEBP / BMP 图片';
    return;
  }
  if (KB_STATE.busy) return;
  const category = kbTypeValue();
  // ★ 2026-11-27（用户实报「点击上传加入知识库不生效」）：原来 add 模式强制
  //   先选类型，否则直接 return，图片连接口都没发；现在类型改为可选，未选类型
  //   的图先按「未分类」入库，之后可在图库卡片里补类型。
  if (mode === 'add' && !category) {
    $('#kbHint').textContent = '未选类型，将按「未分类」入库；入库后可再改类型。';
  }
  // 先本地预览，索引重建时也能看到刚选的图，避免“上传了却没反应”。
  kbShowLocalPreview(file);
  $('#kbQueryType').textContent = category ? '类型：' + category : '类型：未分类';
  try {
    kbSetBusy(true, mode === 'add' ? '正在上传并加入知识库…' : '正在提取特征并检索…');
    const st = KB_STATE.status || await request('/api/kb/status', { timeout: 30000 });
    kbRenderStatus(st);
    await kbWaitReady();
    const fd = new FormData();
    fd.append('file', file, file.name || 'upload.png');
    if (category) fd.append('category', category);
    const data = await request(mode === 'add' ? '/api/kb/upload' : '/api/kb/search', {
      method: 'POST', form: fd, timeout: 600000
    });
    kbRenderResults(data);
    if (mode === 'add' && data.added) {
      $('#kbHint').textContent = '已加入知识库：' + (data.added.drawing_name || data.added.name || '')
        + (category ? ' · ' + category : '');
      await kbLoadCategories();
      const st2 = await request('/api/kb/status', { timeout: 30000 });
      kbRenderStatus(st2);
      await kbLoadGallery(false);
    } else {
      $('#kbHint').textContent = '检索完成 · ' + (data.model || 'DINOv2') + ' + FAISS';
    }
  } catch (e) {
    $('#kbHint').textContent = (mode === 'add' ? '入库失败：' : '检索失败：') + e.message;
  } finally {
    kbSetBusy(false, $('#kbHint').textContent || '');
  }
}

async function kbLoadGallery(keepPage) {
  if (!keepPage) KB_STATE.page = 1;
  try {
    const qs = '?offset=' + ((KB_STATE.page - 1) * KB_STATE.limit)
      + '&limit=' + KB_STATE.limit + (KB_STATE.q ? '&q=' + encodeURIComponent(KB_STATE.q) : '');
    const data = await request('/api/kb/images' + qs, { timeout: 60000 });
    KB_STATE.total = data.total || 0;
    $('#kbGalleryMeta').textContent = KB_STATE.total + ' 张 · 第 ' + KB_STATE.page + ' / '
      + Math.max(1, Math.ceil(KB_STATE.total / KB_STATE.limit)) + ' 页 · 按上传时间倒序';
    $('#kbPageInfo').textContent = KB_STATE.page + ' / ' + Math.max(1, Math.ceil(KB_STATE.total / KB_STATE.limit));
    $('#kbGallery').innerHTML = (data.rows || []).length
      ? data.rows.map((x) => kbCard(x, false)).join('')
      : '<div class="kb-empty">没有匹配的图纸图片。</div>';
  } catch (e) {
    $('#kbGallery').innerHTML = '<div class="kb-empty">读取图库失败：' + esc(e.message) + '</div>';
  }
}

async function kbRebuild() {
  if (KB_STATE.busy) return;
  try {
    kbSetBusy(true, '已提交重建，正在后台扫描…');
    const data = await request('/api/kb/rebuild', { method: 'POST', timeout: 30000 });
    kbRenderStatus(data.status || {});
    kbSetBusy(false, '已提交重建，正在后台扫描…');
    kbSchedulePoll();
  } catch (e) {
    $('#kbHint').textContent = '重建失败：' + e.message;
    kbSetBusy(false, $('#kbHint').textContent);
  }
}

function kbPickFile(mode) {
  KB_STATE.mode = mode || 'search';
  const input = $('#kbFile');
  if (!input) return;
  input.value = '';
  input.click();
}

const SUBPAGES = {
  basic: { kicker: 'MASTER DATA', title: '基础数据' },
  rules: { kicker: 'SETTINGS · RULES', title: '判定规则 / 派生材料' },
  skills: { kicker: 'SETTINGS · SKILLS', title: '专家 · 技能' },
  cfg: { kicker: 'SETTINGS · MODEL', title: '模型配置' },
  knowledge: { kicker: 'SETTINGS · KNOWLEDGE', title: '知识库' },
  sourcing: { kicker: 'SETTINGS · SOURCING', title: '舆情管理 · 以图搜同款' }
};

function setTopNavActive(key) {
  $$('.navrow .navlink').forEach((a) => a.classList.remove('active'));
  const el = key === 'basic' ? $('#navBasic')
    : key === 'settings' ? $('#settingsTrigger')
      : $('#navWorkbench');
  if (el) el.classList.add('active');
}

const PANEL_OF = { basic: '#basicPanel', rules: '#rulesPanel', skills: '#skillsPanel', cfg: '#cfgPanel', knowledge: '#kbPanel', sourcing: '#sourcingPanel' };

function openSubpage(page) {
  const meta = SUBPAGES[page];
  if (!meta) return;
  $('#subpageKicker').textContent = meta.kicker;
  $('#subpageTitle').textContent = meta.title;
  const layer = $('#subpageLayer');
  layer.classList.add('show');
  layer.setAttribute('aria-hidden', 'false');
  // ★ 2026-11-25：四个子页全是工作台原生页，iframe 已删除（旧站不再被嵌入）
  Object.keys(PANEL_OF).forEach((k) => {
    const p = $(PANEL_OF[k]);
    if (p) p.hidden = k !== page;
  });
  if (page === 'basic') ensureBasic();
  else if (page === 'rules') openRules();
  else if (page === 'skills') openSkills();
  else if (page === 'cfg') openCfg();
  else if (page === 'knowledge') openKnowledge();
  else if (page === 'sourcing') openSourcing();
  document.body.classList.add('subpage-open');
  $('#navSettings').classList.remove('open');
  setTopNavActive(page === 'basic' ? 'basic' : 'settings');
}

function closeSubpage() {
  const layer = $('#subpageLayer');
  layer.classList.remove('show');
  layer.setAttribute('aria-hidden', 'true');
  document.body.classList.remove('subpage-open');
  setTopNavActive('workbench');
}

/* --------------------------------------------------------------------------
   ERP 主数据同步（口径：单位 → 分类 → 颜色 → 产品 → 部件资料 → 部件分类库 → 工序 → 物料 → 模板）
   -------------------------------------------------------------------------- */
const SYNC_KEYS = ['unit', 'sort', 'color', 'goods', 'part', 'partlib', 'proc', 'material', 'template'];
const SYNC_META = {
  unit: { name: '单位', desc: '单位别名表 + ERP 单位字典', calls: [
    { label: '单位别名表', run: (force) => request('/api/unit/sync', { method: 'POST', body: { force: !!force }, timeout: 180000 }) },
    { label: 'ERP 单位字典', run: () => request('/api/erp/sync_units', { timeout: 180000 }) }
  ] },
  sort: { name: '分类', desc: '产品类别库（按货品类型分桶：产品 / 部件 / 材料 / 外协…）', calls: [
    { label: '产品类别', run: (force) => request('/api/goods-sort/sync', { method: 'POST', body: { force: !!force }, timeout: 180000 }) }
  ] },
  color: { name: '颜色', desc: 'ERP 颜色字典（COP011_FrmClr）', calls: [
    { label: 'ERP 颜色字典', run: () => request('/api/erp/sync_colors', { timeout: 180000 }) }
  ] },
  goods: { name: '产品', desc: 'ERP 产品资料（类型 1；默认增量，Shift+点「拉取」全量补缺）', calls: [
    { label: '产品资料', run: (force) => request('/api/erp/sync_goods?goods_type=1' + (force ? '&full=1' : ''), { timeout: 180000 }) }
  ] },
  // ★ 2026-12-03（用户实报「少同步了部件资料的」）：部件资料必须单独一类。
  //   旧「产品」一步默认带 1/2/3，状态全算在产品头上，看不出部件到底拉没拉；
  //   现在按类型拆开：产品 1、部件 3、部件分类库 A，各自一行、各自留痕。
  part: { name: '部件资料', desc: 'ERP 货品类型 3（标准部件资料；默认增量补缺）', calls: [
    { label: '部件资料 3', run: () => request('/api/erp/sync_goods?goods_type=3', { timeout: 180000 }) }
  ] },
  // ★ 2026-11-27 用户实报「部件分类库拉取不到数据」：
  //   sync_goods 默认只拉 1/2/3，A（部件分类库）必须显式带 goods_type=A 才会落 other 表。
  partlib: { name: '部件分类库', desc: 'ERP 货品类型 A（标准部件以外的分类库）', calls: [
    { label: '部件分类库 A', run: () => request('/api/erp/sync_goods?goods_type=A', { timeout: 180000 }) }
  ] },
  proc: { name: '工序', desc: '工序库 + ERP 制程 / 工艺路线', calls: [
    { label: '工序库', run: (force) => request('/api/process/sync', { method: 'POST', body: { force: !!force }, timeout: 180000 }) },
    { label: 'ERP 制程', run: (force) => request('/api/routing/sync', { method: 'POST', body: { force: !!force }, timeout: 180000 }) }
  ] },
  material: { name: '物料', desc: '物料库 material_master（BOM005_RMMst；默认增量，Shift+点「拉取」强制重拉）', calls: [
    { label: '物料库', run: (force) => request('/api/material/sync', { method: 'POST', body: { force: !!force }, timeout: 180000 }) }
  ] },
  template: { name: '模板', desc: 'BOM 模板（BOM091_FrmBOMTemplateMng）', calls: [
    { label: 'BOM模板', run: (force) => request('/api/bom-template/sync', { method: 'POST', body: { force: !!force }, timeout: 180000 }) }
  ] }
};
const syncState = { busy: false, bulk: false };

function syncResultText(r) {
  if (!r) return '无返回';
  let t = r.message || r.msg || r.hint || r.error || '';
  if (r.throttled) t = '⏳ ' + (t || '操作太频繁，请稍后重试');
  if (!t) t = '完成';
  if (r.count != null) t += ' · ' + r.count + ' 条';
  else if (r.inserted != null) t += ' · 新增 ' + (r.inserted || 0) + (r.updated != null ? (' / 更新 ' + (r.updated || 0)) : '');
  // 分类同步：后端按货品类型分桶（产品/部件/材料…），前端只渲染这段文本，
  // 让用户直接看到「产品的分类到底有没有」而不是只看新增 0 条。
  if (r.by_type_text) t += '｜' + r.by_type_text;
  // ★ 2026-12-03（用户实报「前端页没法看到是那个接口」）：同步结果直接标出数据源接口，
  //   免得「拉完没价」时不知道该去查 BOM009 还是 BOM010。后端已有 source/api 字段，前端只渲染。
  const api = r.api || {};
  if (r.source) t += '｜源：' + r.source;
  if (api.return_fields) t += '｜字段：' + api.return_fields;
  if (r.stats && r.stats.price_updated != null) t += '｜带价 ' + r.stats.price_updated + ' 条';
  return t;
}
function syncOk(r) { return !!(r && r.ok !== false && !r.error && !r.throttled); }

function renderSyncRows() {
  $('#syncRows').innerHTML = SYNC_KEYS.map((k) => {
    const m = SYNC_META[k];
    return '<div class="sync-row" id="syncRow-' + k + '">'
      + '<span class="s-ico">' + (k === 'unit' ? '📏' : k === 'sort' ? '🗂' : k === 'color' ? '🎨' : k === 'goods' ? '📦' : k === 'part' ? '🔩' : k === 'partlib' ? '🧩' : k === 'proc' ? '🛠' : k === 'material' ? '🧱' : '📄') + '</span>'
      + '<div class="s-main"><b>' + esc(m.name) + '</b><span>' + esc(m.desc) + '</span></div>'
      + '<span class="s-state" id="syncState-' + k + '">待拉取</span>'
      + '<button class="btn" type="button" data-sync="' + k + '">拉取</button></div>';
  }).join('');
}

async function refreshSyncAuto() {
  const box = $('#syncAuto');
  if (!box) return;
  try {
    const st = await request('/api/erp/auto_pull/status', { timeout: 30000 });
    let s = '<b>后台自动拉取</b>：每 ' + esc(st.interval_human || '5 分钟') + '一次 · '
      + (st.enabled === false ? '<span style="color:#b45309">已停用</span>' : (st.running ? '⏳ 正在拉取中…' : '运行中'));
    s += st.last_run ? (' · 上次 <b>' + esc(st.last_run) + '</b>（成功 ' + (st.ok_count || 0) + '/' + (st.total_count || 0) + ' 项，' + (st.last_seconds || 0) + 's）') : ' · 上次：还没跑过';
    if (st.next_run) s += ' · 下次 ' + esc(st.next_run);
    if (st.last_ok === false) {
      const bad = (st.last_items || []).filter((i) => !i.ok).map((i) => i.name).join('、');
      s += '<br><span style="color:#dc2626">⚠ 上一轮失败：' + esc(bad || st.last_error || '未知') + '</span>'
        + ' <a href="javascript:void(0)" id="syncAutoLog" style="color:#2563eb">看每一步原因</a>';
    }
    box.innerHTML = s;
    const link = $('#syncAutoLog');
    if (link) link.onclick = () => { closeSyncModal(); openRunLog(); };
  } catch (e) {
    box.textContent = '后台自动拉取状态读取失败：' + ((e && e.message) || e);
  }
}

async function syncRunOne(k, force) {
  const m = SYNC_META[k];
  if (!m) return false;
  const row = $('#syncRow-' + k);
  const state = $('#syncState-' + k);
  const btn = row ? row.querySelector('[data-sync]') : null;
  if (row) row.className = 'sync-row running';
  if (btn) btn.disabled = true;
  const logs = [];
  let failed = 0;
  let skipped = 0;
  for (let i = 0; i < m.calls.length; i++) {
    const c = m.calls[i];
    if (state) state.textContent = '⏳ ' + (m.calls.length > 1 ? ((i + 1) + '/' + m.calls.length + ' · ') : '') + c.label + '…';
    try {
      const r = await c.run(force);
      const ok = syncOk(r);
      if (!ok) failed++;
      if (r && r.skipped) skipped++;
      logs.push((ok ? '✅ ' : '⚠ ') + c.label + '：' + syncResultText(r));
    } catch (e) {
      failed++;
      logs.push('❌ ' + c.label + '：' + ((e && e.message) || '请求失败'));
    }
  }
  if (row) {
    row.className = 'sync-row ' + (failed ? 'bad' : 'ok');
    row.title = logs.join('\n');
  }
  if (state) state.textContent = failed ? ('⚠ 完成 · ' + failed + ' 项失败')
    : skipped ? '⏭ 已跳过（本地已有数据）' : '✅ 完成';
  if (btn) btn.disabled = false;
  if (!syncState.bulk) {
    const msg = $('#syncMsg');
    const prefix = failed ? (failed + ' 项失败 · ') : skipped ? '已跳过：' : '已拉取：';
    if (msg) msg.textContent = prefix + m.name;
  }
  return failed === 0;
}

async function syncRunAll() {
  if (syncState.busy) { toast('⏳ 正在拉取中，请稍候'); return; }
  syncState.busy = true; syncState.bulk = true;
  const all = $('#syncAll');
  const msg = $('#syncMsg');
  if (all) { all.disabled = true; all.textContent = '⏳ 拉取中…'; }
  $$('#syncRows [data-sync]').forEach((b) => { b.disabled = true; });
  let bad = 0;
  for (let i = 0; i < SYNC_KEYS.length; i++) {
    const k = SYNC_KEYS[i];
    if (msg) msg.innerHTML = '阶段 <b>' + (i + 1) + '/' + SYNC_KEYS.length + '</b> · ' + esc(SYNC_META[k].name) + '：拉取中…';
    const ok = await syncRunOne(k);
    if (!ok) bad++;
  }
  if (msg) msg.innerHTML = bad
    ? ('⚠ 拉取结束：' + SYNC_KEYS.length + ' 类中 <b>' + bad + '</b> 类有失败，明细见各行')
    : ('✅ 全部完成（' + SYNC_KEYS.length + '/' + SYNC_KEYS.length + '）');
  toast(bad ? ('⚠ ' + bad + ' 类拉取失败，见表单明细') : '✅ ERP 主数据已按顺序拉取完成');
  $$('#syncRows [data-sync]').forEach((b) => { b.disabled = false; });
  syncState.busy = false; syncState.bulk = false;
  if (all) { all.disabled = false; all.textContent = '📥 拉取全部'; }
  refreshSyncAuto();
}

function openSyncModal() {
  if (!$('#syncRows').childElementCount) renderSyncRows();
  SYNC_KEYS.forEach((k) => {
    const row = $('#syncRow-' + k);
    const st = $('#syncState-' + k);
    if (row) { row.className = 'sync-row'; row.title = ''; }
    if (st) st.textContent = '待拉取';
  });
  const msg = $('#syncMsg');
  if (msg) msg.textContent = '尚未拉取（Shift+点「拉取」可强制全量重拉）';
  $('#syncModal').classList.add('show');
  refreshSyncAuto();
}
function closeSyncModal() { $('#syncModal').classList.remove('show'); }

/* --------------------------------------------------------------------------
   运行日志（读 /api/erp/auto_pull/status 的 last_items，失败步骤展开）
   -------------------------------------------------------------------------- */
let RUN_LOG_TIMER = null;
let RUN_LOG_BUSY = false;
let RUN_LOG_META = null;

async function loadRunLogMeta() {
  try { RUN_LOG_META = await API.logsSummary(); } catch (e) { RUN_LOG_META = null; }
}

function runLogPolicyHtml() {
  const m = RUN_LOG_META;
  if (!m) return '';
  const p = m.policy || {};
  return '<div class="run-log-policy">日志文件 ' + esc(m.total_mb || 0)
    + ' MB · 自动清理保留 ' + esc(p.retention_days || 14) + ' 天 / 上限 '
    + esc(p.max_total_mb || 100) + ' MB' + (p.auto_clean === false ? '（已关闭）' : '') + '</div>';
}

function runLogStepHtml(sp) {
  const ok = !!sp.ok;
  return '<div class="log-step ' + (ok ? 'ok' : 'err') + '">'
    + '<div class="log-step-head"><span class="log-state ' + (ok ? 'ok' : 'err') + '">' + (ok ? '✅ 成功' : '⚠ 失败') + '</span>'
    + '<b>' + esc(sp.label || '') + '</b>'
    + (sp.seconds != null ? '<span class="log-time">' + esc(sp.seconds) + 's</span>' : '')
    + (sp.count != null ? '<span class="log-time">' + esc(sp.count) + ' 条</span>' : '')
    + '</div><div class="log-msg">' + esc(sp.msg || '未返回说明') + '</div></div>';
}

function runLogGroupHtml(it) {
  const bad = !it.ok;
  const steps = Array.isArray(it.steps) ? it.steps : [];
  return '<div class="run-log-item"><div class="rl-head" data-toggle="1">'
    + '<b>' + (bad ? '⚠ ' : '✅ ') + esc(it.name || '') + '</b>'
    + '<span class="st ' + (bad ? 'bad' : 'ok') + '">' + steps.length + ' 步</span>'
    + '<span class="time">' + (it.seconds != null ? esc(it.seconds) + 's' : '') + '</span></div>'
    + '<div class="rl-body">' + (steps.length ? steps.map(runLogStepHtml).join('') : '无步骤明细') + '</div></div>';
}

async function refreshRunLog(silent) {
  const sum = $('#runLogSummary');
  const body = $('#runLogBody');
  if (!sum || !body || RUN_LOG_BUSY) return;
  RUN_LOG_BUSY = true;
  if (!RUN_LOG_META && !silent) await loadRunLogMeta();
  const keep = body.scrollTop;
  if (!silent) { sum.innerHTML = '<span>正在读取后台拉取状态…</span>'; body.innerHTML = ''; }
  try {
    const st = await request('/api/erp/auto_pull/status', { timeout: 30000 });
    const items = Array.isArray(st.last_items) ? st.last_items : [];
    const bad = items.filter((x) => !x.ok);
    const okN = items.length - bad.length;
    const badSteps = items.reduce((n, x) => n + ((x.steps || []).filter((s) => !s.ok).length), 0);
    let s = '';
    if (st.last_run) {
      s = '<div><b>上次完成：</b>' + esc(st.last_run) + (st.running ? ' <span style="color:#b45309">· 正在拉取中（下面是上一轮）</span>' : '') + '</div>';
      s += '<div>' + (bad.length ? ('<span class="bad">' + bad.length + '/' + items.length + ' 类有失败</span> · 失败步骤 ' + badSteps + ' 个') : ('全部成功 ' + okN + '/' + items.length + ' 类'))
        + ' · 耗时 ' + esc(st.last_seconds || 0) + 's' + (st.next_run ? (' · 下次 ' + esc(st.next_run)) : '') + '</div>';
      if (st.last_error) s += '<div style="color:#b91c1c">异常：' + esc(st.last_error) + '</div>';
    } else {
      s = '<div>还没有拉取记录' + (st.running ? '，后台正在跑第一轮…' : '') + '</div>';
    }
    sum.innerHTML = s + runLogPolicyHtml();
    if (!items.length) {
      body.innerHTML = '<div class="run-log-empty">还没有每一步的留痕。点右上角「⟳ 刷新」重读；若后台正在拉取，等几秒再看。</div>';
    } else {
      const ordered = items.slice().sort((a, b) => (a.ok ? 1 : 0) - (b.ok ? 1 : 0));
      body.innerHTML = ordered.map(runLogGroupHtml).join('');
    }
    body.scrollTop = keep;
  } catch (e) {
    sum.innerHTML = '<span style="color:#b91c1c">读取拉取状态失败：' + esc((e && e.message) || e) + '</span>';
  } finally {
    RUN_LOG_BUSY = false;
  }
}

function clearRunLog() {
  showConfirm({
    title: '清空日志',
    body: '将清空当前运行日志记录，并删除 logs/run、logs/parse 下的历史归档。'
      + '<br>正在写入的 web_backend.log、api_errors.log、parse_match.log 不会被删除。'
      + '<br>如果后台正在拉取，清空后新一轮结果仍会重新显示。',
    okText: '清空',
    danger: true,
    onOk: async () => {
      try {
        const r = await API.logsClear();
        if (r && r.ok === false) throw new Error(r.erp_error || '清空日志失败');
        hideConfirm();
        toast('日志已清空：删除 ' + (r.deleted || 0) + ' 个文件，释放 ' + (r.mb || 0) + ' MB');
        RUN_LOG_META = null;
        await refreshRunLog(false);
      } catch (e) {
        toast('清空日志失败：' + ((e && e.message) || e));
      }
    }
  });
}

function openRunLog() {
  $('#runLogModal').classList.add('show');
  if (RUN_LOG_TIMER) clearInterval(RUN_LOG_TIMER);
  RUN_LOG_TIMER = setInterval(() => {
    if ($('#runLogModal').classList.contains('show')) refreshRunLog(true);
  }, 5000);
  refreshRunLog(false);
}
function closeRunLog() {
  $('#runLogModal').classList.remove('show');
  if (RUN_LOG_TIMER) { clearInterval(RUN_LOG_TIMER); RUN_LOG_TIMER = null; }
}

/* --------------------------------------------------------------------------
   事件绑定 / 初始化
   -------------------------------------------------------------------------- */
function initStepRail() {
  const rail = $('#stepper');
  const toggle = $('#stepRailToggle');
  if (!rail || !toggle) return;
  let collapsed = false;
  try { collapsed = localStorage.getItem('bom.stepRailCollapsed') === '1'; } catch (e) { /* 隐私模式忽略 */ }
  const apply = (on, persist) => {
    rail.classList.toggle('collapsed', on);
    document.body.classList.toggle('rail-collapsed', on);
    toggle.setAttribute('aria-expanded', String(!on));
    toggle.title = on ? '展开步骤导航' : '收起步骤导航';
    if (persist) { try { localStorage.setItem('bom.stepRailCollapsed', on ? '1' : '0'); } catch (e) {} }
  };
  apply(collapsed, false);
  toggle.onclick = () => apply(!rail.classList.contains('collapsed'), true);
}
function bindEvents() {
  $$('.step').forEach((b) => b.onclick = () => setStep(+b.dataset.step));

  // 用户登录 / 切换用户（2026-11-25）
  const pill = $('#userPill');
  if (pill) pill.onclick = openUserModal;
  const uCancel = $('#userCancel');
  if (uCancel) uCancel.onclick = closeUserModal;
  const uLogin = $('#userLogin');
  if (uLogin) uLogin.onclick = doUserLogin;
  const uSync = $('#userSync');
  if (uSync) uSync.onclick = syncErpUsers;
  const uModal = $('#userModal');
  if (uModal) uModal.addEventListener('click', (e) => { if (e.target === e.currentTarget) closeUserModal(); });
  // 基础数据原生页（2026-11-25）
  const bAdd = $('#basicAdd'); if (bAdd) bAdd.onclick = addBasicRow;
  const bSave = $('#basicSave'); if (bSave) bSave.onclick = saveBasicRows;
  // 货品资料新增弹窗（推 ERP）
  const gCancel = $('#goodsCancel'); if (gCancel) gCancel.onclick = closeGoodsModal;
  const gPrev = $('#goodsPreview'); if (gPrev) gPrev.onclick = () => goodsSend(true);
  const gSub = $('#goodsSubmit'); if (gSub) gSub.onclick = () => goodsSend(false);
  const gModal = $('#goodsModal');
  if (gModal) gModal.addEventListener('click', (e) => { if (e.target === e.currentTarget) closeGoodsModal(); });
  const bPrev = $('#basicPrev');
  if (bPrev) bPrev.onclick = async () => {
    if (basicState.page <= 1) return;
    basicState.page -= 1;
    await loadBasicRows(basicState.key);
  };
  const bNext = $('#basicNext');
  if (bNext) bNext.onclick = async () => {
    const max = Math.max(1, Math.ceil(basicState.total / basicState.limit));
    if (basicState.page >= max) return;
    basicState.page += 1;
    await loadBasicRows(basicState.key);
  };
  const bLimit = $('#basicLimit');
  if (bLimit) bLimit.onchange = async () => {
    basicState.limit = Number(bLimit.value) || 50;
    basicState.page = 1;
    await loadBasicRows(basicState.key);
  };
  const bSys = $('#basicSys');
  if (bSys) bSys.onchange = () => renderBasicTables();
  const bQ = $('#basicQ');
  if (bQ) bQ.onkeydown = async (e) => {
    if (e.key !== 'Enter') return;
    basicState.q = bQ.value.trim();
    basicState.page = 1;
    await loadBasicRows(basicState.key);
  };
  // 只显示当前文件（按顶栏图纸上下文过滤）
  const bFileOnly = $('#basicFileOnly');
  if (bFileOnly) bFileOnly.onchange = async () => {
    basicState.fileFilter = !!bFileOnly.checked;
    basicState.page = 1;
    await loadBasicRows(basicState.key);
  };
  // 字段筛选：字段 + 值（包含匹配），支持叠加多条（AND），chips 里可逐条 × 掉
  const bFieldVal = $('#basicFieldVal');
  const applyFieldFilter = async () => {
    const sel = $('#basicFieldSel');
    const col = sel ? String(sel.value || '') : '';
    const val = bFieldVal ? String(bFieldVal.value || '').trim() : '';
    if (!col || !val) { toast('先选筛选字段并填值'); return; }
    if (basicState.filters.some((f) => f.col === col && f.val === val)) { toast('这条筛选已经加了'); return; }
    basicState.filters.push({ col, val });
    if (bFieldVal) bFieldVal.value = '';
    basicState.page = 1;
    await loadBasicRows(basicState.key);
  };
  const bFieldAdd = $('#basicFieldAdd');
  if (bFieldAdd) bFieldAdd.onclick = applyFieldFilter;
  if (bFieldVal) bFieldVal.onkeydown = async (e) => { if (e.key === 'Enter') await applyFieldFilter(); };

  const uploadInlineBtn = $('#btnUploadInline');
  if (uploadInlineBtn) uploadInlineBtn.onclick = openUpload;
  /* ★ 2026-11-28（用户口径「体检明细做成按钮弹窗，按钮要明显」）：
     明细从常驻面板收进 #healthModal；按钮在体检结论卡头，随时可打开。 */
  const healthBtn = $('#btnHealthDetail');
  if (healthBtn) healthBtn.onclick = () => {
    $('#healthModal').classList.add('show');
    // ★ 2026-11-30：① 步新上传图纸时 state.key 还是空，必须回退到 pendingUpload.key，
    //   否则弹窗永远显示「尚未选择图纸」。
    const hkey = state.key || (state.pendingUpload && state.pendingUpload.key)
      || state.qualityKey || '';
    loadManualConfirm(hkey);
  };
  const healthClose = $('#healthClose');
  if (healthClose) healthClose.onclick = () => $('#healthModal').classList.remove('show');
  const healthCloseFooter = $('#healthCloseFooter');
  if (healthCloseFooter) healthCloseFooter.onclick = () => $('#healthModal').classList.remove('show');
  /* ★ 2026-11-29：人工确认保存 / 弹窗内直接进入下一步 */
  const mcSave = $('#manualConfirmSave');
  if (mcSave) mcSave.onclick = saveManualConfirm;
  const healthNext = $('#healthNextStep');
  if (healthNext) healthNext.onclick = () => {
    $('#healthModal').classList.remove('show');
    // ★ 2026-11-30（用户实报「点击进入下一步没有进行解析」）：
    //   旧实现无论有没有上传图纸都只 setStep(n+1)，第②步永远停在「等待解析任务」。
    //   新上传图纸：直接 startParse；若检查/出图还没完，排队等它结束后自动解析。
    const pending = state.pendingUpload;
    if (pending && pending.path) {
      if (state.qualityLoading) {
        state.healthNextQueued = true;
        toast('图纸检查和出图完成后会自动进入 AI 解析');
        return;
      }
      state.healthNextQueued = false;
      startParse(pending);
      return;
    }
    if (state.data) {
      const n = Math.min(5, Math.max(2, (state.step || 1) + 1));
      if (typeof setStep === 'function') setStep(n);
      return;
    }
    toast('请先上传图纸或选择历史图纸');
    openUpload();
  };
  /* ★ 2026-11-25 用户口径「点击文件不要打开图纸，要跟点工作台一样跳当前步骤页」：
     顶栏文件块等同「BOM 工作台」——原地关子页并切回当前步骤，不再弹图纸抽屉。 */
  $('#navCurrent').onclick = () => {
    // ★ 2026-11-26：先关子页再判 key。原来 state.key 为空时直接 return，
    //   停在「基础数据」页不跳；用户要求点文件块要和点「BOM 工作台」一样先回工作台。
    closeSubpage();
    if (!state.key) { toast('请先上传图纸或选择历史图纸'); return; }
    setStep(state.step, true);
  };
  $('#settingsTrigger').onclick = (e) => {
    e.preventDefault();
    e.stopPropagation();
    $('#navSettings').classList.toggle('open');
  };
  document.addEventListener('click', (e) => {
    if (!e.target.closest('#navSettings')) $('#navSettings').classList.remove('open');
  });
  $('#navBasic').onclick = (e) => { e.preventDefault(); openSubpage('basic'); };
  $('#navSync').onclick = (e) => { e.preventDefault(); openSyncModal(); };
  // ★ 2026-11-25：顶栏「BOM 工作台」不再 href 跳转（整页刷新会把进度与表格状态全丢，
  //   用户实报「点基础数据再点工作台就重新加载」），改为原地关闭子页回到工作台。
  const _navWb = $('#navWorkbench');
  if (_navWb) _navWb.onclick = (e) => { e.preventDefault(); closeSubpage(); };
  // ★ 2026-11-27（用户口径「当前文件、当前历史放入悬浮栏位，栏位可以拖动」）：
  //   悬浮栏按住顶部握把即可拖动，位置存 localStorage；双击握把回到默认位置。
  (function initFileFloatDrag() {
    const box = $('#fileFloat');
    const grip = $('#fileFloatGrip');
    if (!box || !grip) return;
    const minBtn = $('#fileFloatMin');
    let minDragMoved = false;
    if (minBtn) {
      minBtn.addEventListener('click', (e) => {
        e.preventDefault();
        e.stopPropagation();
        if (minDragMoved) { minDragMoved = false; return; }
        const collapsed = box.classList.toggle('collapsed');
        minBtn.textContent = collapsed ? '▦' : '−';
        minBtn.title = collapsed ? '展开悬浮栏' : '收起为悬浮按钮';
        minBtn.setAttribute('aria-label', collapsed ? '展开悬浮栏' : '收起悬浮栏');
        minBtn.setAttribute('aria-expanded', String(!collapsed));
        if (!collapsed && box.style.left) {
          const r = box.getBoundingClientRect();
          apply(r.left, r.top);
        }
      });
    }
    const POS_KEY = 'bom_file_float_pos_v2';   // v2：旧版默认右上会压住流程按钮，旧坐标作废
    const apply = (x, y) => {
      const w = box.offsetWidth || 214;
      const h = box.offsetHeight || 150;
      const maxX = Math.max(8, (window.innerWidth || 1200) - w - 8);
      const maxY = Math.max(8, (window.innerHeight || 800) - h - 8);
      box.style.left = Math.round(Math.min(Math.max(8, x), maxX)) + 'px';
      box.style.top = Math.round(Math.min(Math.max(8, y), maxY)) + 'px';
      box.style.right = 'auto';
      box.style.bottom = 'auto';
    };
    try {
      const saved = JSON.parse(localStorage.getItem(POS_KEY) || 'null');
      if (saved && Number.isFinite(saved.x) && Number.isFinite(saved.y)) apply(saved.x, saved.y);
    } catch (err) { /* 坏值忽略，用默认位置 */ }
    let dragging = false, dragFromMin = false, dragMoved = false, sx = 0, sy = 0, ox = 0, oy = 0;
    const beginDrag = (e, handle, fromMin) => {
      if (fromMin && !box.classList.contains('collapsed')) return;
      dragging = true; dragFromMin = !!fromMin; dragMoved = false;
      if (fromMin) minDragMoved = false;
      try { handle.setPointerCapture(e.pointerId); } catch (err) { /* 老浏览器忽略 */ }
      const r = box.getBoundingClientRect();
      sx = e.clientX; sy = e.clientY; ox = r.left; oy = r.top;
      e.preventDefault();
    };
    const moveDrag = (e) => {
      if (!dragging) return;
      if (Math.abs(e.clientX - sx) + Math.abs(e.clientY - sy) > 3) dragMoved = true;
      apply(ox + (e.clientX - sx), oy + (e.clientY - sy));
    };
    const endDrag = () => {
      if (!dragging) return;
      dragging = false;
      const r = box.getBoundingClientRect();
      try { localStorage.setItem(POS_KEY, JSON.stringify({ x: Math.round(r.left), y: Math.round(r.top) })); } catch (err) { /* 忽略 */ }
      if (dragFromMin) {
        minDragMoved = dragMoved;
        setTimeout(() => { minDragMoved = false; }, 0);
      }
      dragFromMin = false; dragMoved = false;
    };
    grip.addEventListener('pointerdown', (e) => beginDrag(e, grip, false));
    grip.addEventListener('pointermove', moveDrag);
    grip.addEventListener('pointerup', endDrag);
    grip.addEventListener('pointercancel', endDrag);
    if (minBtn) {
      minBtn.addEventListener('pointerdown', (e) => beginDrag(e, minBtn, true));
      minBtn.addEventListener('pointermove', moveDrag);
      minBtn.addEventListener('pointerup', endDrag);
      minBtn.addEventListener('pointercancel', endDrag);
    }
    grip.addEventListener('dblclick', () => {
      box.style.left = ''; box.style.top = ''; box.style.right = ''; box.style.bottom = '';
      try { localStorage.removeItem(POS_KEY); } catch (err) { /* 忽略 */ }
    });
    window.addEventListener('resize', () => {
      if (!box.style.left) return;
      const r = box.getBoundingClientRect();
      apply(r.left, r.top);
    });
  })();
  $('#navLog').onclick = (e) => { e.preventDefault(); openRunLog(); };
  $('#settingsSync').onclick = (e) => { e.preventDefault(); $('#navSettings').classList.remove('open'); openSyncModal(); };
  $$('#settingsPanel [data-subpage]').forEach((a) => {
    a.onclick = (e) => {
      e.preventDefault();
      // 设置菜单里的「专家匹配规则」复用解析规则面板，只切换左侧选中的规则类别
      if (a.dataset.ruleCat) {
        rulesState.cat = a.dataset.ruleCat;
        openSubpage(a.dataset.subpage);
        if (a.dataset.ruleTitle) $('#subpageTitle').textContent = a.dataset.ruleTitle;
      } else {
        if (a.dataset.subpage === 'rules') rulesState.cat = 'craft_rules';
        openSubpage(a.dataset.subpage);
      }
    };
  });
  // 知识库：上传检索 / 加入知识库 / 重建索引 / 历史图库翻页
  document.addEventListener('click', async (e) => {
    const btn = e.target && e.target.closest ? e.target.closest('[data-kb-del]') : null;
    if (!btn) return;
    e.preventDefault();
    e.stopPropagation();
    if (btn.dataset.busy) return;
    btn.dataset.busy = '1';
    btn.disabled = true;
    const id = btn.dataset.kbDel;
    try {
      const r = await request('/api/kb/image/' + encodeURIComponent(id), { method: 'DELETE', timeout: 60000 });
      const card = btn.closest('.kb-card');
      if (card) card.remove();
      toast('已从知识库删除：' + (r.name || '1 张图'));
      try {
        const st = await request('/api/kb/status', { timeout: 20000 });
        kbRenderStatus(st);
        kbLoadGallery(true);
      } catch (_) { /* 状态刷新失败不影响删除结果 */ }
    } catch (err) {
      toast('删除失败：' + (err.message || '未知原因'));
    } finally {
      delete btn.dataset.busy;
      btn.disabled = false;
    }
  });
  $('#kbSearchBtn').onclick = () => kbPickFile('search');
  $('#kbAddBtn').onclick = () => kbPickFile('add');
  $('#kbRebuildBtn').onclick = kbRebuild;
  $('#kbFile').onchange = (e) => {
    const f = (e.target.files || [])[0];
    e.target.value = '';          // 清空以便再次选择同一张图，否则第二次不会触发 onchange
    if (f) kbUpload(f, KB_STATE.mode);
  };
  ['dragenter', 'dragover'].forEach((ev) => {
    $('#kbDrop').addEventListener(ev, (e) => {
      e.preventDefault(); e.stopPropagation();
      $('#kbDrop').classList.add('drag');
    });
  });
  ['dragleave', 'drop'].forEach((ev) => {
    $('#kbDrop').addEventListener(ev, (e) => {
      e.preventDefault(); e.stopPropagation();
      $('#kbDrop').classList.remove('drag');
    });
  });
  $('#kbDrop').addEventListener('drop', (e) => {
    const f = (e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files[0]) || null;
    if (f) kbUpload(f, 'search');
  });
  $('#kbDrop').onclick = () => kbPickFile('search');
  $('#kbGalleryQ').onkeydown = (e) => {
    if (e.key === 'Enter') { KB_STATE.q = e.target.value || ''; kbLoadGallery(false); }
  };
  $('#kbPrev').onclick = () => {
    if (KB_STATE.page > 1) { KB_STATE.page -= 1; kbLoadGallery(true); }
  };
  $('#kbNext').onclick = () => {
    const pages = Math.max(1, Math.ceil(KB_STATE.total / KB_STATE.limit));
    if (KB_STATE.page < pages) { KB_STATE.page += 1; kbLoadGallery(true); }
  };
  $('#subpageClose').onclick = closeSubpage;
  $('#subpageLayer').addEventListener('click', (e) => { if (e.target === e.currentTarget) closeSubpage(); });
  // 基础数据：词典 / 接口连接
  $('#glossaryQ').oninput = (e) => { glossaryState.q = e.target.value || ''; renderGlossary(); };
  $('#connRefresh').onclick = () => loadConn(true);
  $('#connTest').onclick = testErpConn;
  // 解析规则
  $('#rulesQ').oninput = (e) => { rulesState.q = e.target.value || ''; renderRules(); };
  $('#rulesQ').onkeydown = (e) => { if (e.key === 'Enter') { rulesState.q = e.target.value || ''; renderRules(); } };
  $('#rulesAdd').onclick = () => openRuleEdit(rulesState.cat, '');
  $('#rulesReset').onclick = resetRules;
  $('#ruleSave').onclick = saveRuleForm;
  $('#ruleCancel').onclick = closeRuleModal;
  $('#ruleModal').addEventListener('click', (e) => {
    if (e.target === e.currentTarget) closeRuleModal();
  });
  // 专家 · 技能
  $('#skillsQ').oninput = (e) => { skillsState.q = e.target.value || ''; renderSkills(); };
  $('#skillsScope').onchange = (e) => { skillsState.scope = e.target.value || 'all'; renderSkills(); };
  $('#skillCancel').onclick = () => $('#skillModal').classList.remove('show');
  $('#skillModal').addEventListener('click', (e) => {
    if (e.target === e.currentTarget) $('#skillModal').classList.remove('show');
  });
  // 模型配置
  $('#cfgAdd').onclick = () => openModelEdit(0);
  $('#cfgRefresh').onclick = openCfg;
  $('#modelSave').onclick = saveModelForm;
  $('#modelCancel').onclick = () => $('#modelModal').classList.remove('show');
  $('#modelModal').addEventListener('click', (e) => {
    if (e.target === e.currentTarget) $('#modelModal').classList.remove('show');
  });
  $('#syncClose').onclick = closeSyncModal;
  $('#syncModal').addEventListener('click', (e) => { if (e.target === e.currentTarget) closeSyncModal(); });
  $('#syncAll').onclick = syncRunAll;
  $('#syncRows').addEventListener('click', (e) => {
    const b = e.target.closest('[data-sync]');
    if (!b || b.disabled || syncState.busy) return;
    syncRunOne(b.dataset.sync, e.shiftKey);
  });
  $('#runLogClose').onclick = closeRunLog;
  $('#runLogRefresh').onclick = () => refreshRunLog(false);
  $('#runLogSync').onclick = () => { closeRunLog(); openSyncModal(); };
  $('#runLogClear').onclick = clearRunLog;
  $('#runLogModal').addEventListener('click', (e) => { if (e.target === e.currentTarget) closeRunLog(); });
  $('#runLogBody').addEventListener('click', (e) => {
    const h = e.target.closest('.rl-head');
    if (!h) return;
    const item = h.parentElement;
    const body = item.querySelector('.rl-body');
    if (body) body.style.display = body.style.display === 'none' ? '' : 'none';
  });
  $('#navHistory').onclick = (e) => { e.preventDefault(); openHistory(); };
  $('#btnReparse').onclick = reparseCurrentRecord;
  // ★ 2026-11-29（用户口径「把刷新按钮去掉」）：刷新按钮已从 BOM 筛选条移除；
  //   记录仍可通过左侧历史/当前文件切换重新读取，编辑中的筛选不会被动清空。
  $('#btnSaveBomBottom').onclick = () => saveBom(false);
  window.addEventListener('resize', syncBomTableHeight);
  syncBomTableHeight();
  $('#btnBomVersions').onclick = openBomVersions;
  $('#bvClose').onclick = () => $('#bomVersionsModal').classList.remove('show');
  // AI 推断行提示条 / 明细弹窗
  const _aiDropView = $('#btnAiDropView');
  if (_aiDropView) _aiDropView.onclick = openAiDropped;
  const closeAiDrop = () => $('#aiDropModal').classList.remove('show');
  const _aiDropClose = $('#aiDropClose');
  if (_aiDropClose) _aiDropClose.onclick = closeAiDrop;
  const _aiDropOk = $('#aiDropOk');
  if (_aiDropOk) _aiDropOk.onclick = closeAiDrop;
  const _aiDropModal = $('#aiDropModal');
  if (_aiDropModal) _aiDropModal.onclick = (e) => { if (e.target === e.currentTarget) closeAiDrop(); };
  $('#bvRefresh').onclick = openBomVersions;
  const closeParseLog = () => $('#parseLogModal').classList.remove('show');
  $('#btnParseLog').onclick = openParseLog;
  $('#parseLogClose').onclick = closeParseLog;
  $('#parseLogClose2').onclick = closeParseLog;
  $('#parseLogModal').onclick = (e) => { if (e.target === e.currentTarget) closeParseLog(); };
  $('#parseLogCopy').onclick = async () => {
    try {
      await navigator.clipboard.writeText($('#parseLogView').textContent || '');
      toast('日志已复制');
    } catch (_) {
      toast('复制失败，请手动选择日志文本');
    }
  };
  $('#bvCompare').onclick = () => { state.versionB = Number($('#bvB').value || 0); bvMarkActive(); runBomVersionDiff(); };
  $('#bvB').onchange = () => { state.versionB = Number($('#bvB').value || 0); bvMarkActive(); };
  $('#btnDiscardEdits').onclick = clearEdits;
  $('#btnGapFix').onclick = openGapFix;
  const _bmr = $('#bomMatchRules');
  if (_bmr) _bmr.onclick = matchBomRules;
  const _bexp = $('#btnExportBom');
  if (_bexp) _bexp.onclick = exportBomExcel;
  // ★ 2026-11-25 订单号就地保存（第③步页头 + 缺口面板共用同一份后端数据）
  const _bosBtn = $('#btnBomOrderSave');
  if (_bosBtn) _bosBtn.onclick = saveBomOrderNo;
  const _bosInput = $('#bomOrderNo');
  if (_bosInput) {
    _bosInput.onkeydown = (e) => { if (e.key === 'Enter') { e.preventDefault(); saveBomOrderNo(); } };
  }
  // ★ 2026-11-30（用户口径「test1 改成 test 保存不成功，前端这两个都给按钮触发保存」）：
  //   第④步订单 BOM 面板也补一个保存按钮；与第③步共用 setOrderNo，不再只在写入时顺带保存。
  const _gosBtn = $('#btnGenOrderSave');
  if (_gosBtn) _gosBtn.onclick = saveBomOrderNo;
  const _gosInput = $('#orderNo');
  if (_gosInput) {
    _gosInput.onkeydown = (e) => { if (e.key === 'Enter') { e.preventDefault(); saveBomOrderNo(); } };
  }
  $('#btnGapFixLog').onclick = openGapFixLogs;
  const _gapErpLogBtn = $('#btnGapErpLog');
  if (_gapErpLogBtn) _gapErpLogBtn.onclick = openGapErpLogs;
  syncGapErpLogButton();
  // ★ 2026-12-03：③页结构确认卡页切换（BOM / BOR）
  const tabs = $('#bomViewTabs');
  if (tabs) {
    tabs.addEventListener('click', (e) => {
      const b = e.target.closest('[data-bom-view]');
      if (!b) return;
      setBomView(b.dataset.bomView);
    });
  }
  // ★ 2026-12-03 晚（用户口径「与BOM同步删除，我点保存BOR就同步了」）：
  //   「⟳ 与BOM同步」按钮与 borSync() 已删，保存即按 BOM 对齐。
  const _borSave = $('#btnBorSave');
  if (_borSave) _borSave.onclick = borSave;
  const _borCollapse = $('#btnBorCollapse');
  if (_borCollapse) _borCollapse.onclick = () => {
    const d = state.bor.data;
    state.bor.collapsed.clear();
    const walk = (n) => {
      if ((n.kids || []).length) state.bor.collapsed.add('g:' + (n.goods || ''));
      (n.children || []).forEach((m) => {
        if (m._mk && (m.children || []).length) state.bor.collapsed.add('m:' + m._mk);
      });
      (n.kids || []).forEach(walk);
    };
    ((d && d.tree) || []).forEach(walk);
    borApplyFold();
  };
  const _borExpand = $('#btnBorExpand');
  if (_borExpand) _borExpand.onclick = () => {
    state.bor.collapsed.clear();
    borApplyFold();
  };
  // ★ 2026-12-03（用户口径「加工制程和工序只能在 BOR 添加」）：加行先在页面上摆出空行，
  //   点「💾 保存BOR」一次性落库（id=0 → 后端写 manual 行）。前端不写库。
  // ★ 2026-12-05（Excel 多维树表）：事件整表挂 #borSheet —— 折叠（重算合并）、
  //   删工序 / 删制程、点行选中都在这里；行身份用 data-mk / data-pk。
  const _borSheet = $('#borSheet');
  if (_borSheet) {
    _borSheet.addEventListener('click', (e) => {
      const tog = e.target.closest('[data-bor-toggle]');
      if (tog) {
        const fk = tog.getAttribute('data-bor-toggle') || '';
        if (state.bor.collapsed.has(fk)) state.bor.collapsed.delete(fk);
        else state.bor.collapsed.add(fk);
        borApplyFold();
        return;
      }
      // ★ 2026-12-05（用户口径「右边冻结操作栏+工序的按钮，与 BOM 表格一致」）：
      //   行内直接加行 —— 制程行/工序行「＋工序」往本制程追加一道空工序；
      //   没有制程的货品行「＋制程」先起一道空制程（名字在下拉里选）。
      const addProc = e.target.closest('[data-bor-add-proc]');
      if (addProc) { _borAddProcRow(addProc.getAttribute('data-bor-add-proc') || ''); return; }
      const addMr = e.target.closest('[data-bor-add-mr]');
      if (addMr) { _borAddMrRow(addMr.getAttribute('data-bor-add-mr') || ''); return; }
      // × 删工序：按 pk 定位 tree 节点（新增行 id=0 也不会误删）
      const delProc = e.target.closest('[data-bor-del]');
      if (delProc) {
        borSyncDom();
        const idx = borNodeIndex();
        const pk = delProc.getAttribute('data-bor-del') || '';
        const node = idx.byPk[pk];
        const m = idx.byMk[pk.split('\u0001').slice(0, -1).join('\u0001')];
        if (node && m) {
          if (Number(node.id || 0) > 0) state.bor.del.add(Number(node.id));
          m.children = (m.children || []).filter((x) => x !== node);
          const rows = (state.bor.data && state.bor.data.flat) || [];
          state.bor.data.flat = rows.filter((r) => r.pk !== pk);
          renderBorStructure(state.bor.data);
        }
        return;
      }
      // × 删制程：整道制程连同它的工序一起摘掉
      const delMr = e.target.closest('[data-bor-del-mr]');
      if (delMr) {
        borSyncDom();
        const idx = borNodeIndex();
        const mk = delMr.getAttribute('data-bor-del-mr') || '';
        const m = idx.byMk[mk];
        if (!m) return;
        (m.children || []).forEach((p) => {
          if (Number(p.id || 0) > 0) state.bor.del.add(Number(p.id));
        });
        if (Number(m.id || 0) > 0) state.bor.del.add(Number(m.id));
        const g = idx.byG[String(m.goods || '')];
        if (g) g.children = (g.children || []).filter((x) => x !== m);
        const rows = (state.bor.data && state.bor.data.flat) || [];
        state.bor.data.flat = rows.filter((r) => r.mk !== mk);
        if (state.bor.selM === mk) state.bor.selM = '';
        renderBorStructure(state.bor.data);
        return;
      }
      if (e.target.closest('input,button,select,textarea,label,a')) return;
      // 点行选中：点货品格 → 选货品；点其余格 → 选它所在的那道制程
      const tr = e.target.closest('#borTbody tr');
      if (!tr) return;
      borSyncDom();
      const gk = tr.getAttribute('data-g') || '';
      const mk = tr.getAttribute('data-mk') || '';
      const onGoodsCell = !!e.target.closest('.bor-g-cell');
      if (gk) state.bor.selG = gk;
      state.bor.selM = (mk && !onGoodsCell) ? mk : '';
      renderBorStructure(state.bor.data);
    });
    /* 新增制程选完名字：写回数据（连 ERP 码一起）+ 重渲染，工序候选按这道制程重算。 */
    _borSheet.addEventListener('change', (e) => {
      const el = e.target.closest('[data-bor-f="mr_name"]');
      if (!el) return;
      const m = borNodeIndex().byMk[el.getAttribute('data-mk') || ''];
      if (!m) return;
      m.mr_name = String(el.value || '').trim();
      const op = el.selectedOptions && el.selectedOptions[0];
      if (op && op.dataset) m.mr = String(el.value ? (op.dataset.mr || '') : '');
      renderBorStructure(state.bor.data);
    });
  }
  /* 新增行必须同时补进 flat，否则后端下一次下发前页面看不到它。
     位置：该货品最后一行之后 / 该制程最后一行之后；行键用 #localN（保存落库后换真键）。 */
  const _borFlatInsertAfter = (pred, row) => {
    const d = state.bor.data;
    if (!d) return;
    d.flat = d.flat || [];
    let at = -1;
    d.flat.forEach((r, i) => { if (pred(r)) at = i; });
    d.flat.splice(at + 1, 0, row);
  };
  const _borLocalKey = () => {
    state.bor.localSeq = (state.bor.localSeq || 0) + 1;
    return '#local' + state.bor.localSeq;
  };
  /* ★ 2026-12-05 晚（用户口径「操作栏进行操作，新增加工制程同时可以加工序，
       本质是选工序带出来制程」）：一次点击落成「制程 + 工序」两行。
       制程能复用就复用（同货品下已有同类别制程），没有再新建 ——
       连续加同一工段的第二、第三道工序，只会往同一道制程里追加，不会重复建制程。 */
  const _borAddByProc = async () => {
    const gk = String((($('#borGoodsSel') || {}).value) || state.bor.selG || '');
    const proc = String((($('#borProcSel') || {}).value) || '').trim();
    if (!gk) { toast('先在操作栏里选一个货品'); return; }
    if (!proc) { toast('先在操作栏里选一道工序'); return; }
    const g = borNodeIndex().byG[gk];
    if (!g) { toast('这个货品不在当前 BOR 树里，刷新后重试'); return; }
    if (g.material) { toast('材料行不挂加工制程'); return; }
    await ensureBorRefs();     // 首次没拉到主数据时在这里补，否则类别反查为空
    borSyncDom();
    const cat = borProcCatOf(proc);
    const kids = (g.children = g.children || []);
    // ① 同类别制程已存在 → 挂到它下面
    let m = cat ? kids.find((x) => borMrTail(x.mr_name) === cat) : null;
    // ② 归不到类别的工序（主数据没归制程）→ 落到「默认制程」，没有才新建
    if (!m && !cat) m = kids.find((x) => borMrTail(x.mr_name) === '默认');
    if (!m) {
      const cand = (cat && borMrCands().find((c) => borMrTail(c[0]) === cat)) || ['', ''];
      const nmk = gk + '\u0001' + _borLocalKey();
      m = {
        id: 0, goods: g.goods, mr: cand[1] || '',
        mr_name: cand[0] || (cat ? cat + '工段' : '默认制程'),
        mr_seq: kids.length + 1, unit_price: 0, enabled: true, children: [], _mk: nmk,
      };
      kids.push(m);
    }
    const mk = String(m._mk || '');
    m.children = m.children || [];
    const pk = mk + '\u0001' + _borLocalKey();
    m.children.push({ id: 0, seq: m.children.length + 1, times: 1, unit_price: 0, enabled: true, note: '', proc: proc, _pk: pk });
    _borFlatInsertAfter((r) => r.mk === mk, {
      kind: 'proc', g: gk, m: mk, mk: mk, pk: pk, level: Number(g.level || 0),
      goods_key: gk, goods_name: g.goods_name || '', spec: g.spec || '',
      qty: g.qty, mat: g.mat || '', is_product: !!g.is_product,
      mr: m.mr || '', mr_name: m.mr_name || '', mr_price: m.unit_price || 0, mr_amount: m.amount || 0,
      mid: m.id || 0, seq: m.children.length, seq_raw: m.children.length, prc: '',
      proc: proc, times: 1, unit_price: 0, amount: 0, note: '', enabled: true, status: '',
      stale: false, push: false, id: 0, proc_id: null,
    });
    state.bor.selG = gk;
    state.bor.selM = mk;
    state.bor.collapsed.delete('g:' + gk);
    state.bor.collapsed.delete('m:' + mk);
    renderBorStructure(state.bor.data);
    toast('已加到「' + (m.mr_name || '默认制程') + '」：' + proc + '（保存BOR 才落库）');
  };
  /* ★ 2026-12-05（用户口径「右边冻结操作栏+工序的按钮」）：行内加行，两个薄函数。
     只做「往 tree 挂节点 + 往 flat 插一行」，剩下的重渲染/合并/顺序号都走既有链路；
     不另造保存逻辑 —— 落库仍然是顶部的「保存BOR」一条路。 */
  const _borAddProcRow = (mk) => {
    borSyncDom();
    const idx = borNodeIndex();
    const m = idx.byMk[mk];
    if (!m) return;
    const gk = String(m.goods || '');
    const g = idx.byG[gk] || {};
    m.children = m.children || [];
    const pk = mk + '\u0001' + _borLocalKey();
    m.children.push({ id: 0, seq: m.children.length + 1, times: 1, unit_price: 0,
                      enabled: true, note: '', proc: '', _pk: pk });
    // 有了真制程，原来那行「这道货品还没有加工制程」的空壳要让位，否则同一货品出现两段
    const _d = state.bor.data;
    if (_d && _d.flat) _d.flat = _d.flat.filter((r) => !(r.kind === 'goods' && String(r.g) === gk));
    _borFlatInsertAfter((r) => r.mk === mk, {
      kind: 'proc', g: gk, m: mk, mk: mk, pk: pk, level: Number(g.level || 0),
      goods_key: gk, goods_name: g.goods_name || '', spec: g.spec || '', qty: g.qty,
      mat: g.mat || '', is_product: !!g.is_product,
      mr: m.mr || '', mr_name: m.mr_name || '', mr_price: m.unit_price || 0, mr_amount: m.amount || 0,
      mid: m.id || 0, seq: m.children.length, seq_raw: m.children.length, prc: '',
      proc: '', times: 1, unit_price: 0, amount: 0, note: '', enabled: true, status: '',
      stale: false, push: false, id: 0, proc_id: null,
    });
    state.bor.selG = gk;
    state.bor.selM = mk;
    state.bor.collapsed.delete('g:' + gk);
    state.bor.collapsed.delete('m:' + mk);
    renderBorStructure(state.bor.data);
    toast('已加一行工序，选好工序名后点「保存BOR」');
  };
  const _borAddMrRow = (gk) => {
    borSyncDom();
    const g = borNodeIndex().byG[gk];
    if (!g) return;
    if (g.material) { toast('材料行不挂加工制程'); return; }
    g.children = g.children || [];
    const mk = gk + '\u0001' + _borLocalKey();
    g.children.push({ id: 0, goods: g.goods, mr: '', mr_name: '',
                      mr_seq: g.children.length + 1, unit_price: 0, enabled: true,
                      children: [], _mk: mk });
    _borAddProcRow(mk);        // 制程格与工序格一起出现，选完制程名工序下拉就按它过滤
  };
  const _addByProcBtn = $('#btnBorAddByProc');
  if (_addByProcBtn) _addByProcBtn.onclick = _borAddByProc;
  const _borGoodsSel = $('#borGoodsSel');
  if (_borGoodsSel) _borGoodsSel.onchange = () => {
    state.bor.selG = String(_borGoodsSel.value || '');
    state.bor.selM = '';
    if (state.bor.selG) state.bor.collapsed.delete('g:' + state.bor.selG);
    renderBorStructure(state.bor.data);
  };
  const _borProcSel = $('#borProcSel');
  if (_borProcSel) _borProcSel.onchange = () => {
    const btn = $('#btnBorAddByProc');
    if (btn) btn.disabled = !String(_borProcSel.value || '');
  };
  $('#gapFixLogBtn').onclick = openGapFixLogs;
  $('#gapFixLogClose').onclick = () => $('#gapFixLogModal').classList.remove('show');
  $('#gapFixLogRefresh').onclick = loadGapFixLogs;
  $('#gapFixLogModal').addEventListener('click', (e) => { if (e.target === e.currentTarget) $('#gapFixLogModal').classList.remove('show'); });
  const _gapErpLogModal = $('#gapErpLogModal');
  if (_gapErpLogModal) {
    $('#gapErpLogClose').onclick = () => _gapErpLogModal.classList.remove('show');
    $('#gapErpLogClear').onclick = () => {
      if (!state.key) return;
      try { localStorage.removeItem(gapErpLogsKey(state.key)); } catch (e) { /* ignore */ }
      renderGapErpLogs([]);
      syncGapErpLogButton();
    };
    _gapErpLogModal.addEventListener('click', (e) => {
      if (e.target === e.currentTarget) _gapErpLogModal.classList.remove('show');
    });
  }
  // 分类汇总面板（后端算好的 stats_cat，只渲染）
  // ★ 2026-11-27（用户口径「分类汇总按钮删除，里面的全部/部件/材料/工序按钮也删除」）：
  //   面板内不再有页签组，也不再绑页签事件 —— 分类完全由上方筛选条决定，
  //   点「全部」即复位筛选并回树表（见 filter-chip 的绑定）。
  const _bstModal = $('#bomStatsModal');
  // 缺口面板「新增物料」小表单
  const _mcClose = $('#matCreateClose');
  if (_mcClose) _mcClose.onclick = () => $('#matCreateModal').classList.remove('show');
  const _mcCancel = $('#matCreateCancel');
  if (_mcCancel) _mcCancel.onclick = () => $('#matCreateModal').classList.remove('show');
  const _mcSave = $('#matCreateSave');
  if (_mcSave) _mcSave.onclick = saveMatCreate;
  const _mcModal = $('#matCreateModal');
  if (_mcModal) _mcModal.addEventListener('click', (e) => { if (e.target === _mcModal) _mcModal.classList.remove('show'); });
  // 缺口面板「新增部件」小表单（2026-11-28）
  const _pcClose = $('#partCreateClose');
  if (_pcClose) _pcClose.onclick = () => $('#partCreateModal').classList.remove('show');
  const _pcCancel = $('#partCreateCancel');
  if (_pcCancel) _pcCancel.onclick = () => $('#partCreateModal').classList.remove('show');
  const _pcSave = $('#partCreateSave');
  if (_pcSave) _pcSave.onclick = savePartCreate;
  const _pcModal = $('#partCreateModal');
  if (_pcModal) _pcModal.addEventListener('click', (e) => { if (e.target === _pcModal) _pcModal.classList.remove('show'); });
  // ★ 2026-11-27：缺口面板的「只看缺口」切换按钮已按用户口径删除（按分类展示全部字段），
  //   state.gapFix.mode 固定为 all，这里不再绑事件。
  const _gfm = $('#gapFixMode');
  if (_gfm) _gfm.onclick = () => {
    const fix = state.gapFix;
    if (!fix) return;
    fix.mode = fix.mode === 'all' ? 'gap' : 'all';
    renderGapFix();
  };
  $('#bomSearch').addEventListener('input', (e) => {
    state.query = e.target.value || '';
    const tree = $('#bomTreeSearch');
    if (tree && tree.value !== state.query) tree.value = state.query;
    renderBomTable();
  });
  $('#bomTreeSearch').addEventListener('input', (e) => {
    state.query = e.target.value || '';
    const main = $('#bomSearch');
    if (main && main.value !== state.query) main.value = state.query;
    renderBomTable();
  });
  $('#btnTreeCollapse').onclick = () => {
    state.rows.forEach((r) => { if (r.hasChildren) state.collapsed.add(r.rid); });
    renderBomTable();
  };
  $('#btnTreeFoldSel').onclick = () => {
    if (!state.selectedRow) { toast('先在表格里选中一行'); return; }
    const row = state.rows.find((r) => r.rid === state.selectedRow);
    if (!row || !row.hasChildren) { toast('选中行没有下级'); return; }
    state.collapsed.add(row.rid);
    renderBomTable();
  };
  $('#btnTreeResetCols').onclick = () => {
    const sc = $('#bomTableScroll');
    if (sc) sc.scrollLeft = 0;
    toast('列序已恢复默认（名称 → 操作），横向滚动回到首列');
  };
  $('#btnTreeFull').onclick = toggleBomFull;
  $('#btnBomFullExit').onclick = closeBomFull;
  const _addHost = () => state.rows.find((r) => r.node && r.rid === state.selectedRow)
    || state.rows.find((r) => r.node && r.node.type === 'product');
  $('#btnTreeAddMat').onclick = () => {
    const p = _addHost();
    if (!p) { toast('当前没有产品行，先选择一张图纸'); return; }
    addPartUnderRow(p, 'mat');
  };
  $('#btnTreeAddAsm').onclick = () => {
    const p = bomProductRow();
    if (!p) { toast('当前没有产品行，先选择一张图纸'); return; }
    addAsmUnderRow(p, {});
  };
  $$('.filter-chip').forEach((c) => c.onclick = () => {
    const f = c.dataset.filter;
    state.filter = f;
    $$('.filter-chip').forEach((x) => x.classList.toggle('on', x === c));
    // ★ 2026-11-27（用户口径「产品筛选出来，下面那块以前的树表要删掉」）：
    //   产品 / 部件 / 材料 / 工序 四个筛选**不再渲染树表**，直接进分类汇总面板；
    //   只有「全部」才渲染树表并关掉汇总 —— 否则面板下面会残留一行旧的树表页面。
    if (['product', 'assembly', 'material', 'proc'].indexOf(f) >= 0) {
      openBomStats(f);
      return;
    }
    renderBomTable();
    closeBomStats();
  });

  $('#bomTbody').addEventListener('click', (e) => {
    const drawNo = e.target.closest('[data-drawing-jump]');
    if (drawNo) { jumpToDrawing(drawNo.dataset.drawingJump); return; }
    const drawEdit = e.target.closest('[data-drawing-edit]');
    if (drawEdit) { startDrawingEdit(drawEdit.dataset.drawingEdit); return; }
    const partOpen = e.target.closest('[data-part-open]');
    if (partOpen) {
      openPartPicker(partOpen.dataset.partOpen);
      return;
    }
    const matOpen = e.target.closest('[data-mat-open]');
    if (matOpen) {
      openMaterialPicker('table', matOpen.dataset.matOpen);
      return;
    }
    const procOpen = e.target.closest('[data-proc-open]');
    if (procOpen) {
      const row = state.rows.find((r) => r.rid === procOpen.dataset.procOpen);
      if (row) openProcessModal(row, false);
      return;
    }
    const op = e.target.closest('.row-op[data-op]');
    if (op) {
      const row = state.rows.find((r) => r.rid === op.dataset.rid);
      if (!row) return;
      state.selectedRow = row.rid;
      $$('#bomTbody tr').forEach((tr) => tr.classList.toggle('selected', tr.dataset.rid === row.rid));
      if (op.dataset.op === 'addAsm') { addAsmUnderRow(row, {}); return; }
      if (op.dataset.op === 'addMat') { addPartUnderRow(row, 'mat'); return; }
      if (op.dataset.op === 'addPart') { addPartUnderRow(row, 'part'); return; }
      if (op.dataset.op === 'addProc') { gotoBorAddMr(row); return; }
      if (op.dataset.op === 'addFeed') { addFeedToRow(row); return; }
      if (op.dataset.op === 'del') { deleteRow(row); return; }
      if (op.dataset.op === 'fold') { toggleCollapse(row.rid); return; }
      if (op.dataset.op === 'gap') { openGapFix(); return; }
      if (op.dataset.op === 'draw') { openDrawingDrawer(); return; }
      if (op.dataset.op === 'edit') {
        const input = page_input(row.rid);
        if (input) { input.focus(); input.select(); }
        else openGapFix();
        return;
      }
    }
    const toggle = e.target.closest('.level-toggle[data-toggle]');
    if (toggle) { toggleCollapse(toggle.dataset.toggle); return; }
    const fix = e.target.closest('.gap-link[data-fix]');
    if (fix) { openGapFix(); return; }
    const tr = e.target.closest('#bomTbody tr[data-rid]');
    if (tr && !e.target.closest('input,select,button')) {
      state.selectedRow = tr.dataset.rid;
      $$('#bomTbody tr').forEach((x) => x.classList.toggle('selected', x === tr));
    }
  });
  $('#bomTbody').addEventListener('input', (e) => {
    const inp = e.target.closest('.cell-input[data-edit]');
    if (!inp) return;
    const row = state.rows.find((r) => r.rid === inp.dataset.rid);
    if (!row) return;
    const field = inp.dataset.edit;
    const v = inp.value;
    /* 统一走 setEdit：部件行可能落在 state.parts，装配行落在 state.assemblies，
       名称还要同步下级 parent；旧 handler 只找 findPart，装配行永远改不了。 */
    if (!setEdit(row, field, v)) return;
    const ed = state.edits.get(row.rid);
    const changed = !!(ed && Object.prototype.hasOwnProperty.call(ed.fields, field));
    const productManual = row.node && (row.node.type === 'product' || row.node.kind === 'product')
      && field === 'erp_material_code' && !ed && state.productDirty;
    inp.classList.toggle('changed', changed || productManual);
  });
  $('#bomTbody').addEventListener('change', (e) => {
    const sel = e.target.closest('.cell-select[data-edit]');
    if (!sel) return;
    const row = state.rows.find((r) => r.rid === sel.dataset.rid);
    if (!row) return;
    if (!setEdit(row, sel.dataset.edit, sel.value)) return;
    renderBomTable();
  });
  $('#bomTbody').addEventListener('keydown', (e) => {
    if (e.target.classList.contains('cell-input') && e.key === 'Enter') e.target.blur();
  });

  $('#uploadDrop').onclick = () => $('#uploadFile').click();
  $('#uploadFile').onchange = (e) => chooseUploadFile(e.target.files && e.target.files[0]);
  $('#uploadDrop').ondragover = (e) => { e.preventDefault(); e.currentTarget.style.borderColor = '#a9c5ff'; };
  $('#uploadDrop').ondragleave = (e) => { e.currentTarget.style.borderColor = ''; };
  $('#uploadDrop').ondrop = (e) => {
    e.preventDefault();
    e.currentTarget.style.borderColor = '';
    chooseUploadFile(e.dataTransfer.files && e.dataTransfer.files[0]);
  };
  const uploadCloseBtn = $('#uploadClose');
  if (uploadCloseBtn) uploadCloseBtn.onclick = closeUpload;
  $('#uploadCancel').onclick = () => { UPLOAD_AUTO_SEQ += 1; closeUpload(); };
  $('#uploadConfirm').onclick = confirmUpload;
  $('#uploadMode').onchange = () => {
    UPLOAD_MATCH = null;
    UPLOAD_MATCH_SEQ += 1;
    refreshUploadAuto();
  };
  $('#uploadModel').onchange = async (e) => {
    const id = e.target.value;
    if (!id) return;
    try {
      const r = await API.vlmModelSelect(id);
      if (r && r.ok === false) throw new Error(r.error || r.msg || '切换失败');
      const picked = UPLOAD_MODELS.find((x) => String(x.id) === String(id));
      if (picked) UPLOAD_ACTIVE_MODEL = picked.model || UPLOAD_ACTIVE_MODEL;
      toast('✅ 已切换模型：' + (r && r.name ? r.name : id) + '（下次解析生效）');
    } catch (err) {
      toast('模型切换失败：' + err.message);
    }
  };

  $('#historyTbody').addEventListener('click', (e) => {
    const tr = e.target.closest('tr[data-name]');
    if (!tr) return;
    state.selectedHistory = tr.dataset.name;
    $$('#historyTbody tr').forEach((x) => x.classList.toggle('sel', x === tr));
    $('#historyConfirm').disabled = false;
    const del = $('#historyDelete');
    if (del) del.disabled = false;
  });
  $('#historyTbody').addEventListener('dblclick', (e) => {
    const tr = e.target.closest('tr[data-name]');
    if (!tr) return;
    state.selectedHistory = tr.dataset.name;
    openSelectedHistory();
  });
  $('#historyClose').onclick = closeHistory;
  $('#historyCancel').onclick = closeHistory;
  $('#historyConfirm').onclick = openSelectedHistory;
  $('#historyDelete').onclick = async () => {
    const name = state.selectedHistory;
    if (!name) { toast('先选一条历史记录'); return; }
    if (!window.confirm('删除历史记录「' + name + '」？数据库里的解析结果会一并删除，不能恢复。')) return;
    try {
      await API.deleteRecord(name);
      toast('已删除：' + name);
      state.selectedHistory = '';
      if (state.key === name) {
        state.key = '';
        state.data = null;
        state.rows = [];
        state.quality = null;
        state.qualityData = null;
        renderTopContext();
        renderStep1();
        renderBomSummary();
        renderBomTable();
        setStep(1, true);
      }
      await loadHistory();
    } catch (e) {
      toast('删除失败：' + e.message);
    }
  };
  $('#historyPurge').onclick = async () => {
    const olds = state.history.filter((r) => r.old);
    if (!olds.length) { toast('没有 7 天前的旧记录'); return; }
    if (!window.confirm('清理 ' + olds.length + ' 条 7 天前的旧解析记录？删除后不能恢复。')) return;
    let done = 0, failed = 0;
    for (const r of olds) {
      try {
        await API.deleteRecord(historyName(r));
        done++;
      } catch (_) {
        failed++;
      }
    }
    state.selectedHistory = '';
    toast('旧记录已清理：成功 ' + done + ' 条' + (failed ? '，失败 ' + failed + ' 条' : ''));
    await loadHistory();
  };

  $('#gapFixClose').onclick = closeGapFix;
  $('#gapFixCancel').onclick = closeGapFix;
  $('#gapFixConfirm').onclick = confirmGapFix;
  $('#gapFixMode').addEventListener('click', (e) => {
    const b = e.target.closest('[data-gap-mode]');
    if (!b) return;
    switchGapFixMode(b.getAttribute('data-gap-mode'));
  });
  $('#gapFixBody').addEventListener('click', (e) => {
    const erpOpen = e.target.closest('[data-erp-open]');
    if (erpOpen) {
      const rid = erpOpen.dataset.erpOpen || '';
      if (rid) {
        const row = ((state.gapFix && state.gapFix.rows) || []).find((r) => r.rid === rid);
        if (row && isGapMaterialRow(row.node)) openMaterialPicker('gap-code', rid);
        else openPartPicker(rid, 'gap');
      }
      return;
    }
    const matNew = e.target.closest('[data-gap-mat-new]');
    if (matNew) {
      openMatCreate(matNew.dataset.gapMatNew || '');
      return;
    }
    const matOpen = e.target.closest('[data-gap-mat-open]');
    if (matOpen) {
      /* ★ 2026-11-28（用户实报「我新增的部件，咋选择出来又是材料」）：
         只有真正的「物料」缺口（外购件/材料行）才弹物料库；自制部件的
         `material` 缺口是「材质」文本框，点它必须能直接输入，不能抢成
         物料库选择器 —— 否则部件行会被误当成材料行。 */
      const rid = matOpen.dataset.gapMatOpen || '';
      if (rid) openGapMaterialPicker(rid);
      return;
    }
    const matInput = e.target.closest('[data-gap-field="material"]');
    if (matInput) {
      const rid = matInput.dataset.gapRid || '';
      const row = ((state.gapFix && state.gapFix.rows) || []).find((r) => r.rid === rid);
      const gaps = ((row && row.node && row.node.gap_fields) || []);
      const isMatPick = gaps.some((it) => String(it.field || '') === 'material'
        && String(it.kind || '') === 'material');
      if (rid && isMatPick) openGapMaterialPicker(rid);
      // 自制部件的「材质」是文本输入：不拦默认行为，让光标直接落进输入框。
      return;
    }
    const edit = e.target.closest('[data-proc-edit]');
    if (!edit || !state.gapFix) return;
    const row = (state.gapFix.rows || []).find((r) => r.rid === edit.dataset.procEdit);
    if (row) openProcessModal(row, false);
  });
  /* ★ 2026-11-30：单价输入即时反馈 —— 填了 30 后徽标从「待补价」变「待保存」，
     用户不会再误以为没填上、被反复要求处理缺口；真正回填仍由「一次性保存全部」一次完成。 */
  $('#gapFixBody').addEventListener('input', (e) => {
    const input = e.target.closest('[data-gap-price]');
    if (!input || !state.gapFix) return;
    const label = input.closest('.gfix-price');
    if (!label) return;
    const key = String(input.getAttribute('data-gap-mkey') || '');
    const m = key ? ((state.gapFix.prices || {})[key] || null) : null;
    const cur = m ? (m.price == null ? 0 : m.price) : null;
    const badge = label.querySelector('.badge');
    const st = gapPriceBadgeState(key, m, cur, input.value, {
      loading: false, error: state.gapFix.priceError
    });
    if (badge) {
      badge.className = st.cls;
      badge.textContent = st.text;
    }
    if (st.text === '待保存') {
      const hint = $('#gapFixHint');
      if (hint) hint.textContent = '单价已填，保存后回填物料库并清除这一行的补价缺口；再点右下角「一次性保存全部」即可';
    }
  });
  /* ★ 2026-12-02 补缺口「是否类货品」：选择先存进 fix.ifcat —— 切「只看缺口 /
     全部字段」会整块重渲染，不存草稿的话勾选就丢了。真正发给 ERP 在建档时。 */
  $('#gapFixBody').addEventListener('change', (e) => {
    const sel = e.target.closest('[data-gap-ifcat]');
    if (!sel || !state.gapFix) return;
    const rid = String(sel.getAttribute('data-gap-ifcat') || '');
    if (!rid) return;
    state.gapFix.ifcat = state.gapFix.ifcat || {};
    const v = String(sel.value || '').trim();
    if (v === '0' || v === '1') state.gapFix.ifcat[rid] = v;
    else delete state.gapFix.ifcat[rid];
  });

  $('#matPickClose').onclick = closeMaterialPicker;
  $('#matPickCancel').onclick = closeMaterialPicker;
  $('#matPickModal').addEventListener('click', (e) => {
    if (e.target === $('#matPickModal')) closeMaterialPicker();
  });
  $('#matPickList').addEventListener('click', (e) => {
    const opt = e.target.closest('[data-mat-key]');
    if (opt) {
      chooseMaterial(opt.dataset.matKey, opt.dataset.matName, opt.dataset.matCode, {
        spec: opt.dataset.matSpec || '',
        thick: opt.dataset.matThick || '',
        price: opt.dataset.matPrice === '' ? null : Number(opt.dataset.matPrice),
        priceUnit: opt.dataset.matUnit || ''
      });
    }
  });
  // 2026-12-04：加载/搜索分接口，分页只认「上一页/下一页」，不再滚动自动追加。
  bindPickPager('#matPickPager', state.matPick, loadMatPick, PICK_PAGE_SIZE);
  $('#matPickSearch').addEventListener('input', (e) => {
    const q = e.target.value || '';
    clearTimeout(state.matPick.timer);
    if (!q.trim()) {
      loadMatPick('', { page: 1 });
      return;
    }
    state.matPick.timer = setTimeout(() => loadMatPick(q, { page: 1 }), 300);
  });
  $('#matPickSearch').addEventListener('keydown', (e) => {
    if (e.key === 'Enter') {
      clearTimeout(state.matPick.timer);
      loadMatPick(e.target.value || '', { page: 1 });
    }
  });

  $('#erpCodeClose').onclick = closeErpCodePicker;
  $('#erpCodeCancel').onclick = closeErpCodePicker;
  $('#erpCodeModal').addEventListener('click', (e) => {
    if (e.target === $('#erpCodeModal')) closeErpCodePicker();
  });
  $('#erpCodeFilter').addEventListener('click', (e) => {
    const btn = e.target.closest('[data-erp-gt]');
    if (!btn) return;
    const gt = Number(btn.dataset.erpGt) || 0;
    if (state.erpPick.goodsType === gt) return;
    state.erpPick.goodsType = gt;
    renderErpCodeFilter();
    clearTimeout(state.erpPick.timer);
    loadErpCodeCandidates($('#erpCodeSearch').value || '');
  });
  $('#erpCodeList').addEventListener('click', (e) => {
    const opt = e.target.closest('[data-erp-code]');
    if (opt) applyErpCode(opt.dataset.erpCode);
  });
  $('#erpCodeSearch').addEventListener('input', (e) => {
    clearTimeout(state.erpPick.timer);
    state.erpPick.timer = setTimeout(() => loadErpCodeCandidates(e.target.value || ''), 300);
  });
  $('#erpCodeSearch').addEventListener('keydown', (e) => {
    if (e.key === 'Enter') {
      clearTimeout(state.erpPick.timer);
      loadErpCodeCandidates(e.target.value || '');
    }
  });
  $('#erpCodeManualUse').onclick = () => {
    const code = String(($('#erpCodeManual') || {}).value || '').trim();
    if (!code) {
      $('#erpCodeHint').textContent = '先填一个完整 ERP 编号，或从上面候选里选';
      return;
    }
    applyErpCode(code);
  };
  $('#erpCodeManual').addEventListener('keydown', (e) => {
    if (e.key === 'Enter') $('#erpCodeManualUse').click();
  });

  $('#partPickClose').onclick = closePartPicker;
  $('#partPickCancel').onclick = closePartPicker;
  $('#partPickModal').addEventListener('click', (e) => {
    if (e.target === $('#partPickModal')) closePartPicker();
  });
  $('#partPickFilter').addEventListener('click', (e) => {
    const btn = e.target.closest('[data-part-source]');
    if (!btn) return;
    const src = String(btn.dataset.partSource || 'std');
    if (state.partPick.src === src) return;
    state.partPick.src = src === 'cat' ? 'cat' : 'std';
    renderPartPickFilter();
    clearTimeout(state.partPick.timer);
    loadPartPick($('#partPickSearch').value || '', { page: 1 });
  });
  $('#partPickList').addEventListener('click', (e) => {
    const opt = e.target.closest('[data-part-code]');
    if (opt) choosePart(opt.dataset.partCode, opt.dataset.partSrc);
  });
  // 2026-12-04：打开加载首屏；输入才搜索；只认「上一页/下一页」翻页。
  bindPickPager('#partPickPager', state.partPick, loadPartPick, PART_PICK_PAGE_SIZE);
  $('#partPickSearch').addEventListener('input', (e) => {
    const q = e.target.value || '';
    clearTimeout(state.partPick.timer);
    if (!q.trim()) {
      loadPartPick('', { page: 1 });
      return;
    }
    state.partPick.timer = setTimeout(() => loadPartPick(q, { page: 1 }), 300);
  });
  $('#partPickSearch').addEventListener('keydown', (e) => {
    if (e.key === 'Enter') {
      clearTimeout(state.partPick.timer);
      loadPartPick(e.target.value || '', { page: 1 });
    }
  });

  $('#procClose').onclick = closeProcModal;
  $('#procCancel').onclick = closeProcModal;
  $('#procSave').onclick = saveProcessModal;
  $('#procModal').addEventListener('click', (e) => { if (e.target.id === 'procModal') closeProcModal(); });

  $('#confirmCancel').onclick = hideConfirm;
  $('#confirmModal').addEventListener('click', (e) => { if (e.target.id === 'confirmModal') hideConfirm(); });
  $('#uploadModal').addEventListener('click', (e) => { if (e.target.id === 'uploadModal') closeUpload(); });
  $('#historyModal').addEventListener('click', (e) => { if (e.target.id === 'historyModal') closeHistory(); });
  $('#gapFixModal').addEventListener('click', (e) => { if (e.target.id === 'gapFixModal') closeGapFix(); });

  const _paBtn = $('#pushAutoBtn');
  if (_paBtn) _paBtn.onclick = pushAuto;

  // ★ 2026-11-30：订单号只认 drawing_master 已落库值；输入中不能改 state.data.order_no，
  //   否则 writeAll 会把「本地刚打的字」当成 current，误判为无需保存。
  // ★ 2026-12-03：两处输入框是同一个值的两个视图 —— 任一处打字立刻同步另一处。
  orderNoInputs().forEach((el) => {
    el.addEventListener('input', () => orderNoEdit(el));
    el.addEventListener('change', () => { orderNoEdit(el); renderStep4(); });
  });

  $('#btnZoomIn').onclick = () => zoomPreview(0.2);
  $('#btnZoomOut').onclick = () => zoomPreview(-0.2);
  $('#stripPagePrev').onclick = () => shiftDrawing(-1);
  $('#stripPageNext').onclick = () => shiftDrawing(1);

  $('#railThumb').onclick = openDrawingDrawer;
  $('#railOpen').onclick = openDrawingDrawer;
  $('#railAsm').onclick = openAsmDrawer;
  $('#railExpand').onclick = openDrawingDrawer;
  $('#railPrev').onclick = () => shiftDrawing(-1);
  $('#railNext').onclick = () => shiftDrawing(1);
  $('#drawerClose').onclick = closeDrawingDrawer;
  $('#drawerPrev').onclick = () => shiftDrawing(-1);
  $('#drawerNext').onclick = () => shiftDrawing(1);
  $('#drawerReset').onclick = () => {
    const next = !state.drawerFit;
    drawerSetFit(next);
    toast(next ? '已适配：整图完整显示' : '1:1 原始像素，可拖动查看细节');
  };
  initDrawerResize();

  $('#asmClose').onclick = closeAsmDrawer;
  $('#asmGen').onclick = () => {
    const view = state.asm.view;
    const base = asmBaseView(view);
    asmGenerate(view, !!asmLatest(base));
  };
  $$('#asmDrawer .asm-tab').forEach((b) => { b.onclick = () => setAsmView(b.dataset.asmView); });
  $('#asm3dReload').onclick = () => {
    const rec = asmPreviewRecord() || asmLatest('iso');
    if (!rec || !rec.preview) { toast('该记录暂无旧版 3D 建模预览页'); return; }
    asmShowPreview(rec);
    toast('已重新载入旧版 3D 建模预览');
  };
  $('#asm3dOpen').onclick = () => {
    const frame = $('#asm3dFrame');
    const url = (frame && frame.src) || asm3d.src;
    if (!url || url === 'about:blank') { toast('交互三维还没加载'); return; }
    window.open(url, '_blank', 'noopener');
  };
}

let previewScale = 1;
function zoomPreview(delta) {
  previewScale = Math.max(0.5, Math.min(3, previewScale + delta));
  $('#previewImg').style.transform = 'scale(' + previewScale + ')';
}

async function init() {
  const saved = localStorage.getItem(LS_OPERATOR) || '';
  if (saved) setOperator(saved);
  else {
    // 没登录过时胶囊显示「登录」，点开就是用户弹窗
    state.operator = '';
    $('#operatorLabel').textContent = '登录';
    $('#operatorAvatar').textContent = '登';
  }
  bindEvents();
  const sb = $('#structureBox');
  if (sb) sb.addEventListener('click', (e) => {
    if (e.target.closest('#structureToBom')) buildStructureBom();
  });
  initStepRail();
  initAsmResize();
  loadUploadOptions();
  loadAccountSetBadge();
  renderTopContext();
  renderStep1();
  renderParsePage();
  renderBomSummary();
  renderBomTable();
  renderStep4();
  renderStep5();
  setStep(1, true);

  try {
    const u = await API.userCurrent();
    const info = (u && u.user) || null;
    if (info && (info.user_name || info.user_code)) {
      state.user = info;
      setOperator(info.user_name || info.user_code);
      renderTopContext();
    }
  } catch (e) { /* 用户信息不影响工作台 */ }

  let lastKey = '';
  try { lastKey = localStorage.getItem(LS_LAST_KEY) || ''; } catch (e) { lastKey = ''; }
  // ★ 2026-12-03 深夜（用户实报「库里存的是第三步，打开又跳到第一步」）：
  //   旧顺序是「loadHistory → loadRecord（整棵树+结构，几秒）→ syncFlow 定步骤」，
  //   这几秒里页面只能停在第①步 —— 看起来就是被跳回第一步。
  //   现在一进页面就用本地记的那张图发一次轻量 flow，把步骤落到记忆位置（几十毫秒），
  //   重数据在后面加载；loadRecord 见到 prevKey===key 只 renderAll，不抢步骤。
  if (lastKey) {
    state.key = lastKey;
    await syncFlow(lastKey);
    setStep(flowResumeStep(1), true);
  }

  await loadHistory();
  // ★ 2026-12-03：优先回到上次打开的那张图（还在历史里才算数），否则才用最新一条。
  //   这样刷新后不会因为「历史第一条换了」把用户从原来那张图的步骤上推走。
  //   历史接口挂了也不把上次那张图丢掉 —— 步骤照样能按记忆恢复。
  let latest = '';
  if (state.history.length) {
    const inHistory = lastKey && state.history.some((h) => historyName(h) === lastKey);
    latest = inHistory ? lastKey : historyName(state.history[0]);
  } else {
    latest = lastKey;
  }
  if (latest && latest !== lastKey) {
    // 记忆里的图不在了（被撤回/删了）→ 换最新一条，同样先落步骤再加载
    state.key = latest;
    await syncFlow(latest);
    setStep(flowResumeStep(1), true);
  }
  if (latest) {
    state.selectedHistory = latest;
    // 首屏自动读取最近一条记录：不调用模型，只读本地落库结果
    await loadRecord(latest, { from: 'init' });
    // 兜底：首屏那次 flow 没拿到（服务刚起/网络抖一下）就再定一次步骤，
    // 否则会一直停在第①步 —— 用户看到的就是「库里第③步，打开变第①步」。
    if (!state.flow) {
      await syncFlow(latest);
      setStep(flowResumeStep(1), true);
    }
  }
}

document.addEventListener('DOMContentLoaded', init);

/* ==========================================================================
   共用下拉 fsel（2026-11-25）—— 全站只留一套下拉：外观 + 搜索 + 滚动分页懒加载。
   口径来自旧站 web/index.html 的 initFancySelect（旧站已删，备份在 _scratch）：
     · 原生 <select> 留在 DOM 供既有代码读写 value / 派发 change，视觉换成
       「触发器 + 挂 body 的 fixed 面板」，不受卡片 overflow、表格滚动裁剪；
     · 打开即给搜索框，输入即时过滤；每页渲染 40 条，滚到底自动补下一页；
     · 上下键 / 回车 / Esc 键盘导航，多实例同开只留一个。
   新增下拉不要再单写样式：<select> 用 initFancySelect，可自由输入的用 initFancyCombo
   （同一套 .fsel-panel / .fsel-opt 面板，样式只在 workbench-custom.css 里一份）。
   ========================================================================== */
const _FSEL_CLOSERS = [];
let _FSEL_SEQ = 0;
const _FSEL_PAGE = 40;

function fselCloseAll(except) {
  _FSEL_CLOSERS.forEach((fn) => { if (fn !== except) fn(); });
}
function fselSplit(t) {
  const s = String(t || '');
  const p = s.indexOf('（');
  if (p > 0 && s.endsWith('）')) return { main: s.slice(0, p), sub: s.slice(p + 1, -1) };
  const d = s.indexOf(' · ');
  if (d > 0) return { main: s.slice(0, d), sub: s.slice(d + 3) };
  return { main: s, sub: '' };
}

/* 一个下拉实例：cfg = {el, isText, items(), scope, onChange(v, item), emptyText} */
function _fselBuild(cfg) {
  const el = cfg.el;
  if (!el || el.dataset.fsel) return null;
  el.dataset.fsel = '1';
  const isText = !!cfg.isText;
  const scope = cfg.scope || '';
  let trig = el;
  let wrap = null;
  if (!isText) {
    wrap = document.createElement('div');
    wrap.className = 'fsel' + (cfg.inline ? ' inline' : '');
    el.parentNode.insertBefore(wrap, el);
    wrap.appendChild(el);
    el.classList.add('fsel-native');
    trig = document.createElement('div');
    trig.className = 'fsel-trig';
    trig.tabIndex = 0;
    trig.innerHTML = '<span class="fsel-val"></span><span class="fsel-arr">▾</span>';
    wrap.appendChild(trig);
  } else {
    el.classList.add('fsel-input');
  }
  const panel = document.createElement('div');
  panel.className = 'fsel-panel';
  panel.dataset.for = el.id || ('fs-auto-' + (_FSEL_SEQ++));
  if (scope) panel.dataset.scope = scope;
  const search = document.createElement('input');
  search.type = 'text';
  search.className = 'fsel-search';
  search.placeholder = '搜索…';
  search.autocomplete = 'off';
  const list = document.createElement('div');
  list.className = 'fsel-list';
  const foot = document.createElement('div');
  foot.className = 'fsel-foot';
  panel.appendChild(search);
  panel.appendChild(list);
  panel.appendChild(foot);
  document.body.appendChild(panel);
  /* 文本模式：输入框本身带搜索词，面板里不再重复一个搜索框 */
  search.style.display = isText ? 'none' : '';

  let kw = '';
  let data = [];
  let rows = [];
  let shown = 0;
  let hi = -1;

  function collect() {
    if (isText) {
      const arr = (cfg.items && cfg.items()) || [];
      return arr.map((x) => ({ value: String(x.value == null ? x.text : x.value), text: String(x.text == null ? x.value : x.text) }));
    }
    return Array.prototype.slice.call(el.options).map((o) => ({
      value: o.value, text: o.textContent, on: o.selected
    }));
  }
  function curValue() {
    return isText ? String(el.value || '') : String(el.value || '');
  }
  function sync() {
    if (isText) {
      const v = curValue();
      const hit = collect().filter((x) => x.value === v)[0];
      el.classList.toggle('fsel-empty', !v);
      if (hit) el.title = hit.text;
      return;
    }
    const v = curValue();
    const hit = Array.prototype.slice.call(el.options).filter((o) => o.value === v)[0];
    const val = trig.querySelector('.fsel-val');
    if (val) val.textContent = hit ? hit.textContent : (cfg.emptyText || '');
    trig.classList.toggle('fsel-empty', !hit);
    if (panel.style.display === 'flex') render(true);
  }
  function computeData() {
    const all = collect();
    if (!kw) return all;
    const k = kw.toLowerCase();
    return all.filter((x) => String(x.text || '').toLowerCase().indexOf(k) >= 0);
  }
  function makeRow(it) {
    const sp = fselSplit(it.text);
    const row = document.createElement('div');
    const on = it.on != null ? it.on : (it.value === curValue());
    row.className = 'fsel-opt' + (on ? ' on' : '');
    row.title = String(it.text || '');
    row.innerHTML = '<span class="fsel-tx"><div class="fsel-main"></div>'
      + (sp.sub ? '<div class="fsel-sub"></div>' : '') + '</span><span class="fsel-ck">✓</span>';
    row.querySelector('.fsel-main').textContent = sp.main;
    if (sp.sub) row.querySelector('.fsel-sub').textContent = sp.sub;
    row.onclick = (ev) => { ev.stopPropagation(); pick(it); };
    return row;
  }
  function pick(it) {
    if (isText) {
      if (String(el.value || '') !== it.value) {
        el.value = it.value;
        el.dispatchEvent(new Event('input', { bubbles: true }));
        el.dispatchEvent(new Event('change', { bubbles: true }));
      }
      if (cfg.onChange) cfg.onChange(it.value, it);
    } else {
      if (el.value !== it.value) {
        el.value = it.value;
        el.dispatchEvent(new Event('change', { bubbles: true }));
      }
      if (cfg.onChange) cfg.onChange(it.value, it);
    }
    close();
    sync();
  }
  function render(reset) {
    if (reset) {
      list.innerHTML = '';
      rows = [];
      shown = 0;
      hi = -1;
      data = computeData();
      list.scrollTop = 0;
    }
    const end = Math.min(data.length, shown + _FSEL_PAGE);
    for (let i = shown; i < end; i += 1) {
      const r = makeRow(data[i]);
      list.appendChild(r);
      rows.push(r);
    }
    shown = end;
    foot.textContent = !data.length ? '无匹配选项'
      : (shown < data.length
        ? ('已显示 ' + shown + '/' + data.length + ' · 继续滚动加载')
        : ('已全部加载（共 ' + data.length + ' 条）'));
  }
  function markHi() {
    rows.forEach((r, i) => r.classList.toggle('hi', i === hi));
    if (hi >= 0 && rows[hi]) rows[hi].scrollIntoView({ block: 'nearest' });
    if (hi >= rows.length - 2 && shown < data.length) render(false);
  }
  function moveHi(d) {
    if (!rows.length) return;
    hi = hi < 0 ? (d > 0 ? 0 : rows.length - 1) : Math.min(Math.max(hi + d, 0), rows.length - 1);
    markHi();
  }
  /* 定位基准：触发器矩形。左沿对齐、右侧装不下才回拉；下方不够且上方更大 → 向上翻。 */
  function reposition() {
    if (panel.style.display !== 'flex') return;
    const r = trig.getBoundingClientRect();
    const vw = document.documentElement.clientWidth || window.innerWidth;
    const vh = document.documentElement.clientHeight || window.innerHeight;
    const w = Math.min(Math.max(r.width, 240), vw - 16);
    let left = r.left;
    if (left + w > vw - 8) left = vw - w - 8;
    if (left < 8) left = 8;
    const below = vh - r.bottom - 8;
    const above = r.top - 8;
    panel.style.width = w + 'px';
    panel.style.left = Math.round(left) + 'px';
    /* 高度跟随内容（候选少时不留大片空白），只受可用空间与 360 上限约束 */
    panel.style.height = '';
    if (below < 200 && above > below) {
      panel.style.top = 'auto';
      panel.style.bottom = Math.round(vh - r.top + 6) + 'px';
      panel.style.maxHeight = Math.min(360, Math.max(180, above)) + 'px';
    } else {
      panel.style.bottom = 'auto';
      panel.style.top = Math.round(r.bottom + 6) + 'px';
      panel.style.maxHeight = Math.min(360, Math.max(180, below)) + 'px';
    }
  }
  function open() {
    fselCloseAll(close);
    if (wrap) wrap.classList.add('open');
    el.classList.add('fsel-open');
    panel.style.display = 'flex';
    /* 文本模式：打开时给全量候选（当前值只做高亮），继续打字才过滤 —— 否则
       输入框里已有的工序名会把候选筛成一条，用户以为「只有这一个选项」 */
    kw = '';
    search.value = '';
    render(true);
    reposition();
    /* 弹窗有 show 动画（scale/位移）：打开当帧的触发器矩形还没到位，等动画结束再定一次，
       否则面板会落在触发器下方几十像素处（2026-11-25 实拍错位） */
    requestAnimationFrame(() => {
      reposition();
      setTimeout(reposition, 140);
    });
    if (!isText) setTimeout(() => { try { search.focus(); } catch (e) { /* 忽略 */ } }, 0);
  }
  function close() {
    panel.style.display = 'none';
    if (wrap) wrap.classList.remove('open');
    el.classList.remove('fsel-open');
  }
  close._scope = scope;
  _FSEL_CLOSERS.push(close);

  search.oninput = () => { kw = search.value.trim(); render(true); };
  search.onkeydown = (ev) => {
    if (ev.key === 'Escape') { close(); trig.focus(); return; }
    if (ev.key === 'Enter') { ev.preventDefault(); const t = rows[hi >= 0 ? hi : 0]; if (t) t.click(); return; }
    if (ev.key === 'ArrowDown' || ev.key === 'ArrowUp') { ev.preventDefault(); moveHi(ev.key === 'ArrowDown' ? 1 : -1); }
  };
  list.onscroll = () => {
    if (shown >= data.length) return;
    if (list.scrollTop + list.clientHeight >= list.scrollHeight - 32) render(false);
  };
  if (isText) {
    trig.addEventListener('focus', open);
    trig.addEventListener('click', () => { if (panel.style.display !== 'flex') open(); });
    trig.addEventListener('input', () => {
      if (panel.style.display !== 'flex') open();
      kw = String(el.value || '').trim();
      render(true);
    });
    trig.addEventListener('keydown', (ev) => {
      if (panel.style.display !== 'flex') return;
      if (ev.key === 'Escape') { close(); return; }
      if (ev.key === 'Enter') {
        const t = rows[hi >= 0 ? hi : 0];
        if (t) { ev.preventDefault(); t.click(); }
        else close();
        return;
      }
      if (ev.key === 'ArrowDown' || ev.key === 'ArrowUp') { ev.preventDefault(); moveHi(ev.key === 'ArrowDown' ? 1 : -1); }
    });
  } else {
    trig.onclick = (e) => { e.stopPropagation(); if (panel.style.display === 'flex') close(); else open(); };
    trig.onkeydown = (e) => {
      if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); if (panel.style.display === 'flex') close(); else open(); }
    };
    try { new MutationObserver(sync).observe(el, { childList: true, subtree: true }); } catch (e) { /* 老浏览器忽略 */ }
  }
  el._fselSync = sync;
  el._fselClose = close;
  el._fselOpen = open;
  sync();
  return { sync, close, open, panel };
}

/* 包装原生 <select>：大列表（>minOpts）才换自绘，小列表保持原生更省一次点击 */
function initFancySelect(elOrId, opts) {
  const el = (typeof elOrId === 'string') ? document.getElementById(elOrId) : elOrId;
  if (!el || el.tagName !== 'SELECT' || el.dataset.fsel || el.multiple) return null;
  const o = opts || {};
  if (o.minOpts && el.options.length && el.options.length < o.minOpts) return null;
  return _fselBuild({ el, isText: false, scope: o.scope || '', inline: !!o.inline, emptyText: o.emptyText || '请选择' });
}
function initFancySelects(scopeSel, opts) {
  const root = (typeof scopeSel === 'string') ? document.querySelector(scopeSel) : scopeSel;
  if (!root) return 0;
  const sels = [];
  if (root.tagName === 'SELECT') sels.push(root);
  root.querySelectorAll('select').forEach((s) => sels.push(s));
  let n = 0;
  sels.forEach((s) => { if (initFancySelect(s, opts)) n += 1; });
  return n;
}
/* 文本输入 + 建议面板（同一套 fsel 面板）：工序名这类「可选可新填」的字段用它 */
function initFancyCombo(elOrId, opts) {
  const el = (typeof elOrId === 'string') ? document.getElementById(elOrId) : elOrId;
  if (!el || el.dataset.fsel) return null;
  const o = opts || {};
  return _fselBuild({ el, isText: true, scope: o.scope || '', items: o.items || (() => []), onChange: o.onChange });
}
/* 整块重渲染前回收本作用域的面板，避免 body 上累积孤立面板 */
function purgeFancy(scope) {
  document.querySelectorAll('.fsel-panel[data-scope="' + scope + '"]').forEach((p) => p.remove());
  for (let i = _FSEL_CLOSERS.length - 1; i >= 0; i -= 1) {
    if (_FSEL_CLOSERS[i]._scope === scope) _FSEL_CLOSERS.splice(i, 1);
  }
}
document.addEventListener('click', (e) => {
  if (!e.target.closest('.fsel') && !e.target.closest('.fsel-panel') && !e.target.closest('.fsel-input')) fselCloseAll();
});
window.addEventListener('scroll', (e) => {
  const t = e.target;
  if (t === document || t === document.documentElement || !(t instanceof Element)) fselCloseAll();
}, true);
window.addEventListener('resize', () => fselCloseAll());

