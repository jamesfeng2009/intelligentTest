/* 环境与变量池（api_environments + api_variable_pool） */
'use strict';
window.PAGES = window.PAGES || {};

const __apiEnvReq = async (path, opts = {}) => {
  const headers = { 'Content-Type': 'application/json' };
  const tok = localStorage.getItem('at_token') || '';
  if (tok) headers['Authorization'] = 'Bearer ' + tok;
  const r = await fetch('/api' + path, { ...opts, headers });
  if (r.status === 204) return null;
  const t = await r.text();
  if (!r.ok) { let m = t; try { m = JSON.parse(t).detail || t; } catch (e) {} throw new Error(m); }
  return t ? JSON.parse(t) : null;
};
const __apiEnvEsc = s => String(s == null ? '' : s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));

window.PAGES['api-env'] = function (parts, el) {
  const state = { envs: [], vars: [], curEnv: null, projectId: +(localStorage.getItem('at_project_id') || 1), testDataPolicy: {} };

  async function load() {
    const [envs, vars, policy] = await Promise.all([
      __apiEnvReq('/api-environments?project_id=' + state.projectId),
      __apiEnvReq('/api-variables?project_id=' + state.projectId + '&environment_id=0'),
      __apiEnvReq('/projects/' + state.projectId + '/test-data-policy').catch(() => ({ policy: {} })),
    ]);
    state.envs = envs || []; state.vars = vars || []; state.testDataPolicy = policy.policy || {};
    if (!state.curEnv && state.envs.length) state.curEnv = state.envs[0];
    render();
  }

  function blankEnv() { return { id: 0, project_id: state.projectId, name: '', base_url: '', headers: {}, variables: {}, is_default: false, environment_type: 'test', cleanup_allowed: false, cleanup_methods: ['DELETE'], cleanup_path_whitelist: [] }; }

  function render() {
    const envRows = (state.envs || []).map(e => `<tr style="cursor:pointer" class="${state.curEnv && state.curEnv.id===e.id?'sel':''}" onclick="__apiEnvSel(${e.id})">
      <td>${e.is_default?'<span class="tag green">默认</span>':''} ${__apiEnvEsc(e.name)}</td>
      <td class="mono muted">${__apiEnvEsc(e.base_url||'')}</td>
      <td>${Object.keys(e.variables||{}).length} 变量</td>
      <td>${e.is_default?'':`<a class="link" href="javascript:void(0)" onclick="__apiEnvDef(${e.id})">设为默认</a>`}</td></tr>`).join('')
      || '<tr><td colspan="4" class="empty">暂无环境</td></tr>';

    const c = state.curEnv;
    const varRows = (state.vars || []).map(v => `<tr>
      <td class="mono">${__apiEnvEsc(v.key)}</td>
      <td class="mono">${__apiEnvEsc(v.value)}</td>
      <td><span class="tag gray">${__apiEnvEsc(v.source)}</span></td>
      <td>${v.environment_id===0?'全局':'#'+v.environment_id}</td>
      <td><a class="link" href="javascript:void(0)" onclick="__apiEnvDelVar(${v.id})">删</a></td></tr>`).join('')
      || '<tr><td colspan="5" class="empty">暂无变量</td></tr>';

    el.innerHTML = `
      <div style="display:flex;gap:14px;align-items:flex-start">
        <div class="card" style="width:460px;flex-shrink:0"><h3>环境管理</h3>
          <button class="btn primary" style="margin-bottom:10px" onclick="__apiEnvNew()">+ 新建环境</button>
          <table><thead><tr><th>名称</th><th>Base URL</th><th>变量</th><th>操作</th></tr></thead>
          <tbody>${envRows}</tbody></table>
          ${c ? envEditor(c) : '<div class="empty" style="padding:30px;text-align:center">选择或新建环境</div>'}
        </div>
        <div class="card" style="flex:1;min-width:380px"><h3>测试数据与变量池</h3>
          <div style="padding:10px;border:1px solid #f0c36d;background:#fff8e6;border-radius:8px;margin-bottom:12px">
            <label><input type="checkbox" id="td-cleanup-project" ${state.testDataPolicy.cleanup_enabled?'checked':''}> <b>允许本项目测试数据清理</b>（总开关，默认关闭）</label>
            <div class="hint">还需逐个环境授权、用例声明资源路径并在运行时确认。生产环境始终禁止自动写/清理。</div>
            <button class="btn ghost small" style="margin-top:6px" onclick="__apiEnvSaveProjectPolicy()">保存项目策略</button>
          </div>
          <div style="display:flex;gap:8px;margin-bottom:10px;flex-wrap:wrap">
            <input id="nv-key" class="ipt" style="width:140px" placeholder="变量名，如 token">
            <input id="nv-val" class="ipt" style="flex:1;min-width:140px" placeholder="值">
            <button class="btn primary" onclick="__apiEnvAddVar()">添加/更新</button>
          </div>
          <table><thead><tr><th>Key</th><th>Value</th><th>来源</th><th>作用域</th><th></th></tr></thead>
          <tbody>${varRows}</tbody></table>
          <div class="hint" style="margin-top:8px">用例执行时按「变量池 &lt; 环境变量 &lt; 用例变量」合并；请求中 {{var}} 自动替换。</div>
        </div>
      </div>`;
  }

  function envEditor(c) {
    return `<div style="margin-top:14px;border-top:1px solid #e5e7eb;padding-top:12px">
      <div class="form-row"><label>名称</label><input id="ev-name" class="ipt" value="${__apiEnvEsc(c.name)}"></div>
      <div class="form-row"><label>Base URL</label><input id="ev-base" class="ipt" value="${__apiEnvEsc(c.base_url||'')}" placeholder="https://api.example.com"></div>
      <div class="form-row"><label>默认头</label><textarea id="ev-headers" class="ipt" rows="4" style="width:100%;font-family:monospace">${__apiEnvEsc(JSON.stringify(c.headers||{},null,2))}</textarea></div>
      <div class="form-row"><label>环境变量</label><textarea id="ev-vars" class="ipt" rows="4" style="width:100%;font-family:monospace">${__apiEnvEsc(JSON.stringify(c.variables||{},null,2))}</textarea></div>
      <div class="form-row"><label>环境类型</label><select id="ev-type" class="ipt">
        ${[['test','测试'],['development','开发'],['staging','预发'],['production','生产（禁止自动写/清理）']].map(([v,n])=>`<option value="${v}" ${(c.environment_type||'test')===v?'selected':''}>${n}</option>`).join('')}
      </select></div>
      <div style="border:1px solid #e5e7eb;border-radius:6px;padding:8px;margin:8px 0">
        <label><input type="checkbox" id="ev-cleanup" ${c.cleanup_allowed?'checked':''}> 授权此环境执行受控清理（仍受项目总开关与路径白名单限制）</label>
        <div class="form-row" style="margin-top:6px"><label>允许的清理方法（逗号分隔）</label><input id="ev-cleanup-methods" class="ipt" value="${__apiEnvEsc((c.cleanup_methods||['DELETE']).join(','))}"></div>
        <div class="form-row"><label>清理路径白名单（JSON 数组，{id} 只匹配单段）</label>
          <textarea id="ev-cleanup-paths" class="ipt" rows="3" style="width:100%;font-family:monospace" placeholder='["/api/v1/products/{product_id}"]'>${__apiEnvEsc(JSON.stringify(c.cleanup_path_whitelist||[],null,2))}</textarea></div>
      </div>
      <label style="margin-right:10px"><input type="checkbox" id="ev-def" ${c.is_default?'checked':''}> 设为默认环境</label>
      <div style="margin-top:10px"><button class="btn primary" onclick="__apiEnvSave()">保存环境</button>
      <button class="btn ghost" style="margin-left:6px" onclick="__apiEnvDel(${c.id})">删除</button></div>
      <div id="ev-msg" class="hint"></div></div>`;
  }

  window.__apiEnvNew = () => { state.curEnv = blankEnv(); render(); };
  window.__apiEnvSel = id => { const f = state.envs.find(e => e.id === id); if (f) { state.curEnv = { ...f }; render(); } };
  window.__apiEnvDef = async id => { await __apiEnvReq('/api-environments/' + id + '/set-default', { method: 'POST' }); state.curEnv = null; await load(); };

  window.__apiEnvSave = async () => {
    try {
      const c = state.curEnv;
      c.name = document.getElementById('ev-name').value;
      c.base_url = document.getElementById('ev-base').value;
      try { c.headers = JSON.parse(document.getElementById('ev-headers').value || '{}'); } catch (e) { throw new Error('默认头 JSON 格式错误'); }
      try { c.variables = JSON.parse(document.getElementById('ev-vars').value || '{}'); } catch (e) { throw new Error('环境变量 JSON 格式错误'); }
      c.is_default = document.getElementById('ev-def').checked;
      c.environment_type = document.getElementById('ev-type').value;
      c.cleanup_allowed = document.getElementById('ev-cleanup').checked;
      c.cleanup_methods = document.getElementById('ev-cleanup-methods').value.split(',').map(x=>x.trim().toUpperCase()).filter(Boolean);
      try { c.cleanup_path_whitelist = JSON.parse(document.getElementById('ev-cleanup-paths').value || '[]'); } catch (e) { throw new Error('清理路径白名单必须是 JSON 数组'); }
      if (!Array.isArray(c.cleanup_path_whitelist)) throw new Error('清理路径白名单必须是数组');
      if (c.environment_type === 'production' && c.cleanup_allowed && !confirm('生产环境不能自动清理。仍要保存该授权配置吗？实际执行仍会被拒绝。')) return;
      if (c.id) await __apiEnvReq('/api-environments/' + c.id, { method: 'PUT', body: JSON.stringify(c) });
      else await __apiEnvReq('/api-environments', { method: 'POST', body: JSON.stringify(c) });
      state.curEnv = null; await load();
    } catch (e) { const m = document.getElementById('ev-msg'); if (m) m.textContent = '保存失败：' + e.message; }
  };
  window.__apiEnvSaveProjectPolicy = async () => {
    try {
      const enabled = document.getElementById('td-cleanup-project').checked;
      const r = await __apiEnvReq('/projects/' + state.projectId + '/test-data-policy', {
        method: 'PUT', body: JSON.stringify({ cleanup_enabled: enabled }) });
      state.testDataPolicy = r.policy || {};
      alert(enabled ? '项目清理总开关已开启；环境和运行时授权仍需单独确认。' : '项目清理总开关已关闭。');
    } catch (e) { alert('保存项目策略失败：' + e.message); }
  };
  window.__apiEnvDel = async id => { if (!confirm('确认删除该环境？')) return; await __apiEnvReq('/api-environments/' + id, { method: 'DELETE' }); state.curEnv = null; await load(); };
  window.__apiEnvAddVar = async () => {
    const k = document.getElementById('nv-key').value.trim(), v = document.getElementById('nv-val').value;
    if (!k) return;
    await __apiEnvReq('/api-variables', { method: 'POST', body: JSON.stringify({ project_id: state.projectId, environment_id: 0, key: k, value: v, source: 'manual' }) });
    await load();
  };
  window.__apiEnvDelVar = async id => { await __apiEnvReq('/api-variables/' + id, { method: 'DELETE' }); await load(); };

  load().catch(e => { el.innerHTML = `<div class="alert">${__apiEnvEsc(e.message)}</div>`; });
};
