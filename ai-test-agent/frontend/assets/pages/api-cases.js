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
  if (!r.ok) { let m = t; try { m = JSON.parse(t).detail || t; } catch (e) {} throw new Error(m); }
  return t ? JSON.parse(t) : null;
};
const __apiCaseEsc = s => String(s == null ? '' : s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));

window.PAGES['api-cases'] = function (parts, el) {
  const state = { list: [], cur: null, eps: [], envs: [], projectId: 1, evidence: null };

  async function load() {
    const [list, eps, envs] = await Promise.all([
      __apiCaseReq('/api-cases?project_id=' + state.projectId),
      __apiCaseReq('/api-endpoints?project_id=' + state.projectId),
      __apiCaseReq('/api-environments?project_id=' + state.projectId),
    ]);
    state.list = list || []; state.eps = eps || []; state.envs = envs || [];
    render();
  }

  function blank() {
    return { id: 0, project_id: state.projectId, name: '', description: '', endpoint_id: 0,
      environment_id: (state.envs.find(e=>e.is_default)||{}).id || 0, steps: [], variables: {},
      pre_script: '', post_script: '', status: 'draft', tags: [] };
  }

  function render() {
    const rows = (state.list || []).map(c => `<tr style="cursor:pointer" class="${state.cur && state.cur.id===c.id?'sel':''}" onclick="__apiCaseSel(${c.id})">
      <td>${__apiCaseEsc(c.name)}</td>
      <td><span class="tag ${c.status==='enabled'?'green':c.status==='draft'?'gray':'blue'}">${c.status}</span></td>
      <td class="muted">${(c.steps||[]).length} 步</td>
      <td><button class="btn ghost small" onclick="event.stopPropagation();__apiCaseRun(${c.id})">运行</button></td></tr>`).join('')
      || '<tr><td colspan="4" class="empty">暂无用例</td></tr>';

    const c = state.cur;
    el.innerHTML = `
      <div style="display:flex;gap:14px;align-items:flex-start">
        <div class="card" style="width:360px;flex-shrink:0"><h3>API 用例</h3>
          <button class="btn primary" style="margin-bottom:10px" onclick="__apiCaseNew()">+ 新建用例</button>
          <table><thead><tr><th>名称</th><th>状态</th><th>步骤</th><th>操作</th></tr></thead>
          <tbody>${rows}</tbody></table></div>
        <div style="flex:1;min-width:520px">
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
    return `<div class="card"><h3>${c.id?'编辑用例 #'+c.id:'新建用例'}</h3>
      <div class="form-row"><label>名称</label><input id="ac-name" class="ipt" value="${__apiCaseEsc(c.name)}"></div>
      <div style="display:flex;gap:10px;flex-wrap:wrap">
        <div style="flex:2;min-width:200px"><label class="muted">起始接口</label><select id="ac-ep" class="ipt">${epOpts}</select></div>
        <div style="flex:1;min-width:160px"><label class="muted">环境</label><select id="ac-env" class="ipt">${envOpts}</select></div>
        <div style="flex:1;min-width:120px"><label class="muted">状态</label><select id="ac-status" class="ipt">
          ${['draft','ready','enabled'].map(s=>`<option ${c.status===s?'selected':''}>${s}</option>`).join('')}</select></div>
      </div>
      <div class="form-row"><label>流程步骤 steps (JSON)</label>
        <textarea id="ac-steps" class="ipt" rows="9" style="width:100%;font-family:monospace" placeholder='示例：
[
  {"type":"request","name":"登录","endpoint_id":1},
  {"type":"if","name":"vip","condition":"role==\"vip\"","then":[],"else":[]},
  {"type":"loop","name":"遍历","count":3,"item_var":"i","body":[{"type":"request","endpoint_id":2}]},
  {"type":"wait","name":"等待","ms":500}
]'>${__apiCaseEsc(JSON.stringify(c.steps||[],null,2))}</textarea></div>
      <div class="form-row"><label>用例变量 (JSON)</label>
        <textarea id="ac-vars" class="ipt" rows="3" style="width:100%;font-family:monospace">${__apiCaseEsc(JSON.stringify(c.variables||{},null,2))}</textarea></div>
      <div class="form-row"><label>前置脚本</label><textarea id="ac-pre" class="ipt" rows="3" style="width:100%;font-family:monospace">${__apiCaseEsc(c.pre_script||'')}</textarea></div>
      <div class="form-row"><label>后置脚本</label><textarea id="ac-post" class="ipt" rows="3" style="width:100%;font-family:monospace">${__apiCaseEsc(c.post_script||'')}</textarea></div>
      <div style="display:flex;gap:8px;margin-top:8px">
        <button class="btn primary" onclick="__apiCaseSave()">保存</button>
        <button class="btn ghost" onclick="__apiCaseRunNow()">保存并运行</button>
        ${c.id?`<button class="btn ghost" onclick="__apiCaseDel(${c.id})">删除</button>`:''}
      </div>
      <div id="ac-msg" class="hint"></div>
    </div>`;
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

  window.__apiCaseNew = () => { state.cur = blank(); state.evidence = null; render(); };
  window.__apiCaseSel = id => { const f = state.list.find(c => c.id === id); if (f) { state.cur = { ...f }; state.evidence = null; render(); } };

  function collect() {
    const c = state.cur;
    c.name = document.getElementById('ac-name').value;
    c.endpoint_id = +document.getElementById('ac-ep').value;
    c.environment_id = +document.getElementById('ac-env').value;
    c.status = document.getElementById('ac-status').value;
    try { c.steps = JSON.parse(document.getElementById('ac-steps').value || '[]'); } catch (e) { throw new Error('steps JSON 格式错误'); }
    try { c.variables = JSON.parse(document.getElementById('ac-vars').value || '{}'); } catch (e) { throw new Error('变量 JSON 格式错误'); }
    c.pre_script = document.getElementById('ac-pre').value;
    c.post_script = document.getElementById('ac-post').value;
    return c;
  }

  window.__apiCaseSave = async () => {
    try {
      const c = collect();
      if (c.id) await __apiCaseReq('/api-cases/' + c.id, { method: 'PUT', body: JSON.stringify(c) });
      else await __apiCaseReq('/api-cases', { method: 'POST', body: JSON.stringify(c) });
      await load();
    } catch (e) { const m = document.getElementById('ac-msg'); if (m) m.textContent = '保存失败：' + e.message; }
  };
  window.__apiCaseRunNow = async () => {
    try {
      await window.__apiCaseSave();
      const c = state.list.find(x => x.name === state.cur.name) || state.list[state.list.length-1];
      if (c) await window.__apiCaseRun(c.id);
    } catch (e) { const m = document.getElementById('ac-msg'); if (m) m.textContent = e.message; }
  };
  window.__apiCaseRun = async id => {
    try { state.evidence = await __apiCaseReq('/api-cases/' + id + '/run', { method: 'POST' }); render(); }
    catch (e) { alert('运行失败：' + e.message); }
  };
  window.__apiCaseDel = async id => { if (!confirm('确认删除？')) return; await __apiCaseReq('/api-cases/' + id, { method: 'DELETE' }); state.cur = null; await load(); };

  load().catch(e => { el.innerHTML = `<div class="alert">${__apiCaseEsc(e.message)}</div>`; });
};
