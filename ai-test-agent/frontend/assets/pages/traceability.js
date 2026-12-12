/* P2-03 需求—接口—场景—用例—运行追溯矩阵 */
'use strict';
window.PAGES = window.PAGES || {};
const __traceEsc = s => String(s == null ? '' : s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
async function __traceReq(path, opts = {}) {
  const headers = {'Content-Type': 'application/json'};
  const tok = localStorage.getItem('at_token') || '';
  if (tok) headers.Authorization = 'Bearer ' + tok;
  const r = await fetch('/api' + path, {...opts, headers});
  if (r.status === 204) return null;
  const text = await r.text();
  if (!r.ok) { let msg = text; try { const j = JSON.parse(text); msg = typeof j.detail === 'string' ? j.detail : JSON.stringify(j.detail || j); } catch (e) {} throw new Error(msg); }
  return text ? JSON.parse(text) : null;
}

window.PAGES['traceability'] = function (parts, el) {
  const state = {projectId: +(localStorage.getItem('at_project_id') || 1), cov: null,
    requirements: [], impacts: [], selectedCase: null, selectedImpact: null, filter: 'all', error: ''};
  const pct = x => ((Number(x || 0) * 100).toFixed(1) + '%');
  const tag = (text, cls = 'gray') => `<span class="tag ${cls}">${__traceEsc(text)}</span>`;

  async function load() {
    try {
      state.error = '';
      const [cov, reqs, impacts] = await Promise.all([
        __traceReq('/trace/coverage?project_id=' + state.projectId),
        __traceReq('/trace/requirements?project_id=' + state.projectId),
        __traceReq('/trace/impacts?project_id=' + state.projectId),
      ]);
      state.cov = cov; state.requirements = reqs || []; state.impacts = impacts || [];
      render();
    } catch (e) { state.error = e.message; render(); }
  }

  function render() {
    const c = state.cov;
    if (!c) { el.innerHTML = `<div class="page-head"><h2>追溯矩阵</h2></div>${state.error ? `<div class="alert">${__traceEsc(state.error)}</div>` : '<div class="empty">加载中…</div>'}`; return; }
    const cards = [
      ['需求覆盖', pct(c.requirement.rate), `${c.requirement.covered}/${c.requirement.total} 条`],
      ['接口覆盖', pct(c.endpoint.rate), `${c.endpoint.covered}/${c.endpoint.total} 个`],
      ['场景覆盖', pct(c.scenario.rate), `${c.scenario.covered}/${c.scenario.total} 个`],
      ['断言覆盖', pct(c.assertion.rate), `${c.assertion.covered}/${c.assertion.total} 条基线断言`],
      ['有效用例', `${c.case.effective}/${c.case.total}`, `${c.case.excluded.length} 个排除/待复核`],
      ['最近运行通过', pct(c.execution.pass_rate), `${c.execution.passed}/${c.execution.cases_with_run} 有运行；${c.execution.no_run} 未运行`],
    ].map(([label, value, hint]) => `<div class="stat-card"><div class="stat-label">${label}</div><div class="stat-value">${value}</div><div class="hint">${hint}</div></div>`).join('');
    const reqRows = c.requirement.items.filter(x => state.filter === 'all' || (state.filter === 'uncovered' ? !x.covered : true)).map(r => `<tr>
      <td class="mono">${__traceEsc(r.req_key)}</td><td>${__traceEsc(r.title)}</td>
      <td>${r.covered ? tag('已覆盖', 'green') : tag('未覆盖', 'red')}</td>
      <td>${r.declared_endpoint_ids.length} / ${r.covered_endpoint_ids.length}</td>
      <td>${r.effective_case_ids.length ? r.effective_case_ids.map(id => `<a class="link" href="javascript:void(0)" onclick="__traceCase(${id})">#${id}</a>`).join(' ') : '<span class="muted">无有效用例</span>'}</td>
      <td><button class="btn ghost small" onclick="__traceMatrix(${r.requirement_id})">查看链路</button></td></tr>`).join('');
    const epRows = c.endpoint.items.map(x => `<tr><td>${tag(x.method, x.covered ? 'green' : 'gray')}</td>
      <td class="mono">${__traceEsc(x.path)}</td><td>${x.covered ? tag('已覆盖', 'green') : tag('未覆盖', 'red')}</td>
      <td>${(x.effective_case_ids || []).map(id => `<a class="link" href="javascript:void(0)" onclick="__traceCase(${id})">#${id}</a>`).join(' ') || '<span class="muted">—</span>'}</td></tr>`).join('');
    const excluded = c.case.excluded.map(x => `<tr><td><a class="link" href="javascript:void(0)" onclick="__traceCase(${x.case_id})">#${x.case_id} ${__traceEsc(x.name)}</a></td>
      <td>${tag(x.state, x.state === 'needs_change_review' ? 'orange' : 'gray')}</td><td>${__traceEsc(x.reason)}</td><td>v${x.version}</td></tr>`).join('');
    const impacts = state.impacts.map(i => `<tr><td>#${i.id}</td><td>${tag(i.kind)} ${i.status === 'pending' ? tag('待复核', 'orange') : tag('已确认', 'green')}</td>
      <td>${(i.changes || []).length} 项变更</td><td>${__traceEsc(i.created_at)}</td>
      <td><button class="btn ghost small" onclick="__traceImpact(${i.id})">${i.status === 'pending' ? '逐项复核' : '查看'}</button></td></tr>`).join('');
    el.innerHTML = `<div class="page-head"><div><h2>需求—接口—用例—运行追溯</h2><div class="hint">只统计 enabled、approved、无待复核变更的用例；blocked/skipped 不计为通过。覆盖率分母为 0 时显示 0%。</div></div>
      <div><button class="btn ghost" onclick="__traceSync()">同步追溯</button> <button class="btn primary" onclick="__traceNewRequirement()">新增需求</button></div></div>
      ${state.error ? `<div class="alert">${__traceEsc(state.error)}</div>` : ''}
      <div class="stats-grid">${cards}</div>
      <div class="card" style="margin-top:12px"><h3>需求覆盖
        <select class="ipt" style="width:150px;display:inline-block" onchange="__traceFilter(this.value)"><option value="all" ${state.filter==='all'?'selected':''}>全部需求</option><option value="uncovered" ${state.filter==='uncovered'?'selected':''}>仅未覆盖</option></select></h3>
        <div class="table-wrap"><table><thead><tr><th>需求</th><th>标题</th><th>状态</th><th>声明/已覆盖接口</th><th>有效用例</th><th>链路</th></tr></thead><tbody>${reqRows || '<tr><td colspan="6" class="empty">暂无需求；请新增或执行同步</td></tr>'}</tbody></table></div></div>
      <div style="display:grid;grid-template-columns:1.2fr 1fr;gap:12px;margin-top:12px">
        <div class="card"><h3>接口覆盖</h3><div class="table-wrap" style="max-height:360px;overflow:auto"><table><thead><tr><th>方法</th><th>路径</th><th>状态</th><th>有效用例</th></tr></thead><tbody>${epRows}</tbody></table></div></div>
        <div class="card"><h3>排除/待复核用例</h3><div class="table-wrap" style="max-height:360px;overflow:auto"><table><thead><tr><th>用例</th><th>状态</th><th>原因</th><th>版本</th></tr></thead><tbody>${excluded || '<tr><td colspan="4" class="empty">无排除项</td></tr>'}</tbody></table></div></div>
      </div>
      <div class="card" style="margin-top:12px"><h3>变更影响</h3><div class="table-wrap"><table><thead><tr><th>ID</th><th>类型/状态</th><th>变更</th><th>时间</th><th>操作</th></tr></thead><tbody>${impacts || '<tr><td colspan="5" class="empty">暂无影响分析；可通过 API 对两个规格版本或需求变更发起分析</td></tr>'}</tbody></table></div></div>
      <div id="trace-detail">${renderDetail()}</div>`;
  }

  function renderDetail() {
    if (state.selectedCase) {
      const d = state.selectedCase;
      const runs = (d.runs || []).map(r => `<tr><td>#${r.id}</td><td>${tag(r.status, r.status==='passed'?'green':'red')}</td>
        <td>v${r.case_version || '?'}</td><td class="mono" title="${__traceEsc(r.case_content_hash)}">${__traceEsc(String(r.case_content_hash || '').slice(0,12))}</td>
        <td><a class="link" href="${r.report_url}" target="_blank" rel="noopener">报告/证据</a></td></tr>`).join('');
      return `<div class="card" style="margin-top:12px"><h3>用例 #${d.case.id} ${__traceEsc(d.case.name)}
        <button class="btn ghost small" style="float:right" onclick="__traceCloseDetail()">关闭</button></h3>
        <div>需求：${(d.requirements||[]).map(x=>tag(x.req_key)).join(' ')||'—'} 接口：${(d.endpoints||[]).map(x=>tag(x.method+' '+x.path)).join(' ')||'—'} 缺陷：${(d.defects||[]).map(x=>tag(x,'red')).join(' ')||'—'}</div>
        <p class="hint">当前 v${d.case.version} · hash ${__traceEsc(d.case.content_hash)}；历史运行保留各自版本，不随编辑改变。</p>
        <table><thead><tr><th>Run</th><th>结果</th><th>冻结版本</th><th>内容 hash</th><th>下钻</th></tr></thead><tbody>${runs || '<tr><td colspan="5" class="empty">尚无运行</td></tr>'}</tbody></table></div>`;
    }
    if (state.selectedImpact) {
      const i = state.selectedImpact;
      const rows = (i.items || []).map(x => `<tr><td>#${x.case_id} ${__traceEsc(x.name)}</td><td>v${x.version}</td>
        <td>${tag(x.status, x.status==='confirmed'?'green':'orange')}</td>
        <td>${(x.affected||[]).map(a=>__traceEsc((a.method||'需求')+' '+(a.path||a.req_key||a.reason||''))).join('<br>')}
            <div class="hint">${(x.assertions||[]).map(a=>__traceEsc('断言 '+a.target+' '+a.path)).join('；')}</div></td>
        <td>${x.status==='needs_change_review'?`<button class="btn primary small" onclick="__traceConfirm(${i.id},${x.case_id})">确认当前版本</button>`:`${__traceEsc(x.confirmed_by||'')} ${__traceEsc(x.note||'')}`}</td></tr>`).join('');
      return `<div class="card" style="margin-top:12px"><h3>影响分析 #${i.id}<button class="btn ghost small" style="float:right" onclick="__traceCloseDetail()">关闭</button></h3>
        <p class="hint">确认只记录人工复核结论，不自动修改用例；若用例在分析后再次变化，后端会拒绝确认并要求重新分析。</p>
        <table><thead><tr><th>用例</th><th>分析时版本</th><th>复核状态</th><th>影响位置</th><th>操作</th></tr></thead><tbody>${rows || '<tr><td colspan="5" class="empty">无受影响用例</td></tr>'}</tbody></table></div>`;
    }
    return '';
  }

  window.__traceFilter = v => { state.filter = v; render(); };
  window.__traceSync = async () => {
    try { await __traceReq('/trace/sync', {method:'POST', body:JSON.stringify({project_id:state.projectId})}); await load(); }
    catch (e) { alert('同步失败：' + e.message); }
  };
  window.__traceNewRequirement = async () => {
    const key = prompt('需求编号（如 REQ-1024）'); if (!key) return;
    const title = prompt('需求标题') || key;
    try { await __traceReq('/trace/requirements', {method:'POST', body:JSON.stringify({project_id:state.projectId, req_key:key, title})}); await load(); }
    catch (e) { alert('新增失败：' + e.message); }
  };
  window.__traceCase = async id => {
    try { state.selectedImpact = null; state.selectedCase = await __traceReq('/trace/cases/' + id); render(); }
    catch (e) { alert('加载用例追溯失败：' + e.message); }
  };
  window.__traceMatrix = async reqId => {
    try {
      const data = await __traceReq('/trace/matrix?project_id=' + state.projectId + '&requirement_id=' + reqId);
      const ids = [...new Set((data.links||[]).map(x=>x.case_id).filter(Boolean))];
      if (ids.length) await window.__traceCase(ids[0]);
      else alert('该需求暂未关联用例；可通过需求维护接口的 case_ids 建立关联。');
    } catch (e) { alert('加载链路失败：' + e.message); }
  };
  window.__traceImpact = async id => {
    try { state.selectedCase = null; state.selectedImpact = await __traceReq('/trace/impacts/' + id); render(); }
    catch (e) { alert('加载影响失败：' + e.message); }
  };
  window.__traceConfirm = async (impactId, caseId) => {
    const note = prompt('复核说明（必填）', '已核对变更与断言，确认当前版本');
    if (!note) return;
    try { state.selectedImpact = await __traceReq(`/trace/impacts/${impactId}/confirm`, {method:'POST', body:JSON.stringify({case_id:caseId, note})}); await load(); state.selectedImpact = await __traceReq('/trace/impacts/' + impactId); render(); }
    catch (e) { alert('确认失败：' + e.message); }
  };
  window.__traceCloseDetail = () => { state.selectedCase = null; state.selectedImpact = null; render(); };
  load();
};
