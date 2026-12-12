/* API 用例（api_cases）：编排 steps（request/if/loop/wait）+ 执行证据 */
'use strict';
window.PAGES = window.PAGES || {};

const __apiCaseReq = async (path, opts = {}) => {
  const headers = { 'Content-Type': 'application/json' };
  const tok = localStorage.getItem('at_token') || '';
  if (tok) headers['Authorization'] = 'Bearer ' + tok;
  const r = await fetch('/api' + path, { ...opts, headers });
  if (r.status === 204) return null;
  const t = await r.text();
  if (!r.ok) {
    let m = t;
    try { const d = JSON.parse(t).detail; m = (d && typeof d === 'object') ? (d.message || JSON.stringify(d)) : (d || t); } catch (e) {}
    throw new Error(m);
  }
  return t ? JSON.parse(t) : null;
};
const __apiCaseEsc = s => String(s == null ? '' : s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));

window.PAGES['api-cases'] = function (parts, el) {
  const state = { list: [], cur: null, eps: [], envs: [], auths: [], specs: [], batches: [], suites: [],
    scenarioBatches: [], evaluations: [], scenarioBatch: null, evaluation: null,
    projectId: +(localStorage.getItem('at_project_id') || 1), evidence: null, tab: 'cases',
    batch: null, spec: null, specEndpoints: [], selectedEndpoints: [], suiteEvidence: null, busy: false };

  async function load() {
    const [list, eps, envs, auths, specs, batches, suites, scenarioBatches, evaluations] = await Promise.all([
      __apiCaseReq('/api-cases?project_id=' + state.projectId),
      __apiCaseReq('/api-endpoints?project_id=' + state.projectId),
      __apiCaseReq('/api-environments?project_id=' + state.projectId),
      __apiCaseReq('/api-auth-credentials?project_id=' + state.projectId),
      __apiCaseReq('/api-specs?project_id=' + state.projectId),
      __apiCaseReq('/api-generation-batches?project_id=' + state.projectId),
      __apiCaseReq('/api-suites?project_id=' + state.projectId),
      __apiCaseReq('/scenario-batches?project_id=' + state.projectId).catch(() => []),
      __apiCaseReq('/scenario-evaluations?project_id=' + state.projectId).catch(() => []),
    ]);
    state.list = list || []; state.eps = eps || []; state.envs = envs || [];
    state.auths = auths || []; state.specs = specs || []; state.batches = batches || []; state.suites = suites || [];
    state.scenarioBatches = scenarioBatches || []; state.evaluations = evaluations || [];
    render();
  }

  function projectHeader() {
    return `<div class="card" style="margin-bottom:12px;padding:10px 14px;display:flex;gap:12px;align-items:center;flex-wrap:wrap">
      <b>接口自动化</b><label class="muted">项目 ID <input id="ac-project" class="ipt" style="width:90px" type="number" min="1" value="${state.projectId}"></label>
      <button class="btn ghost small" onclick="__apiCaseChangeProject()">切换/刷新</button>
      <div class="pill-row" style="margin-left:auto">
        <button class="btn ${state.tab==='cases'?'primary':'ghost'} small" onclick="__apiCaseTab('cases')">用例与试跑</button>
        <button class="btn ${state.tab==='generate'?'primary':'ghost'} small" onclick="__apiCaseTab('generate')">AI 生成</button>
        <button class="btn ${state.tab==='suites'?'primary':'ghost'} small" onclick="__apiCaseTab('suites')">API 套件</button>
      </div><span class="muted">生成默认草稿 · 人工评审后启用</span></div>`;
  }

  function blank() {
    return { id: 0, project_id: state.projectId, name: '', description: '', endpoint_id: 0,
      environment_id: (state.envs.find(e=>e.is_default)||{}).id || 0, steps: [], variables: {},
      pre_script: '', post_script: '', status: 'draft', tags: [] };
  }

  function render() {
    let body = '';
    if (state.tab === 'generate') body = generateView();
    else if (state.tab === 'suites') body = suitesView();
    else body = casesView();
    el.innerHTML = projectHeader() + body;
  }

  function casesView() {
    const rows = (state.list || []).map(c => `<tr style="cursor:pointer" class="${state.cur && state.cur.id===c.id?'sel':''}" onclick="__apiCaseSel(${c.id})">
      <td>${__apiCaseEsc(c.name)}<div class="muted" style="font-size:11px">${__apiCaseEsc((c.source||{}).kind || 'manual')} · v${c.version || 1}</div></td>
      <td><span class="tag ${c.status==='enabled'?'green':c.status==='draft'?'gray':'blue'}">${c.status}</span></td>
      <td class="muted">${(c.steps||[]).length} 步</td>
      <td><button class="btn ghost small" onclick="event.stopPropagation();__apiCaseRun(${c.id})">试跑</button></td></tr>`).join('')
      || '<tr><td colspan="4" class="empty">暂无用例，可从 AI 生成或新建</td></tr>';
    const c = state.cur;
    return `<div style="display:grid;grid-template-columns:minmax(300px,380px) minmax(0,1fr);gap:14px;align-items:start">
      <div class="card" style="min-width:0"><h3>API 用例</h3>
        <button class="btn primary" style="margin-bottom:10px" onclick="__apiCaseNew()">+ 新建用例</button>
        <table><thead><tr><th>名称</th><th>状态</th><th>步骤</th><th>操作</th></tr></thead>
        <tbody>${rows}</tbody></table></div>
      <div style="min-width:0">
        ${c ? editor(c) : '<div class="card"><div class="empty" style="padding:50px;text-align:center">选择或新建用例</div></div>'}
        ${state.evidence ? evidenceHtml(state.evidence) : ''}
      </div>
    </div>`;
  }

  function editor(c) {
    const epOpts = '<option value="0">（仅 steps 编排，不选）</option>' + state.eps.map(e =>
      `<option value="${e.id}" ${c.endpoint_id===e.id?'selected':''}>${e.method} ${e.name}</option>`).join('');
    const envOpts = '<option value="0">默认环境</option>' + state.envs.map(e =>
      `<option value="${e.id}" ${c.environment_id===e.id?'selected':''}>${e.name}</option>`).join('');
    const authOpts = '<option value="0">不额外注入</option>' + state.auths.map(a =>
      `<option value="${a.id}" ${((c.steps||[])[0]||{}).auth_ref===a.id?'selected':''}>${__apiCaseEsc(a.name)} (${a.auth_type})</option>`).join('');
    const source = c.source || {}, review = c.review || {};
    return `<div class="card"><h3>${c.id?'编辑用例 #'+c.id:'新建用例'}</h3>
      <div class="form-row"><label>名称</label><input id="ac-name" class="ipt" value="${__apiCaseEsc(c.name)}"></div>
      <div style="display:flex;gap:10px;flex-wrap:wrap">
        <div style="flex:2;min-width:200px"><label class="muted">起始接口</label><select id="ac-ep" class="ipt">${epOpts}</select></div>
        <div style="flex:1;min-width:160px"><label class="muted">环境</label><select id="ac-env" class="ipt">${envOpts}</select></div>
        <div style="flex:1;min-width:120px"><label class="muted">状态</label><select id="ac-status" class="ipt">
          ${['draft','enabled','disabled','rejected'].map(s=>`<option ${c.status===s?'selected':''}>${s}</option>`).join('')}</select></div>
        <div style="flex:1;min-width:160px"><label class="muted">鉴权注入</label><select id="ac-auth" class="ipt">${authOpts}</select></div>
      </div>
      <div class="form-row"><label>本次评审人（启用时必填，固定为当前登录账号）</label><input id="ac-reviewer" class="ipt" value="${__apiCaseEsc((window.App&&App.user&&App.user.username)||review.reviewed_by||'')}" readonly placeholder="当前登录账号；试跑不会自动启用"></div>
      ${source.spec_hash?`<div class="hint">来源：${__apiCaseEsc(source.kind||'ai')} · spec ${__apiCaseEsc((source.spec_hash||'').slice(0,12))} · model ${__apiCaseEsc(source.model||'')} · confidence ${__apiCaseEsc(source.confidence ?? '—')} · 评审 ${__apiCaseEsc(review.decision||'pending')}</div>`:''}
      <div class="form-row"><label>流程步骤 steps (JSON)</label>
        <textarea id="ac-steps" class="ipt" rows="9" style="width:100%;font-family:monospace" placeholder='示例：
[
  {"type":"request","name":"登录","endpoint_id":1},
  {"type":"if","name":"vip","condition":"role==\"vip\"","then":[],"else":[]},
  {"type":"loop","name":"遍历","count":3,"item_var":"i","body":[{"type":"request","endpoint_id":2}]},
  {"type":"wait","name":"等待","ms":500}
]'>${__apiCaseEsc(JSON.stringify(c.steps||[],null,2))}</textarea></div>
      <details style="margin:8px 0;border:1px solid #e5e7eb;border-radius:6px;padding:8px" ${(c.setup_steps||c.teardown_steps||[]).length?'open':''}>
        <summary><b>认证 setup / 资源清理 teardown（P2）</b></summary>
        <div class="hint">setup 提取 token/Cookie/ID 后供主流程使用；teardown 共享变量。清理还需项目总开关、环境授权、资源路径白名单和运行时确认。</div>
        <div class="form-row"><label>setup_steps (JSON 数组；登录步骤可设 auth_setup:true)</label>
          <textarea id="ac-setup" class="ipt" rows="5" style="width:100%;font-family:monospace">${__apiCaseEsc(JSON.stringify(c.setup_steps||[],null,2))}</textarea></div>
        <div class="form-row"><label>teardown_steps (JSON 数组；每步声明 cleanup/resource)</label>
          <textarea id="ac-teardown" class="ipt" rows="5" style="width:100%;font-family:monospace">${__apiCaseEsc(JSON.stringify(c.teardown_steps||[],null,2))}</textarea></div>
        <div style="display:flex;gap:10px;flex-wrap:wrap">
          <label>失败时清理策略 <select id="ac-cleanup-on-failure" class="ipt">
            <option value="always" ${(c.cleanup_policy||{}).on_failure!=='preserve'?'selected':''}>always（默认，尽力清理）</option>
            <option value="preserve" ${(c.cleanup_policy||{}).on_failure==='preserve'?'selected':''}>preserve（失败保留现场）</option>
          </select></label>
          <label style="flex:1;min-width:220px">必需变量（逗号分隔）<input id="ac-required-vars" class="ipt" value="${__apiCaseEsc((c.required_variables||[]).join(','))}" placeholder="username,password"></label>
          <label style="flex:1;min-width:220px">资源 ID 变量 <input id="ac-resource-id-var" class="ipt" value="${__apiCaseEsc((c.resource_plan||{}).id_variable||'')}" placeholder="product_id"></label>
        </div>
      </details>
      <div class="form-row"><label>用例变量 (JSON)</label>
        <textarea id="ac-vars" class="ipt" rows="3" style="width:100%;font-family:monospace">${__apiCaseEsc(JSON.stringify(c.variables||{},null,2))}</textarea></div>
      <div class="form-row"><label>前置脚本</label><textarea id="ac-pre" class="ipt" rows="3" style="width:100%;font-family:monospace">${__apiCaseEsc(c.pre_script||'')}</textarea></div>
      <div class="form-row"><label>后置脚本</label><textarea id="ac-post" class="ipt" rows="3" style="width:100%;font-family:monospace">${__apiCaseEsc(c.post_script||'')}</textarea></div>
      <div style="display:flex;gap:8px;margin-top:8px">
        <button class="btn primary" onclick="__apiCaseSave()">保存</button>
        <button class="btn ghost" onclick="__apiCaseRunNow()">保存并运行</button>
        ${c.id && source.scenario_batch_id?`<button class="btn ghost" onclick="__apiCaseRevalidate(${c.id})">重新校验场景</button>`:''}
        ${c.id?`<button class="btn ghost" onclick="__apiCaseDel(${c.id})">删除</button>`:''}
      </div>
      <div id="ac-msg" class="hint"></div>
    </div>`;
  }

  function scenarioPanel() {
    const b = state.scenarioBatch;
    const scenarios = b ? (b.scenarios || []).map((s, idx) => {
      const issues = (b.issues || []).filter(i => i.sample_id === s.sample_id || (b.scenarios || []).length === 1);
      const graph = (((s.validation || {}).graph || {}).edges || []);
      const sources = (s.sources || b.retrieval || []);
      const valid = (s.validation || {}).valid === true && !issues.length;
      return `<div style="border:1px solid #e5e7eb;border-radius:8px;padding:10px;margin:10px 0">
        <label><input class="ac-scenario-check" type="checkbox" data-index="${idx}" ${valid?'checked':'disabled'}>
          <b>${__apiCaseEsc(s.name || s.sample_id || ('场景 ' + idx))}</b></label>
        <span class="tag ${valid?'green':'red'}">${valid?'可导入草稿':'待确认/阻断'}</span>
        <div class="hint">DAG：${graph.map(e => __apiCaseEsc(e.from + '→' + e.to)).join('，') || '无依赖边'}</div>
        <div class="hint">步骤：${(s.nodes||[]).map(n => __apiCaseEsc(n.method + ' ' + n.path)).join(' → ')}</div>
        <div class="hint">来源：${sources.slice(0,12).map(r => __apiCaseEsc((r.doc_type||'') + '#' + (r.doc_id||r.source_ref||r.chunk_id||'?') + (r.version?' '+r.version:''))).join('；') || '无'}</div>
        ${issues.length ? `<div style="color:#b91c1c;font-size:12px">${issues.map(i => `<div>• [${__apiCaseEsc(i.code)}] ${__apiCaseEsc(i.message)}</div>`).join('')}</div>` : ''}
      </div>`;
    }).join('') : '';
    const ev = state.evaluation;
    const m = ev ? ev.metrics : null;
    return `<div class="card" style="margin-bottom:14px">
      <h3>P2 业务场景生成 <span class="tag gray">mock-rule-v1 · 非真实模型质量结论</span></h3>
      <div class="hint">统一使用上方已选 OpenAPI 规格；检索当前项目 PRD/历史用例/缺陷/清单。问题场景只能保持草稿，不能绕过评审启用。</div>
      <div style="display:flex;gap:8px;flex-wrap:wrap;margin-top:10px">
        <button class="btn primary small" onclick="__apiCaseScenarioGenerate()">生成跨接口场景</button>
        <button class="btn ghost small" onclick="__apiCaseRunEvaluation()">运行固定评测集</button>
        ${b ? `<button class="btn primary small" onclick="__apiCaseScenarioImport()">导入合法项为草稿</button>` : ''}
      </div>
      <div id="ac-scenario-msg" class="hint"></div>
      ${b ? `<div class="hint">批次 #${b.id} · ${__apiCaseEsc(b.status)} · spec ${__apiCaseEsc((b.spec_hash||'').slice(0,12))} · knowledge ${__apiCaseEsc((b.knowledge_snapshot_hash||'').slice(0,12))}</div>${scenarios}` : ''}
      ${m ? `<div style="margin-top:10px"><b>评测 #${ev.id}</b> <span class="tag ${ev.model_kind==='mock'?'gray':'green'}">${__apiCaseEsc(ev.model_kind)}</span>
        <div class="hint">dataset=${__apiCaseEsc(ev.dataset_version)} · prompt=${__apiCaseEsc(ev.prompt_version)} · 样本通过率=${m.sample_pass_rate} · issue 检出=${m.injected_issue_detected}/${m.injected_issue_expected} · 依赖正确=${m.dependency_correct_rate} · 可转换=${m.executable_rate} · 覆盖=${m.coverage_rate}</div>
        <div class="hint">人工修改率：${m.human_modification_rate == null ? '未测量（null，不冒充 0）' : m.human_modification_rate}；真实 HTTP 执行由独立验收脚本记录，不等同 executable_rate。</div></div>` : ''}
      ${!b && !ev ? `<details style="margin-top:10px"><summary class="muted">最近场景批次/评测</summary>
        ${state.scenarioBatches.map(x => `<div style="cursor:pointer" onclick="__apiCaseScenarioOpen(${x.id})">#${x.id} ${__apiCaseEsc(x.requirement)} <span class="muted">${__apiCaseEsc(x.status)} · issues=${x.issue_count}</span></div>`).join('') || '<div class="hint">暂无场景批次</div>'}
        ${state.evaluations.slice(0,5).map(x => `<div style="cursor:pointer" onclick="__apiCaseEvaluationOpen(${x.id})">评测 #${x.id} ${__apiCaseEsc(x.dataset_version)} <span class="muted">${__apiCaseEsc(x.model_kind)} · ${(x.metrics||{}).sample_pass_rate}</span></div>`).join('')}
      </details>` : ''}
    </div>`;
  }

  function generateView() {
    const envOpts = '<option value="0">使用默认环境</option>' + state.envs.map(e => `<option value="${e.id}">${__apiCaseEsc(e.name)} · ${__apiCaseEsc(e.base_url)}</option>`).join('');
    const authOpts = '<option value="0">不额外注入</option>' + state.auths.map(a => `<option value="${a.id}">${__apiCaseEsc(a.name)} (${a.auth_type})</option>`).join('');
    const specOpts = '<option value="0">选择已有规格</option>' + state.specs.map(s => `<option value="${s.id}">#${s.id} ${__apiCaseEsc(s.name)} · ${s.endpoint_count} endpoints</option>`).join('');
    const batch = state.batch;
    const items = batch ? (batch.items||[]).map((it, idx) => {
      const a = it.asset || {}, step = (a.steps||[])[0] || {};
      return `<tr><td><input type="checkbox" class="ac-gen-check" data-index="${it.index}" ${it.status==='draft'?'checked':''} ${it.status!=='draft'?'disabled':''}></td>
        <td>${it.status==='imported'?'已入库 #'+it.case_id:__apiCaseEsc(it.status)}</td>
        <td>${__apiCaseEsc(a.name || (it.raw||{}).name || ('候选 '+it.index))}<div class="muted">${__apiCaseEsc(step.method||'')} ${__apiCaseEsc(step.path||'')}</div></td>
        <td>${__apiCaseEsc((a.conversion||{}).warnings?.join('；') || (it.errors||[]).join('；') || '—')}</td></tr>`;
    }).join('') : '';
    return `<div style="display:grid;grid-template-columns:minmax(340px,440px) 1fr;gap:14px;align-items:start">
      <div class="card"><h3>从需求 + OpenAPI 生成</h3>
        <div class="form-row"><label>已有规格</label><select id="ac-spec" class="ipt" onchange="__apiCaseSpecChanged()">${specOpts}</select></div>
        <div class="form-row"><label>上传 OpenAPI JSON/YAML</label><input id="ac-spec-file" class="ipt" type="file" accept=".json,.yaml,.yml"></div>
        <div class="form-row"><label>或填写 OpenAPI URL（公网 http/https）</label><input id="ac-spec-url" class="ipt" placeholder="https://example.com/openapi.json"></div>
        <div style="display:flex;gap:8px"><button class="btn ghost" onclick="__apiCaseUploadSpec()">解析/保存规格</button></div>
        <div id="ac-spec-endpoints" class="hint">${state.specs.length?'请选择规格后加载接口范围':'请先上传或选择规格'}</div>
        <div style="display:flex;gap:10px;flex-wrap:wrap;margin-top:10px">
          <label style="flex:1">环境<select id="ac-gen-env" class="ipt">${envOpts}</select></label>
          <label style="flex:1">鉴权<select id="ac-gen-auth" class="ipt">${authOpts}</select></label>
        </div>
        <div class="form-row"><label>Base URL 覆盖（可选）</label><input id="ac-gen-base" class="ipt" placeholder="留空使用环境 Base URL"></div>
        <div class="form-row"><label>需求/测试目标</label><textarea id="ac-gen-req" class="ipt" rows="5">覆盖登录、商品创建和查询的正常、异常、边界场景</textarea></div>
        <label class="hint"><input id="ac-gen-write" type="checkbox"> 已确认范围包含写接口，仅在测试环境生成和执行</label>
        <div style="margin-top:12px"><button class="btn primary" ${state.busy?'disabled':''} onclick="__apiCaseGenerate()">${state.busy?'生成中…':'生成候选（不执行）'}</button></div>
        <div id="ac-gen-msg" class="hint"></div>
      </div>
      <div>${scenarioPanel()}
      <div class="card"><h3>逐端点候选预览与草稿入库 ${batch?'· 批次 #'+batch.id:''}</h3>
        ${batch?`<div class="hint">model=${__apiCaseEsc(batch.model)} · spec=#${batch.spec_id} · ${__apiCaseEsc(batch.status)}</div>
        <table><thead><tr><th>选择</th><th>状态</th><th>用例</th><th>警告/错误</th></tr></thead><tbody>${items}</tbody></table>
        <button class="btn primary" style="margin-top:10px" onclick="__apiCaseImport()">将选中项保存为草稿</button>`
        : `<div class="empty">生成后在此预览、选择并入库。入库不会自动启用或执行。</div>
           <h4>最近批次</h4><table><tbody>${state.batches.map(b=>`<tr style="cursor:pointer" onclick="__apiCaseOpenBatch(${b.id})"><td>#${b.id}</td><td>${__apiCaseEsc(b.requirement)}</td><td>${__apiCaseEsc(b.status)}</td></tr>`).join('')}</tbody></table>`}
      </div></div></div>`;
  }

  function suitesView() {
    const opts = state.list.map(c => `<option value="${c.id}">#${c.id} ${__apiCaseEsc(c.name)} (${c.status})</option>`).join('');
    const rows = state.suites.map(s => `<tr><td>#${s.id}</td><td>${__apiCaseEsc(s.name)}</td><td>${s.case_count}</td>
      <td>${__apiCaseEsc(s.fail_strategy)}</td><td><span class="tag ${s.status==='enabled'?'green':'gray'}">${s.status}</span></td>
      <td><button class="btn primary small" onclick="__apiCaseSuiteRun(${s.id})">运行</button></td></tr>`).join('') || '<tr><td colspan="5" class="empty">暂无套件</td></tr>';
    return `<div style="display:grid;grid-template-columns:1fr 1fr;gap:14px;align-items:start">
      <div class="card"><h3>套件列表</h3><table><thead><tr><th>ID</th><th>名称</th><th>用例</th><th>失败策略</th><th>状态</th><th>操作</th></tr></thead><tbody>${rows}</tbody></table>
        <div id="ac-suite-result">${state.suiteEvidence?evidenceHtml(state.suiteEvidence):''}</div></div>
      <div class="card"><h3>新建有序套件</h3>
        <div class="form-row"><label>名称</label><input id="ac-suite-name" class="ipt" value="回归套件"></div>
        <div style="display:flex;gap:10px"><label style="flex:1">环境<select id="ac-suite-env" class="ipt"><option value="0">用例默认环境</option>${state.envs.map(e=>`<option value="${e.id}">${__apiCaseEsc(e.name)}</option>`).join('')}</select></label>
        <label style="flex:1">失败策略<select id="ac-suite-fail" class="ipt"><option value="continue">继续执行</option><option value="abort">失败后中止</option></select></label></div>
        <div class="form-row"><label>套件变量 JSON（Token 等运行时提取会覆盖）</label><textarea id="ac-suite-vars" class="ipt" rows="3">{}</textarea></div>
        <div class="form-row"><label>选择用例（按选择顺序，可在创建后通过 API 调整 sort_order）</label><select id="ac-suite-cases" class="ipt" multiple size="10">${opts}</select></div>
        <button class="btn primary" onclick="__apiCaseCreateSuite()">创建套件</button><div id="ac-suite-msg" class="hint"></div>
        <div class="hint">草稿用例可加入编排，但运行时会阻断；只有 enabled 且评审通过的用例参与回归。</div>
      </div></div>`;
  }

  function evidenceHtml(ev) {
    const walk = (nodes, depth) => (nodes||[]).map(n => {
      const pad = 'style="margin-left:' + (depth*16) + 'px"';
      const tag = n.status==='passed'?'green':(n.status==='failed'?'red':'blue');
      let extra = '';
      if (n.assertions) extra = '<div class="muted" style="font-size:12px">' + n.assertions.map(a =>
        `<span class="tag ${a.passed?'green':'red'}" style="margin:1px">${__apiCaseEsc(a.target)}:${a.passed?'✓':'✗ '+__apiCaseEsc(a.message)}</span>`).join('') + '</div>';
      if (n.error) extra += `<div class="muted" style="color:#dc2626;font-size:12px">${__apiCaseEsc(n.error)}</div>`;
      const children = n.children ? walk(n.children, depth+1) : '';
      return `<div ${pad} style="margin:4px 0">
        <span class="tag ${tag}">${n.type}</span> ${__apiCaseEsc(n.name||'')}
        ${n.duration_ms!=null?`<span class="muted">${n.duration_ms}ms</span>`:''}</div>${extra}${children}`;
    }).join('');
    return `<div class="card" style="margin-top:14px"><h3>执行结果：
      <span class="tag ${ev.status==='passed'?'green':'red'}">${ev.status}</span>
      通过 ${ev.passed}/${ev.total}</h3>
      ${walk(ev.steps, 0)}
      <div style="margin-top:10px"><label class="muted">运行时变量</label>
      <pre class="mono" style="background:#f8fafc;padding:8px;border-radius:6px;font-size:12px;max-height:200px;overflow:auto">${__apiCaseEsc(JSON.stringify(ev.variables||{},null,2))}</pre></div>
    </div>`;
  }

  window.__apiCaseTab = tab => { state.tab = tab; state.evidence = null; render(); };
  window.__apiCaseChangeProject = () => {
    state.projectId = +document.getElementById('ac-project').value || 1;
    localStorage.setItem('at_project_id', String(state.projectId));
    state.cur = null; state.batch = null;
    load().catch(e => { el.innerHTML = `<div class="alert">${__apiCaseEsc(e.message)}</div>`; });
  };
  window.__apiCaseNew = () => { state.cur = blank(); state.evidence = null; state.tab = 'cases'; render(); };
  window.__apiCaseSel = id => { const f = state.list.find(c => c.id === id); if (f) { state.cur = { ...f }; state.evidence = null; render(); } };

  function collect() {
    const c = state.cur;
    c.name = document.getElementById('ac-name').value;
    c.endpoint_id = +document.getElementById('ac-ep').value;
    c.environment_id = +document.getElementById('ac-env').value;
    c.status = document.getElementById('ac-status').value;
    c.reviewed_by = document.getElementById('ac-reviewer').value.trim();
    try { c.steps = JSON.parse(document.getElementById('ac-steps').value || '[]'); } catch (e) { throw new Error('steps JSON 格式错误'); }
    const authId = +document.getElementById('ac-auth').value;
    if (authId && c.steps[0]) c.steps[0].auth_ref = authId;
    try { c.variables = JSON.parse(document.getElementById('ac-vars').value || '{}'); } catch (e) { throw new Error('变量 JSON 格式错误'); }
    for (const [id, field] of [['ac-setup','setup_steps'], ['ac-teardown','teardown_steps']]) {
      try { c[field] = JSON.parse(document.getElementById(id).value || '[]'); } catch (e) { throw new Error(field + ' JSON 格式错误'); }
      if (!Array.isArray(c[field])) throw new Error(field + ' 必须是数组');
    }
    c.cleanup_policy = { ...(c.cleanup_policy || {}), enabled: true,
      on_failure: document.getElementById('ac-cleanup-on-failure').value };
    c.required_variables = document.getElementById('ac-required-vars').value.split(',').map(x=>x.trim()).filter(Boolean);
    const idVar = document.getElementById('ac-resource-id-var').value.trim();
    c.resource_plan = { ...(c.resource_plan || {}), id_variable: idVar };
    c.pre_script = document.getElementById('ac-pre').value;
    c.post_script = document.getElementById('ac-post').value;
    return c;
  }

  window.__apiCaseSave = async () => {
    try {
      const c = collect();
      const saved = c.id
        ? await __apiCaseReq('/api-cases/' + c.id, { method: 'PUT', body: JSON.stringify({...c, version: c.version}) })
        : await __apiCaseReq('/api-cases', { method: 'POST', body: JSON.stringify(c) });
      state.cur = { ...saved };
      await load();
      state.cur = { ...saved };
      render();
      const msg = document.getElementById('ac-msg');
      if (msg) msg.textContent = `已保存 v${saved.version}`;
      return saved;
    } catch (e) { const m = document.getElementById('ac-msg'); if (m) m.textContent = '保存失败：' + e.message; throw e; }
  };
  window.__apiCaseRunNow = async () => {
    try {
      const saved = await window.__apiCaseSave();
      if (saved?.id) await window.__apiCaseRun(saved.id);
    } catch (e) { const m = document.getElementById('ac-msg'); if (m) m.textContent = e.message; }
  };
  window.__apiCaseRun = async id => {
    try {
      const current = state.cur && state.cur.id === id ? state.cur : state.list.find(c=>c.id===id);
      const hasWriteStep = (current?.steps || []).some(s =>
        ['POST', 'PUT', 'PATCH', 'DELETE'].includes(String(s?.method || '').toUpperCase()));
      const lifecycle = current && ((current.setup_steps||[]).length || (current.teardown_steps||[]).length);
      let body = {};
      if (lifecycle || hasWriteStep) {
        const message = lifecycle
          ? '该用例包含 setup/写操作或清理。确认仅在已授权测试环境运行，并允许按策略执行清理？'
          : '该用例包含写请求。确认仅在已授权测试环境运行，并允许本次写操作？';
        if (!confirm(message)) return;
        body = { confirm_write_scope: true };
        if (lifecycle) body.allow_cleanup = true;
      }
      state.evidence = await __apiCaseReq('/api-cases/' + id + '/run', { method: 'POST', body: JSON.stringify(body) });
      render();
    } catch (e) { alert('运行失败：' + e.message); }
  };
  window.__apiCaseRevalidate = async id => {
    try {
      const r = await __apiCaseReq(`/api-cases/${id}/scenario/revalidate`, {
        method: 'POST', body: JSON.stringify({ version: state.cur?.version }) });
      alert(r.valid ? `校验通过，新版本 v${r.version}；仍需人工评审后启用。` : '仍有问题：\n' + r.issues.map(i => i.code + ': ' + i.message).join('\n'));
      const fresh = await __apiCaseReq('/api-cases/' + id);
      state.cur = { ...fresh }; await load(); state.cur = { ...fresh }; render();
    } catch (e) { alert('重新校验失败：' + e.message); }
  };
  window.__apiCaseDel = async id => { if (!confirm('确认删除？')) return; await __apiCaseReq('/api-cases/' + id, { method: 'DELETE' }); state.cur = null; await load(); };

  function endpointCheckboxes() {
    const box = document.getElementById('ac-spec-endpoints');
    if (!box) return;
    const eps = state.specEndpoints || [];
    box.innerHTML = eps.length ? `<div style="max-height:180px;overflow:auto;border:1px solid #e5e7eb;padding:8px;border-radius:6px">
      ${eps.map(e => `<label style="display:block"><input type="checkbox" class="ac-ep-check" value="${__apiCaseEsc(e.endpoint_id)}" checked>
        <span class="tag gray">${e.method}</span> ${__apiCaseEsc(e.path)}</label>`).join('')}</div>` : '该规格没有可选择的接口';
  }

  window.__apiCaseSpecChanged = async () => {
    const id = +document.getElementById('ac-spec').value;
    state.spec = state.specs.find(s => s.id === id) || null;
    if (state.spec) {
      // 列表不含 content，重新上传同内容代价高；通过生成批次无法取规格，因此使用规格详情接口。
      try { state.spec = await __apiCaseReq('/api-specs/' + id); state.specEndpoints = state.spec.endpoints || []; }
      catch (e) { state.specEndpoints = []; }
    } else state.specEndpoints = [];
    endpointCheckboxes();
  };

  window.__apiCaseUploadSpec = async () => {
    const msg = document.getElementById('ac-gen-msg');
    try {
      const file = document.getElementById('ac-spec-file').files[0];
      const url = document.getElementById('ac-spec-url').value.trim();
      let body = { project_id: state.projectId, source_type: url ? 'url' : 'upload', import_endpoints: true };
      if (url) body.source_ref = url;
      else if (file) body.content = await file.text();
      else throw new Error('请选择文件或填写 URL');
      state.spec = await __apiCaseReq('/api-specs', { method: 'POST', body: JSON.stringify(body) });
      state.specEndpoints = state.spec.endpoints || [];
      endpointCheckboxes();
      msg.textContent = `规格 #${state.spec.id} 已解析：${state.specEndpoints.length} 个接口`;
      const specs = await __apiCaseReq('/api-specs?project_id=' + state.projectId);
      state.specs = specs || [];
    } catch (e) { msg.textContent = '规格解析失败：' + e.message; }
  };

  window.__apiCaseGenerate = async () => {
    const msg = document.getElementById('ac-gen-msg');
    try {
      if (!state.spec) throw new Error('请先选择或解析规格');
      const endpointKeys = [...document.querySelectorAll('.ac-ep-check:checked')].map(x => x.value);
      if (!endpointKeys.length) throw new Error('请至少选择一个接口');
      state.busy = true; msg.textContent = '正在生成和转换候选，请勿重复提交…';
      const body = {
        project_id: state.projectId, spec_id: state.spec.id,
        environment_id: +document.getElementById('ac-gen-env').value,
        auth_id: +document.getElementById('ac-gen-auth').value,
        base_url: document.getElementById('ac-gen-base').value.trim(),
        requirement: document.getElementById('ac-gen-req').value.trim(),
        endpoint_keys: endpointKeys,
        confirm_write_scope: document.getElementById('ac-gen-write').checked,
      };
      state.batch = await __apiCaseReq('/api-generation-batches', { method: 'POST', body: JSON.stringify(body) });
      msg.textContent = `生成完成：${(state.batch.items||[]).length} 项，请审核后入库`;
      render();
    } catch (e) { msg.textContent = '生成失败：' + e.message; }
    finally { state.busy = false; }
  };

  window.__apiCaseOpenBatch = async id => {
    try { state.batch = await __apiCaseReq('/api-generation-batches/' + id); render(); }
    catch (e) { alert(e.message); }
  };

  window.__apiCaseImport = async () => {
    const msg = document.getElementById('ac-gen-msg');
    try {
      const indexes = [...document.querySelectorAll('.ac-gen-check:checked')].map(x => +x.dataset.index);
      if (!indexes.length) throw new Error('请选择待入库候选');
      const r = await __apiCaseReq(`/api-generation-batches/${state.batch.id}/import`, {
        method: 'POST', body: JSON.stringify({ indexes })});
      alert(`已保存草稿 ${r.imported.length} 条，已存在 ${r.existing.length} 条。请回到用例页编辑、试跑并评审启用。`);
      state.batch = await __apiCaseReq('/api-generation-batches/' + state.batch.id);
      await load();
    } catch (e) { if (msg) msg.textContent = '入库失败：' + e.message; else alert(e.message); }
  };

  window.__apiCaseScenarioGenerate = async () => {
    const msg = document.getElementById('ac-scenario-msg');
    try {
      if (!state.spec) throw new Error('请先在上方选择或解析 OpenAPI 规格');
      const requirement = document.getElementById('ac-gen-req').value.trim();
      if (!requirement) throw new Error('请填写需求');
      msg.textContent = '正在检索当前项目知识并校验场景…';
      state.scenarioBatch = await __apiCaseReq('/scenario-batches', { method: 'POST', body: JSON.stringify({
        project_id: state.projectId, spec_id: state.spec.id, requirement, model_kind: 'mock' }) });
      state.evaluation = null;
      await load();
      state.scenarioBatch = await __apiCaseReq('/scenario-batches/' + state.scenarioBatch.id);
      render();
    } catch (e) { if (msg) msg.textContent = '场景生成失败：' + e.message; else alert(e.message); }
  };

  window.__apiCaseScenarioOpen = async id => {
    try { state.scenarioBatch = await __apiCaseReq('/scenario-batches/' + id); state.evaluation = null; render(); }
    catch (e) { alert(e.message); }
  };

  window.__apiCaseScenarioImport = async () => {
    const msg = document.getElementById('ac-scenario-msg');
    try {
      const indexes = [...document.querySelectorAll('.ac-scenario-check:checked')].map(x => +x.dataset.index);
      if (!indexes.length) throw new Error('没有选中的合法场景；问题场景不可导入');
      const environmentId = +(document.getElementById('ac-gen-env')?.value || 0);
      const r = await __apiCaseReq(`/scenario-batches/${state.scenarioBatch.id}/import`, {
        method: 'POST', body: JSON.stringify({ indexes, environment_id: environmentId }) });
      msg.textContent = `已导入草稿 ${r.imported.length} 条；不会自动启用。请试跑、人工评审后启用。`;
      await load();
      state.scenarioBatch = await __apiCaseReq('/scenario-batches/' + state.scenarioBatch.id);
      render();
      alert(`已保存草稿 ${r.imported.length} 条。请在“用例与试跑”中验证后再评审启用。`);
    } catch (e) { if (msg) msg.textContent = '导入被阻断：' + e.message; else alert(e.message); }
  };

  window.__apiCaseRunEvaluation = async () => {
    const msg = document.getElementById('ac-scenario-msg');
    try {
      if (!state.spec) throw new Error('请先选择固定 OpenAPI 规格');
      msg.textContent = '正在运行固定数据集（Mock），不会发起真实 HTTP 执行…';
      state.evaluation = await __apiCaseReq('/scenario-evaluations', { method: 'POST', body: JSON.stringify({
        project_id: state.projectId, spec_id: state.spec.id }) });
      state.scenarioBatch = null;
      await load();
      state.evaluation = await __apiCaseReq('/scenario-evaluations/' + state.evaluation.id);
      render();
    } catch (e) { if (msg) msg.textContent = '评测失败：' + e.message; else alert(e.message); }
  };

  window.__apiCaseEvaluationOpen = async id => {
    try { state.evaluation = await __apiCaseReq('/scenario-evaluations/' + id); state.scenarioBatch = null; render(); }
    catch (e) { alert(e.message); }
  };

  window.__apiCaseCreateSuite = async () => {
    const msg = document.getElementById('ac-suite-msg');
    try {
      const ids = [...document.getElementById('ac-suite-cases').selectedOptions].map(x => +x.value);
      if (!ids.length) throw new Error('请选择至少一个用例');
      let variables = {};
      try { variables = JSON.parse(document.getElementById('ac-suite-vars').value || '{}'); }
      catch (e) { throw new Error('套件变量必须是合法 JSON'); }
      const body = { project_id: state.projectId, name: document.getElementById('ac-suite-name').value.trim(),
        environment_id: +document.getElementById('ac-suite-env').value,
        fail_strategy: document.getElementById('ac-suite-fail').value, variables,
        cases: ids.map((case_id, sort_order) => ({ case_id, sort_order })) };
      const s = await __apiCaseReq('/api-suites', { method: 'POST', body: JSON.stringify(body) });
      msg.textContent = `套件 #${s.id} 已创建`;
      state.suites = await __apiCaseReq('/api-suites?project_id=' + state.projectId);
      render();
    } catch (e) { msg.textContent = '创建失败：' + e.message; }
  };

  window.__apiCaseSuiteRun = async id => {
    if (!confirm('确认运行该套件？写接口可能修改测试环境数据。')) return;
    try {
      state.suiteEvidence = await __apiCaseReq(`/api-suites/${id}/run`, {
        method: 'POST', body: JSON.stringify({ confirm_write_scope: true }) });
      state.tab = 'suites'; render();
    } catch (e) { alert('套件未启动/执行失败：' + e.message); }
  };

  load().catch(e => { el.innerHTML = `<div class="alert">${__apiCaseEsc(e.message)}</div>`; });
};
