/* 六期：脚本库与回放
   列表 + 体检徽标 + 回放(WS实时日志) + 历史对比+根因 + AI精装修diff预览 + 双轨沉淀 + 登录态托管 */
window.PAGES = window.PAGES || {};
function _e(s) { return String(s == null ? '' : s).replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c])); }

window.ScriptListPage = {
  _pid: null,

  async load(el) {
    let projects = [];
    try { projects = await App.api('/api/projects'); } catch (e) {}
    this._pid = projects[0] ? projects[0].id : null;
    this._projects = projects;
    const opts = projects.map(p => `<option value="${p.id}" ${this._pid===p.id?'selected':''}>${_e(p.name)}</option>`).join('');
    el.innerHTML = `
      <div class="card">
        <div style="display:flex;justify-content:space-between;align-items:center">
          <h3 style="margin:0">脚本库与回放</h3>
          <div style="display:flex;gap:8px;align-items:center">
            <select class="ipt" style="width:180px" onchange="ScriptListPage._pid=+this.value;ScriptListPage.reload()">${opts||'<option value="">（先建项目）</option>'}</select>
            <a class="btn primary" href="#/script-record">+ 录制新脚本</a>
          </div>
        </div>
        <div id="sl-list" class="empty" style="margin-top:12px">加载中…</div>
      </div>
      <div class="card" style="margin-top:14px">
        <h4 style="margin:0 0 8px">登录态托管（storage_state，加密存储）</h4>
        <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center">
          <input id="ss-name" class="ipt" style="width:160px" placeholder="登录态名称，如 prod-login">
          <button class="btn ghost small" onclick="ScriptListPage.uploadSS()">上传登录态 JSON</button>
          <input type="file" id="ss-file" accept=".json" style="display:none" onchange="ScriptListPage.pickFile()">
        </div>
        <div id="ss-list" style="margin-top:10px"></div>
      </div>
      <div id="sl-modal" class="mask" style="display:none;position:fixed;inset:0;background:rgba(0,0,0,.4);z-index:999;align-items:center;justify-content:center">
        <div class="card" style="width:760px;max-width:92vw;max-height:86vh;overflow:auto" id="sl-modal-body"></div>
      </div>`;
    this.reload();
    this.loadSS();
  },

  closeModal(){ document.getElementById('sl-modal').style.display='none'; },
  openModal(html){ const m=document.getElementById('sl-modal'); m.style.display='flex'; document.getElementById('sl-modal-body').innerHTML=html; },

  async reload() {
    const box = document.getElementById('sl-list');
    try {
      const list = await App.api('/api/scripts?project_id='+this._pid);
      if (!list || !list.length) { box.innerHTML='<div class="empty">暂无脚本，点「录制新脚本」开始</div>'; return; }
      const rows = list.map(s => {
        const badge = s.checkup_score==null ? '<span class="tag gray">未体检</span>'
          : `<span class="tag ${s.checkup_score>=80?'green':s.checkup_score>=50?'amber':'red'}">体检 ${s.checkup_score}</span>`;
        return `<tr>
          <td>#${s.id}</td><td>${_e(s.name)}<div class="muted" style="font-size:12px">v${s.version} · ${s.language} · 定位器${s.locator_count}</div></td>
          <td class="mono" style="font-size:12px">${_e((s.start_url||'').slice(0,40))}</td>
          <td>${badge} <span class="tag ${s.health_status==='healthy'?'green':s.health_status==='risky'?'red':'gray'}">${s.health_status}</span></td>
          <td style="white-space:nowrap">
            <a class="link" href="javascript:void(0)" onclick="ScriptListPage.checkup(${s.id})">体检</a>
            <a class="link" style="margin-left:6px" href="javascript:void(0)" onclick="ScriptListPage.run(${s.id})">回放</a>
            <a class="link" style="margin-left:6px" href="javascript:void(0)" onclick="ScriptListPage.history(${s.id})">历史</a>
            <a class="link" style="margin-left:6px" href="javascript:void(0)" onclick="ScriptListPage.renovate(${s.id})">精装修</a>
            <a class="link" style="margin-left:6px" href="javascript:void(0)" onclick="ScriptListPage.convert(${s.id})">双轨</a>
          </td></tr>`;
      }).join('');
      box.innerHTML = `<table><thead><tr><th>ID</th><th>脚本</th><th>起始URL</th><th>体检</th><th>操作</th></tr></thead><tbody>${rows}</tbody></table>`;
    } catch (e) { box.innerHTML = `<div class="alert">${_e(e.message)}</div>`; }
  },

  async checkup(id) {
    try {
      const r = await App.api(`/api/scripts/${id}/checkup`, { method:'POST', body:'{}' });
      const items = (r.issues||[]).map(i=>`<tr><td>${i.line}</td><td><span class="tag ${i.severity==='error'?'red':i.severity==='warn'?'amber':'blue'}">${i.severity}</span></td><td>${_e(i.kind)}</td><td>${_e(i.message)}<div class="muted" style="font-size:12px">建议：${_e(i.suggestion)}</div></td></tr>`).join('');
      this.openModal(`<h3>脚本 #${id} 体检报告 · 可回放度 ${r.score}/100</h3><p class="muted">${_e(r.summary)}</p>
        <table><thead><tr><th>行</th><th>级别</th><th>类型</th><th>说明</th></tr></thead><tbody>${items||'<tr><td colspan=4 class="empty">未发现问题</td></tr>'}</tbody></table>
        <div style="margin-top:10px"><button class="btn ghost" onclick="ScriptListPage.closeModal()">关闭</button></div>`);
      this.reload();
    } catch (e) { alert('体检失败：'+e.message); }
  },

  async run(id) {
    try {
      const r = await App.api(`/api/scripts/${id}/run`, { method:'POST', body: JSON.stringify({ headless:true }) });
      const rid = r.run_id;
      this.openModal(`<h3>回放运行 #${rid}（脚本 #${id}）</h3>
        <pre id="sl-log" class="mono" style="background:#0f172a;color:#a5f3fc;padding:10px;border-radius:8px;height:320px;overflow:auto;white-space:pre-wrap">等待日志…\n</pre>
        <div id="sl-run-status" class="hint" style="margin-top:8px"></div>
        <button class="btn ghost" onclick="ScriptListPage.closeModal()">关闭</button>`);
      this.pollRun(rid);
    } catch (e) { alert('启动回放失败：'+e.message); }
  },

  async pollRun(rid) {
    const logBox = document.getElementById('sl-log');
    const stBox = document.getElementById('sl-run-status');
    let tries = 0;
    const timer = setInterval(async () => {
      tries++;
      try {
        const r = await App.api('/api/script-runs/'+rid);
        if (logBox) logBox.textContent = (r.logs||[]).join('\n');
        if (r.status !== 'running' && r.status !== 'pending') {
          clearInterval(timer);
          if (stBox) stBox.innerHTML = `终态：<span class="tag ${r.status==='passed'?'green':r.status==='skipped'?'gray':'red'}">${r.status}</span> · 退出码 ${r.exit_code} · ${r.duration_ms}ms`;
          return;
        }
      } catch (e) {}
      if (tries > 60) clearInterval(timer);  // ~2min 兜底
    }, 1000);
  },

  async history(id) {
    try {
      const rows = await App.api(`/api/scripts/${id}/runs`);
      const trs = (rows||[]).map(async r => {
        let rc = '';
        if (r.status==='failed'||r.status==='error') {
          try { const x = await App.api(`/api/script-runs/${r.id}/rootcause`);
            rc = x.rootcause ? `<div class="muted" style="font-size:12px">根因：${_e(x.rootcause.classification)} · ${_e(x.rootcause.fix_suggestion||'')}</div>` : '';
          } catch(e){}
        }
        return `<tr><td>#${r.id}</td><td>v${r.version}</td>
          <td><span class="tag ${r.status==='passed'?'green':r.status==='skipped'?'gray':'red'}">${r.status}</span></td>
          <td>${r.duration_ms}ms</td><td>${_e((r.created_at||'').slice(5,16))}</td>
          <td>${rc||'<span class="muted">—</span>'}</td></tr>`;
      });
      const htmls = await Promise.all(trs);
      this.openModal(`<h3>脚本 #${id} 运行历史</h3>
        <table><thead><tr><th>Run</th><th>版本</th><th>状态</th><th>耗时</th><th>时间</th><th>根因建议</th></tr></thead>
        <tbody>${htmls.join('')||'<tr><td colspan=6 class="empty">暂无运行记录</td></tr>'}</tbody></table>
        <div style="margin-top:10px"><button class="btn ghost" onclick="ScriptListPage.closeModal()">关闭</button></div>`);
    } catch (e) { alert('加载历史失败：'+e.message); }
  },

  async renovate(id) {
    try {
      const r = await App.api(`/api/scripts/${id}/renovate`, { method:'POST', body:'{}' });
      const diff = (r.diff||[]).map(d=>`<tr><td>${d.line}</td><td>${_e(d.kind)}</td><td><span style="color:#dc2626">${_e(d.old||'')}</span></td><td><span style="color:#16a34a">${_e(d.new||d.suggestion||'')}</span></td></tr>`).join('');
      this.openModal(`<h3>脚本 #${id} AI 精装修（${r.mock?'本版 mock':''}）</h3>
        <p class="muted">体检分：${r.checkup_before.score}。确认后另存新 version，不静默覆盖。</p>
        <table><thead><tr><th>行</th><th>类型</th><th>原</th><th>建议</th></tr></thead><tbody>${diff||'<tr><td colspan=4 class="empty">无需修复</td></tr>'}</tbody></table>
        <div style="margin-top:10px;display:flex;gap:8px">
          <button class="btn primary" onclick="ScriptListPage.confirmRenovate(${id}, ${JSON.stringify(r.proposed_content)})">确认并另存新版本</button>
          <button class="btn ghost" onclick="ScriptListPage.closeModal()">取消</button></div>`);
    } catch (e) { alert('精装修失败：'+e.message); }
  },

  async confirmRenovate(id, content) {
    try {
      await App.api(`/api/scripts/${id}/renovate-confirm`, { method:'POST', body: JSON.stringify({ proposed_content: content }) });
      alert('已另存为新版本'); this.closeModal(); this.reload();
    } catch (e) { alert('确认失败：'+e.message); }
  },

  async convert(id) {
    if (!confirm('把该脚本双轨沉淀为 UI 用例，并把定位器去重收进元素库？')) return;
    try {
      const r = await App.api(`/api/scripts/${id}/convert-to-case`, { method:'POST', body:'{}' });
      alert(`已生成用例 #${r.case_id}（${r.steps} 步），沉淀元素 ${r.elements_sunk} 个`);
    } catch (e) { alert('双轨沉淀失败：'+e.message); }
  },

  /* 登录态托管 */
  async loadSS() {
    try {
      const rows = await App.api('/api/storage-states?project_id='+this._pid);
      document.getElementById('ss-list').innerHTML = (rows||[]).map(x =>
        `<span class="tag gray" style="margin:2px">${_e(x.name)} #${x.id} <a href="javascript:void(0)" onclick="ScriptListPage.delSS(${x.id})" style="color:#dc2626">删</a></span>`).join('') || '<span class="muted">暂无登录态</span>';
    } catch(e){}
  },
  pickFile(){ const f=document.getElementById('ss-file').files[0]; if(!f) return; const rd=new FileReader(); rd.onload=()=>{ this._ssContent=rd.result; document.getElementById('ss-name').value=f.name.replace(/\.json$/,''); }; rd.readAsText(f); },
  async uploadSS() {
    const name = document.getElementById('ss-name').value.trim();
    const content = this._ssContent || prompt('粘贴 storage_state JSON 内容');
    if (!name || !content) return alert('需要名称与内容');
    try { await App.api('/api/storage-states', { method:'POST', body: JSON.stringify({ project_id:this._pid, name, content, filename:name+'.json' }) }); this.loadSS(); }
    catch(e){ alert('上传失败：'+e.message); }
  },
  async delSS(id){ if(!confirm('删除该登录态？'))return; await App.api('/api/storage-states/'+id,{method:'DELETE'}); this.loadSS(); },
};

window.PAGES['script-list'] = function (parts, el) { window.ScriptListPage.load(el); };
