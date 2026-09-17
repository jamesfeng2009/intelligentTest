/* P2-3 统一配置中心：模型配置 CRUD + 连接测试 + 浏览器环境探测 */
window.PAGES = window.PAGES || {};

function _e(s) { return String(s == null ? '' : s).replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c])); }

window.SystemConfigPage = {
  _profiles: [],

  async load(el) {
    el.innerHTML = `
      <div class="card">
        <h3 style="margin:0 0 6px">统一配置中心</h3>
        <p class="hint" style="margin:0">优先级：<b>环境变量 &gt; DB 配置 &gt; 内置默认</b>。
        同名配置若已在环境变量（如 AI_TEST_LLM_API_KEY）中设置，运行时以环境变量为准，此处 DB 仅作可视化管理与兜底。</p>
      </div>
      <div class="card" style="margin-top:14px">
        <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:10px">
          <h4 style="margin:0">模型配置（OpenAI 兼容）</h4>
          <button class="btn primary small" onclick="SystemConfigPage.openEditor()">+ 新增模型</button>
        </div>
        <div id="sc-msg" class="login-msg"></div>
        <div id="sc-list" class="empty">加载中…</div>
      </div>
      <div class="card" style="margin-top:14px">
        <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:10px">
          <h4 style="margin:0">浏览器 / 运行环境探测</h4>
          <button class="btn ghost small" onclick="SystemConfigPage.probe()">重新探测</button>
        </div>
        <div id="sc-probe" class="empty">点「重新探测」查看</div>
      </div>
      <div id="sc-editor" style="display:none;margin-top:14px;border:1px solid #e5e7eb;border-radius:8px;padding:14px;background:#f8fafc"></div>`;
    this.loadModels();
  },

  async loadModels() {
    try { const r = await App.api('/api/system-config/models'); this._profiles = r.items || []; }
    catch (e) { this._profiles = []; this._msg(e.message); }
    const box = document.getElementById('sc-list');
    if (!this._profiles.length) { box.className = 'empty'; box.textContent = '暂无模型配置，点「新增模型」'; return; }
    box.className = '';
    box.innerHTML = '<table><thead><tr><th>名称</th><th>Base URL</th><th>模型</th><th>Key</th><th>启用</th><th>操作</th></tr></thead><tbody>'
      + this._profiles.map(p => `<tr>
        <td><b>${_e(p.name)}</b></td>
        <td class="mono" style="font-size:12px">${_e(p.base_url)}</td>
        <td class="mono" style="font-size:12px">${_e(p.model)}</td>
        <td class="muted">${_e(p.api_key_masked || (p.api_key ? '***' : '未填'))}</td>
        <td><span class="tag ${p.enabled ? 'green' : 'gray'}">${p.enabled ? '启用' : '停用'}</span></td>
        <td>
          <a class="link" href="javascript:void(0)" onclick="SystemConfigPage.test('${_e(p.name)}')">连接测试</a>
          <a class="link" style="margin-left:6px" href="javascript:void(0)" onclick="SystemConfigPage.openEditor('${_e(p.name)}')">编辑</a>
          <a class="link" style="margin-left:6px" href="javascript:void(0)" onclick="SystemConfigPage.del('${_e(p.name)}')">删除</a>
        </td></tr>`).join('') + '</tbody></table>';
  },

  openEditor(name) {
    const p = (this._profiles || []).find(x => x.name === name) || {};
    const box = document.getElementById('sc-editor');
    box.style.display = 'block';
    box.innerHTML = `
      <h4 style="margin:0 0 10px">${name ? '编辑模型：' + _e(name) : '新增模型'}</h4>
      <div style="display:flex;gap:8px;flex-wrap:wrap">
        <input id="sc-name" class="ipt" placeholder="名称" value="${_e(p.name || '')}" ${name ? 'readonly' : ''} style="width:160px">
        <input id="sc-base" class="ipt" placeholder="Base URL，如 https://api.openai.com/v1" value="${_e(p.base_url || '')}" style="flex:2;min-width:240px">
        <input id="sc-model" class="ipt" placeholder="模型名，如 gpt-4o-mini" value="${_e(p.model || '')}" style="width:180px">
      </div>
      <input id="sc-key" class="ipt" style="margin-top:8px" placeholder="API Key${p.api_key ? '（留空表示不修改）' : ''}" value="">
      <label style="margin-top:8px;display:block"><input type="checkbox" id="sc-enabled" ${p.enabled !== false ? 'checked' : ''}> 启用</label>
      <div style="margin-top:10px">
        <button class="btn primary small" onclick="SystemConfigPage.save()">保存</button>
        <button class="btn ghost small" style="margin-left:6px" onclick="document.getElementById('sc-editor').style.display='none'">取消</button>
      </div>`;
  },

  async save() {
    const body = {
      name: document.getElementById('sc-name').value.trim(),
      base_url: document.getElementById('sc-base').value.trim(),
      model: document.getElementById('sc-model').value.trim(),
      api_key: document.getElementById('sc-key').value.trim(),
      enabled: document.getElementById('sc-enabled').checked,
    };
    if (!body.name) return this._msg('请填名称');
    if (!body.base_url) return this._msg('请填 base_url');
    try {
      await App.api('/api/system-config/models', { method: 'PUT', body: JSON.stringify(body) });
      document.getElementById('sc-editor').style.display = 'none';
      this._msg('已保存'); this.loadModels();
    } catch (e) { this._msg('保存失败：' + e.message); }
  },

  async del(name) {
    if (!confirm('确认删除模型配置 ' + name + '？')) return;
    try { await App.api('/api/system-config/models/' + encodeURIComponent(name), { method: 'DELETE' }); this.loadModels(); }
    catch (e) { this._msg('删除失败：' + e.message); }
  },

  async test(name) {
    this._msg('测试中…');
    try {
      const r = await App.api('/api/system-config/models/' + encodeURIComponent(name) + '/test', { method: 'POST' });
      this._msg((r.ok ? '✅ 连接成功：' : '❌ 连接失败：') + r.detail + `（${r.latency_ms}ms）`);
    } catch (e) { this._msg('测试失败：' + e.message); }
  },

  async probe() {
    const box = document.getElementById('sc-probe');
    box.className = 'empty'; box.textContent = '探测中…';
    try {
      const r = await App.api('/api/system-config/env-probe');
      const row = (k, v) => `<tr><td><b>${k}</b></td>
        <td><span class="tag ${v.available ? 'green' : 'gray'}">${v.available ? '可用' : '不可用'}</span></td>
        <td class="muted" style="font-size:12px">${_e(v.path || v.detail || v.version || '')}</td></tr>`;
      box.className = '';
      box.innerHTML = '<table><thead><tr><th>组件</th><th>状态</th><th>路径 / 说明</th></tr></thead><tbody>'
        + row('chromedriver', r.chromedriver || {})
        + row('playwright', r.playwright || {})
        + row('chromium', r.chromium || {}) + '</tbody></table>';
    } catch (e) { box.className = 'empty'; box.textContent = '探测失败：' + e.message; }
  },

  _msg(t) { const el = document.getElementById('sc-msg'); if (el) el.textContent = t; },
};

window.PAGES['system-config'] = function (parts, el) { window.SystemConfigPage.load(el); };
