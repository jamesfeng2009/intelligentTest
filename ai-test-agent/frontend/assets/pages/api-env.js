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
  const state = { envs: [], vars: [], curEnv: null, projectId: 1 };

  async function load() {
    const [envs, vars] = await Promise.all([
      __apiEnvReq('/api-environments?project_id=' + state.projectId),
      __apiEnvReq('/api-variables?project_id=' + state.projectId + '&environment_id=0'),
    ]);
    state.envs = envs || []; state.vars = vars || [];
    if (!state.curEnv && state.envs.length) state.curEnv = state.envs[0];
    render();
  }

  function blankEnv() { return { id: 0, project_id: state.projectId, name: '', base_url: '', headers: {}, variables: {}, is_default: false }; }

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
        <div class="card" style="flex:1;min-width:380px"><h3>变量池（全局 + 当前环境）</h3>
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
      if (c.id) await __apiEnvReq('/api-environments/' + c.id, { method: 'PUT', body: JSON.stringify(c) });
      else await __apiEnvReq('/api-environments', { method: 'POST', body: JSON.stringify(c) });
      state.curEnv = null; await load();
    } catch (e) { const m = document.getElementById('ev-msg'); if (m) m.textContent = '保存失败：' + e.message; }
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
