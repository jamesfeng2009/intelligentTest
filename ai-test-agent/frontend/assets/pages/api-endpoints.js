/* 接口库（api_endpoints）：8 Tab 资产化编辑 + 多格式导入 */
'use strict';
window.PAGES = window.PAGES || {};

const __apiEndApi = async (path, opts = {}) => {
  const headers = { 'Content-Type': 'application/json' };
  const tok = localStorage.getItem('at_token') || '';
  if (tok) headers['Authorization'] = 'Bearer ' + tok;
  const r = await fetch('/api' + path, { ...opts, headers });
  if (r.status === 204) return null;
  const t = await r.text();
  if (!r.ok) { let m = t; try { m = JSON.parse(t).detail || t; } catch (e) {} throw new Error(m); }
  return t ? JSON.parse(t) : null;
};
const __apiEndEsc = s => String(s == null ? '' : s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));

window.PAGES['api-endpoints'] = function (parts, el) {
  const state = { list: [], cur: null, tab: 'params', projectId: 1 };

  const TARGETS = [
    ['status_code', '状态码'], ['response_time', '响应耗时'], ['body_json', 'Body(JSONPath)'],
    ['header', '响应头'], ['body_text', 'Body文本'], ['body_length', 'Body长度'],
    ['jsonpath_null', 'JSONPath为空'], ['jsonpath_equals', 'JSONPath等于'], ['response_schema', '响应结构'],
  ];
  const COMPS = [
    ['equals','等于'], ['not_equals','不等于'], ['contains','包含'], ['not_contains','不包含'],
    ['gt','大于'], ['gte','大于等于'], ['lt','小于'], ['lte','小于等于'], ['regex','正则匹配'],
    ['exists','存在'], ['not_exists','不存在'], ['type_check','类型检查'],
  ];
  const FROM = [['body','Body(JSONPath)'], ['header','响应头Key'], ['cookie','Cookie'], ['status_code','状态码'], ['response_time','耗时']];

  async function load() {
    state.list = await __apiEndApi('/api-endpoints?project_id=' + state.projectId);
    render();
  }

  function blank() {
    return { id: 0, project_id: state.projectId, folder: '默认', name: '', method: 'GET', path: '/', base_url: '',
      protocol: 'http', messages: [],
      headers: {}, params: [], body: {}, pre_script: '', post_script: '', assertions: [], extractors: [], description: '' };
  }

  function render() {
    const c = state.cur;
    const rows = (state.list || []).map(e => `<tr style="cursor:pointer" class="${c && c.id === e.id ? 'sel' : ''}" onclick="__apiEndSel(${e.id})">
      <td><span class="tag ${e.method==='GET'?'green':e.method==='POST'?'blue':e.method==='DELETE'?'red':'purple'}">${e.method}</span></td>
      <td>${__apiEndEsc(e.name)}</td><td class="mono muted">${__apiEndEsc(e.path)}</td>
      <td class="muted">${__apiEndEsc(e.folder||'')}</td></tr>`).join('')
      || '<tr><td colspan="4" class="empty">暂无接口，点「新建」或「导入」</td></tr>';

    el.innerHTML = `
      <div style="display:flex;gap:14px;align-items:center;margin-bottom:12px;flex-wrap:wrap">
        <button class="btn primary" onclick="__apiEndNew()">+ 新建接口</button>
        <button class="btn ghost" onclick="__apiEndImport()">导入 Postman/cURL/HAR/SAZ</button>
        <button class="btn ghost" onclick="__apiEndExport()">导出 OpenAPI/Swagger/Postman</button>
        <button class="btn ghost" onclick="loadApiEnd()">刷新</button>
        <span class="muted" style="margin-left:auto">共 ${(state.list||[]).length} 个接口</span>
      </div>
      <div style="display:flex;gap:14px;align-items:flex-start">
        <div class="card" style="width:380px;flex-shrink:0"><h3>接口库</h3>
          <table><thead><tr><th>方法</th><th>名称</th><th>路径</th><th>目录</th></tr></thead>
          <tbody>${rows}</tbody></table></div>
        <div class="card" style="flex:1;min-width:480px">
          ${c ? editorHtml(c) : '<div class="empty" style="padding:60px;text-align:center">选择左侧接口或新建</div>'}
        </div>
      </div>
      <div id="import-mask" style="display:none;position:fixed;inset:0;background:rgba(0,0,0,.4);z-index:99;align-items:center;justify-content:center">
        <div class="card" style="width:680px;max-height:85vh;overflow:auto">
          <h3>导入接口</h3>
          <div class="form-row"><label>类型</label><select id="imp-kind">
            <option value="postman">Postman Collection v2.1</option><option value="curl">cURL 命令</option><option value="har">HAR（浏览器导出）</option><option value="saz">Fiddler SAZ（base64）</option></select></div>
          <div class="form-row"><label>目录名</label><input id="imp-folder" class="ipt" value="导入"></div>
          <div class="form-row"><label>内容</label><textarea id="imp-text" rows="10" class="ipt" placeholder='粘贴 JSON / cURL 命令 / .har 文本'></textarea></div>
          <button class="btn primary" onclick="__apiEndDoImport()">解析并导入</button>
          <button class="btn ghost" onclick="document.getElementById('import-mask').style.display='none'">取消</button>
          <div id="imp-msg" class="hint"></div>
        </div>
      </div>`;
  }

  function editorHtml(c) {
    const tabs = [['params','参数'],['headers','头'],['body','Body'],['pre','前置脚本'],['post','后置脚本'],
                  ['assertions','断言'],['extractors','提取'],['wsmsg','WS消息'],['desc','说明']];
    const paramsArr = Array.isArray(c.params) ? c.params : [];
    const paramsRows = paramsArr.map((p,i) => `
      <tr><td><input class="ipt ep-pk" value="${__apiEndEsc(p.name||'')}" placeholder="参数名"></td>
      <td><input class="ipt ep-pv" value="${__apiEndEsc(p.value||'')}" placeholder="值，支持 {{var}}"></td>
      <td><button class="btn ghost small" onclick="this.closest('tr').remove()">删</button></td></tr>`).join('');
    const hk = Object.keys(c.headers || {});
    const headRows = hk.map(k => `
      <tr><td><input class="ipt ep-hk" value="${__apiEndEsc(k)}"></td>
      <td><input class="ipt ep-hv" value="${__apiEndEsc(c.headers[k])}"></td>
      <td><button class="btn ghost small" onclick="this.closest('tr').remove()">删</button></td></tr>`).join('');

    const assRows = (c.assertions||[]).map((a,i) => assRowHtml(a,i)).join('');
    const extRows = (c.extractors||[]).map((x,i) => extRowHtml(x,i)).join('');

    let tabBody = '';
    if (state.tab === 'params') tabBody = `
      <table><thead><tr><th>参数名</th><th>值</th><th></th></tr></thead><tbody id="ep-params">${paramsRows}</tbody></table>
      <button class="btn ghost small" style="margin-top:8px" onclick="__apiEndAddParam()">+ 参数</button>
      <div class="hint" style="margin-top:6px">query 参数；路径参数可直接写在 path 里如 /users/{{uid}}</div>`;
    else if (state.tab === 'headers') tabBody = `
      <table><thead><tr><th>Header</th><th>值</th><th></th></tr></thead><tbody id="ep-headers">${headRows}</tbody></table>
      <button class="btn ghost small" style="margin-top:8px" onclick="__apiEndAddHeader()">+ Header</button>`;
    else if (state.tab === 'body') tabBody = `
      <textarea id="ep-body" class="ipt" rows="12" style="width:100%;font-family:monospace" placeholder='JSON，如 {"name":"{{name}}"}'>${__apiEndEsc(typeof c.body==='string'?c.body:JSON.stringify(c.body,null,2))}</textarea>`;
    else if (state.tab === 'pre') tabBody = `
      <textarea id="ep-pre" class="ipt" rows="12" style="width:100%;font-family:monospace" placeholder="受限 Python：log(msg) / set_variable(k,v)">${__apiEndEsc(c.pre_script||'')}</textarea>
      <div class="hint">允许：变量赋值、len/str/int 等白名单函数、log()、set_variable()。禁止 import/文件/网络。</div>`;
    else if (state.tab === 'post') tabBody = `
      <textarea id="ep-post" class="ipt" rows="12" style="width:100%;font-family:monospace" placeholder="后置脚本（响应后执行）">${__apiEndEsc(c.post_script||'')}</textarea>`;
    else if (state.tab === 'assertions') tabBody = `
      <table><thead><tr><th>目标</th><th>比较器</th><th>期望值</th><th>路径/Key</th><th></th></tr></thead><tbody id="ep-ass">${assRows}</tbody></table>
      <button class="btn ghost small" style="margin-top:8px" onclick="__apiEndAddAss()">+ 断言</button>
      <div class="hint">9 断言目标 × 12 比较器。路径用于 body_json/header 等（如 $.data.token）。</div>`;
    else if (state.tab === 'extractors') tabBody = `
      <table><thead><tr><th>变量名</th><th>来源</th><th>路径/Key</th><th>默认值</th><th></th></tr></thead><tbody id="ep-ext">${extRows}</tbody></table>
      <button class="btn ghost small" style="margin-top:8px" onclick="__apiEndAddExt()">+ 提取器</button>
      <div class="hint">5 类提取：body/header/cookie/status_code/response_time。提取不到时用默认值，不中断。</div>`;
    else if (state.tab === 'wsmsg') {
      if ((c.protocol||'http') !== 'ws') tabBody = `<div class="hint" style="padding:20px">仅 WebSocket 接口（协议选 ws）使用消息序列。请先在上方把协议切到 ws。</div>`;
      else {
        const wsRows = (c.messages||[]).map((m,i) => wsRowHtml(m,i)).join('');
        tabBody = `
      <table><thead><tr><th>发送内容</th><th>期望响应包含</th><th>超时即通过</th><th></th></tr></thead><tbody id="ep-ws">${wsRows}</tbody></table>
      <button class="btn ghost small" style="margin-top:8px" onclick="__apiEndAddWs()">+ 消息</button>
      <div class="hint">按序列发送并等待回包；发送内容支持 {{var}}。勾选「超时即通过」表示期望不回包（静默断言）。base_url 须为 ws:// 或 wss://。</div>`;
      }
    }
    else tabBody = `<textarea id="ep-desc" class="ipt" rows="10" style="width:100%" placeholder="接口说明">${__apiEndEsc(c.description||'')}</textarea>`;

    return `
      <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-bottom:10px">
        <input id="ep-name" class="ipt" style="flex:2;min-width:160px" value="${__apiEndEsc(c.name)}" placeholder="接口名称">
        <select id="ep-method" class="ipt" style="width:90px">
          ${['GET','POST','PUT','DELETE','PATCH'].map(m=>`<option ${c.method===m?'selected':''}>${m}</option>`).join('')}</select>
        <select id="ep-protocol" class="ipt" style="width:100px" title="接口协议">
          ${[['http','HTTP'],['ws','WebSocket']].map(([v,n])=>`<option value="${v}" ${(c.protocol||'http')===v?'selected':''}>${n}</option>`).join('')}</select>
        <input id="ep-path" class="ipt" style="flex:2;min-width:160px" value="${__apiEndEsc(c.path)}" placeholder="/api/path 或 /ws">
        <input id="ep-base" class="ipt" style="flex:2;min-width:160px" value="${__apiEndEsc(c.base_url||'')}" placeholder="base_url（可空，走环境）">
        <input id="ep-folder" class="ipt" style="width:110px" value="${__apiEndEsc(c.folder||'')}" placeholder="目录">
      </div>
      <div class="tabs">${tabs.map(([k,n])=>`<div class="tab ${state.tab===k?'active':''}" onclick="__apiEndTab('${k}')">${n}</div>`).join('')}</div>
      ${tabBody}
      <div style="margin-top:14px;display:flex;gap:8px">
        <button class="btn primary" onclick="__apiEndSave()">保存</button>
        ${c.id ? `<button class="btn ghost" onclick="__apiEndDel(${c.id})">删除</button>` : ''}
      </div>
      <div id="ep-msg" class="hint"></div>`;
  }

  function assRowHtml(a, i) {
    return `<tr>
      <td><select class="ipt ep-at">${TARGETS.map(([v,n])=>`<option value="${v}" ${a.target===v?'selected':''}>${n}</option>`).join('')}</select></td>
      <td><select class="ipt ep-ac">${COMPS.map(([v,n])=>`<option value="${v}" ${a.comparator===v?'selected':''}>${n}</option>`).join('')}</select></td>
      <td><input class="ipt ep-ae" value="${__apiEndEsc(a.expected==null?'':a.expected)}"></td>
      <td><input class="ipt ep-ap" value="${__apiEndEsc(a.path||'')}" placeholder="$.data.token"></td>
      <td><button class="btn ghost small" onclick="this.closest('tr').remove()">删</button></td></tr>`;
  }
  function extRowHtml(x, i) {
    return `<tr>
      <td><input class="ipt ep-xn" value="${__apiEndEsc(x.name||'')}" placeholder="变量名"></td>
      <td><select class="ipt ep-xf">${FROM.map(([v,n])=>`<option value="${v}" ${x.from===v?'selected':''}>${n}</option>`).join('')}</select></td>
      <td><input class="ipt ep-xp" value="${__apiEndEsc(x.path||'')}" placeholder="$.data.token / key"></td>
      <td><input class="ipt ep-xd" value="${__apiEndEsc(x.default==null?'':x.default)}"></td>
      <td><button class="btn ghost small" onclick="this.closest('tr').remove()">删</button></td></tr>`;
  }

  // WS 消息序列：UI 用 {send, expect, expect_timeout}，执行器按需展开为 assertions
  function wsRowHtml(m, i) {
    const expectText = typeof m.expect === 'string' ? m.expect
      : (m.assertions && m.assertions[0] && m.assertions[0].expected) || '';
    return `<tr>
      <td><input class="ipt ep-ws-send" value="${__apiEndEsc(m.send||'')}" placeholder='发送内容，支持 {{var}}'></td>
      <td><input class="ipt ep-ws-expect" value="${__apiEndEsc(expectText)}" placeholder='期望响应包含'></td>
      <td><input type="checkbox" class="ep-ws-timeout" ${m.expect_timeout?'checked':''}></td>
      <td><button class="btn ghost small" onclick="this.closest('tr').remove()">删</button></td></tr>`;
  }

  function collect() {
    const c = state.cur;
    c.name = document.getElementById('ep-name').value;
    c.method = document.getElementById('ep-method').value;
    const protoEl = document.getElementById('ep-protocol');
    if (protoEl) c.protocol = protoEl.value;
    c.path = document.getElementById('ep-path').value;
    c.base_url = document.getElementById('ep-base').value;
    c.folder = document.getElementById('ep-folder').value;
    if (state.tab === 'params') {
      c.params = [...document.querySelectorAll('#ep-params tr')].map(tr => ({
        name: tr.querySelector('.ep-pk').value, value: tr.querySelector('.ep-pv').value })).filter(p => p.name);
    }
    if (state.tab === 'headers') {
      c.headers = {};
      document.querySelectorAll('#ep-headers tr').forEach(tr => {
        const k = tr.querySelector('.ep-hk').value; if (k) c.headers[k] = tr.querySelector('.ep-hv').value; });
    }
    if (state.tab === 'body') {
      const raw = document.getElementById('ep-body').value;
      try { c.body = raw ? JSON.parse(raw) : {}; } catch (e) { c.body = { raw }; }
    }
    if (state.tab === 'pre') c.pre_script = document.getElementById('ep-pre').value;
    if (state.tab === 'post') c.post_script = document.getElementById('ep-post').value;
    if (state.tab === 'assertions') {
      c.assertions = [...document.querySelectorAll('#ep-ass tr')].map(tr => ({
        target: tr.querySelector('.ep-at').value, comparator: tr.querySelector('.ep-ac').value,
        expected: tr.querySelector('.ep-ae').value, path: tr.querySelector('.ep-ap').value }));
    }
    if (state.tab === 'extractors') {
      c.extractors = [...document.querySelectorAll('#ep-ext tr')].map(tr => ({
        name: tr.querySelector('.ep-xn').value, from: tr.querySelector('.ep-xf').value,
        path: tr.querySelector('.ep-xp').value, default: tr.querySelector('.ep-xd').value })).filter(x => x.name);
    }
    if (state.tab === 'wsmsg') {
      c.messages = [...document.querySelectorAll('#ep-ws tr')].map(tr => {
        const send = tr.querySelector('.ep-ws-send').value;
        const expect = tr.querySelector('.ep-ws-expect').value;
        const expectTimeout = tr.querySelector('.ep-ws-timeout').checked;
        return { send, expect, expect_timeout: expectTimeout,
                 assertions: expect ? [{ target: 'body_text', comparator: 'contains', expected: expect }] : [] };
      }).filter(m => m.send || m.expect || m.expect_timeout);
    }
    if (state.tab === 'desc') c.description = document.getElementById('ep-desc').value;
  }

  window.__apiEndTab = k => { if (state.cur) collect(); state.tab = k; render(); };
  window.__apiEndNew = () => { state.cur = blank(); state.tab = 'params'; render(); };
  window.__apiEndSel = id => { const f = state.list.find(e => e.id === id); if (f) { state.cur = { ...f }; state.tab = 'params'; render(); } };
  window.__apiEndAddParam = () => { const tb = document.querySelector('#ep-params'); if (tb) tb.insertAdjacentHTML('beforeend',
    '<tr><td><input class="ipt ep-pk"></td><td><input class="ipt ep-pv"></td><td><button class="btn ghost small" onclick="this.closest(\'tr\').remove()">删</button></td></tr>'); };
  window.__apiEndAddHeader = () => { const tb = document.querySelector('#ep-headers'); if (tb) tb.insertAdjacentHTML('beforeend',
    '<tr><td><input class="ipt ep-hk"></td><td><input class="ipt ep-hv"></td><td><button class="btn ghost small" onclick="this.closest(\'tr\').remove()">删</button></td></tr>'); };
  window.__apiEndAddAss = () => { const tb = document.querySelector('#ep-ass'); if (tb) tb.insertAdjacentHTML('beforeend', assRowHtml({}, tb.children.length)); };
  window.__apiEndAddExt = () => { const tb = document.querySelector('#ep-ext'); if (tb) tb.insertAdjacentHTML('beforeend', extRowHtml({}, tb.children.length)); };
  window.__apiEndAddWs = () => { const tb = document.querySelector('#ep-ws'); if (tb) tb.insertAdjacentHTML('beforeend', wsRowHtml({}, tb.children.length)); };

  window.__apiEndSave = async () => {
    try {
      collect();
      const c = state.cur;
      const body = { ...c };
      if (c.id) await __apiEndApi('/api-endpoints/' + c.id, { method: 'PUT', body: JSON.stringify(body) });
      else await __apiEndApi('/api-endpoints', { method: 'POST', body: JSON.stringify(body) });
      await load();
    } catch (e) { const m = document.getElementById('ep-msg'); if (m) m.textContent = '保存失败：' + e.message; }
  };
  window.__apiEndDel = async id => { if (!confirm('确认删除？')) return; await __apiEndApi('/api-endpoints/' + id, { method: 'DELETE' }); state.cur = null; await load(); };
  window.__apiEndImport = () => { document.getElementById('import-mask').style.display = 'flex'; };
  window.__apiEndExport = async () => {
    const fmt = prompt('导出格式：openapi3_json / openapi3_yaml / swagger2 / postman21', 'openapi3_json');
    if (!fmt) return;
    try {
      const headers = { 'Authorization': 'Bearer ' + (localStorage.getItem('at_token') || '') };
      const r = await fetch('/api/api-endpoints/export?project_id=' + state.projectId + '&format=' + encodeURIComponent(fmt), { headers });
      if (!r.ok) { throw new Error(await r.text()); }
      const blob = await r.blob();
      const cd = r.headers.get('Content-Disposition') || '';
      const m = cd.match(/filename="?([^";]+)"?/);
      const a = document.createElement('a');
      a.href = URL.createObjectURL(blob);
      a.download = m ? m[1] : 'export.json';
      a.click();
      URL.revokeObjectURL(a.href);
    } catch (e) { alert('导出失败：' + e.message); }
  };
  window.__apiEndDoImport = async () => {
    const msg = document.getElementById('imp-msg');
    try {
      const r = await __apiEndApi('/api-import', { method: 'POST', body: JSON.stringify({
        kind: document.getElementById('imp-kind').value, project_id: state.projectId,
        folder: document.getElementById('imp-folder').value, content: document.getElementById('imp-text').value }) });
      msg.innerHTML = `成功导入 <b>${r.imported}</b> 个接口`;
      await load();
    } catch (e) { msg.textContent = '导入失败：' + e.message; }
  };

  loadApiEnd = load;
  load().catch(e => { el.innerHTML = `<div class="alert">${__apiEndEsc(e.message)}</div>`; });
};
