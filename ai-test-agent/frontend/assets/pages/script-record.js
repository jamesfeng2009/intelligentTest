/* 六期 P0-2：脚本录制三步向导
   Step1 配置起始URL/语言/浏览器/设备/登录态 → 拼 codegen 命令（只展示，不执行）
   Step2 粘贴/上传录制脚本 → 导入（幂等，raw+normalized 双存）
   Step3 完成 → 跳脚本库
*/
window.PAGES = window.PAGES || {};

function _e(s) { return String(s == null ? '' : s).replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c])); }

window.ScriptRecordPage = {
  _pid: null,
  _step: 1,

  async load(el) {
    let projects = [];
    try { projects = await App.api('/api/projects'); } catch (e) {}
    this._pid = projects[0] ? projects[0].id : null;
    const opts = projects.map(p => `<option value="${p.id}" ${this._pid===p.id?'selected':''}>${_e(p.name)}</option>`).join('');
    this._projects = projects;
    el.innerHTML = `
      <div class="card">
        <h3 style="margin:0 0 6px">脚本录制向导（codegen → 导入）</h3>
        <p class="hint" style="margin-bottom:12px">三步：① 生成录制命令 ② 粘贴录制脚本并导入 ③ 进入脚本库回放/体检。平台只生成命令字符串，不执行任何系统命令。</p>
        <div class="steps">
          <div class="step ${this._step>=1?'active':''}" id="sr-st1">1 · 生成录制命令</div>
          <div class="step" id="sr-st2">2 · 导入脚本</div>
          <div class="step" id="sr-st3">3 · 完成</div>
        </div>
        <div class="form-row" style="margin-top:12px"><label>项目</label>
          <select id="sr-proj" class="ipt" onchange="ScriptRecordPage._pid=+this.value">${opts||'<option value="">（先建项目）</option>'}</select></div>
        <div id="sr-body"></div>
      </div>`;
    this.renderStep();
  },

  renderStep() {
    const body = document.getElementById('sr-body');
    ['sr-st1','sr-st2','sr-st3'].forEach((id,i)=>{
      const elx=document.getElementById(id); if(elx) elx.className='step'+(this._step>i+1?' done':(this._step===i+1?' active':''));
    });
    if (this._step===1) {
      body.innerHTML = `
        <div class="form-row"><label>起始 URL</label><input id="sr-url" class="ipt" placeholder="https://example.com/login" value="https://demo.playwright.dev/todomvc"></div>
        <div class="form-row"><label>语言</label>
          <select id="sr-lang"><option value="python">Python</option><option value="javascript">JavaScript</option><option value="typescript">TypeScript</option></select></div>
        <div class="form-row"><label>浏览器</label>
          <select id="sr-browser"><option value="chromium">Chromium</option><option value="firefox">Firefox</option><option value="webkit">WebKit</option></select></div>
        <div class="form-row"><label>设备模拟（可选）</label><input id="sr-device" class="ipt" placeholder="留空则用 viewport，如 iPhone 13"></div>
        <div class="form-row"><label>视口（无设备时）</label><input id="sr-vp" class="ipt" value="1280,720"></div>
        <div class="form-row"><label>保存登录态</label>
          <label style="margin-left:8px"><input type="checkbox" id="sr-ss"> 录制时 --save-storage</label></div>
        <button class="btn primary" onclick="ScriptRecordPage.genCmd()">生成录制命令</button>
        <pre id="sr-cmd" class="mono" style="background:#0f172a;color:#a5f3fc;padding:12px;border-radius:8px;margin-top:12px;white-space:pre-wrap;display:none"></pre>
        <div class="hint" id="sr-cmd-note" style="margin-top:8px"></div>
        <div style="margin-top:12px"><button class="btn primary" onclick="ScriptRecordPage.go(2)">下一步：导入脚本 →</button></div>`;
    } else if (this._step===2) {
      body.innerHTML = `
        <div class="form-row"><label>脚本名称</label><input id="sr-name" class="ipt" placeholder="如 登录-加购-下单"></div>
        <div class="form-row"><label>语言</label>
          <select id="sr-lang2"><option value="python">Python</option><option value="javascript">JavaScript</option><option value="typescript">TypeScript</option></select></div>
        <div class="form-row"><label>录制脚本内容</label>
          <textarea id="sr-code" class="ipt" rows="12" placeholder="把 playwright codegen 录制的脚本粘贴到这里"></textarea></div>
        <div style="display:flex;gap:10px;margin-top:8px">
          <button class="btn primary" onclick="ScriptRecordPage.doImport()">导入（幂等）</button>
          <button class="btn ghost" onclick="ScriptRecordPage.go(1)">上一步</button>
        </div>
        <div id="sr-import-msg" class="hint" style="margin-top:10px"></div>`;
    } else {
      body.innerHTML = `<div class="alert" style="background:#f0fdf4;border-color:#bbf7d0">
        <h4 style="margin:0 0 6px">✅ 导入完成</h4>
        <div id="sr-done-detail"></div>
        <div style="margin-top:10px">
          <a class="btn primary" href="#/script-list">前往脚本库回放/体检 →</a>
          <button class="btn ghost" style="margin-left:8px" onclick="ScriptRecordPage.go(1)">再录一个</button>
        </div></div>`;
    }
  },

  go(n){ this._step=n; this.renderStep(); },

  async genCmd() {
    const payload = {
      start_url: document.getElementById('sr-url').value.trim(),
      language: document.getElementById('sr-lang').value,
      browser: document.getElementById('sr-browser').value,
      device: document.getElementById('sr-device').value.trim(),
      viewport: document.getElementById('sr-vp').value.trim(),
      save_storage: document.getElementById('sr-ss').checked,
    };
    if (!payload.start_url) { alert('请填起始 URL'); return; }
    try {
      const r = await App.api('/api/scripts/gen-codegen-cmd', { method:'POST', body: JSON.stringify(payload) });
      const pre = document.getElementById('sr-cmd');
      pre.style.display='block'; pre.textContent = '$ ' + r.command + '\n\n# 输出文件: ' + r.output_file + '\n# 前置: ' + r.prerequisite;
      document.getElementById('sr-cmd-note').textContent = r.note;
    } catch (e) { alert('生成失败：'+e.message); }
  },

  async doImport() {
    const body = {
      project_id: this._pid,
      name: document.getElementById('sr-name').value.trim() || '录制脚本',
      language: document.getElementById('sr-lang2').value,
      content: document.getElementById('sr-code').value,
    };
    const msg = document.getElementById('sr-import-msg');
    try {
      const r = await App.api('/api/scripts/import', { method:'POST', body: JSON.stringify(body) });
      this._last = r;
      msg.style.color = '#16a34a';
      msg.innerHTML = `已导入 #${r.id}（版本 v${r.version}，定位器 ${r.locator_count} 个）${r.duplicated?'<span class="tag amber">内容重复，复用已有脚本</span>':''}${r.new_version?'<span class="tag blue">同名新版本</span>':''}`;
      this._step = 3; this.renderStep();
      document.getElementById('sr-done-detail').innerHTML =
        `脚本 #${r.id} · v${r.version} · 定位器 ${r.locator_count} 个` +
        (r.duplicated?'<div class="hint">内容与已有脚本一致，幂等返回原记录。</div>':'');
    } catch (e) { msg.style.color='#dc2626'; msg.textContent = '导入失败：'+e.message; }
  },
};

window.PAGES['script-record'] = function (parts, el) { window.ScriptRecordPage.load(el); };
