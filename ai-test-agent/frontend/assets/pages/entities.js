/* B1 业务实体血缘：实体列表 + draft 复核队列 + 血缘反查 + 改版影响面 */
window.PAGES = window.PAGES || {};

function _e(s) { return String(s == null ? '' : s).replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c])); }

window.EntitiesPage = {
  _pid: null,
  _ents: [],

  async load(el) {
    let projects = [];
    try { projects = await App.api('/api/projects'); } catch (e) {}
    const opts = projects.map(p => `<option value="${p.id}">${_e(p.name)}</option>`).join('');
    this._pid = projects[0] ? projects[0].id : null;
    el.innerHTML = `
      <div class="card">
        <h3 style="margin:0 0 8px">业务实体血缘（B1）</h3>
        <p class="hint" style="margin-bottom:10px">从知识文档抽取业务实体与关系（默认 draft）。仅 <b>published</b> 实体进入用例生成事实上下文；低置信 draft 自动隔离为「待确认，仅作探索」。</p>
        <div class="form-row"><label>项目</label>
          <select id="ent-proj" class="ipt" onchange="EntitiesPage.switchProj(this.value)">${opts}</select></div>
        <div style="display:flex;gap:10px;flex-wrap:wrap">
          <button class="btn primary" onclick="EntitiesPage.loadList()">刷新实体</button>
          <button class="btn ghost" onclick="EntitiesPage.extract()">从知识文档抽取</button>
          <button class="btn ghost" onclick="EntitiesPage.showContext()">预览 Context Bundle</button>
        </div>
        <div id="ent-msg" class="login-msg" style="margin-top:8px"></div>
      </div>
      <div style="display:grid;grid-template-columns:1.3fr 1fr;gap:14px;margin-top:14px">
        <div class="card"><h4 style="margin:0 0 8px">实体列表 / draft 复核队列</h4><div id="ent-list" class="empty">加载中…</div></div>
        <div class="card"><h4 style="margin:0 0 8px">血缘反查 / 影响面</h4><div id="ent-detail" class="empty">点击左侧实体查看受影响用例</div></div>
      </div>
      <div class="card" style="margin-top:14px"><h4 style="margin:0 0 8px">Context Bundle（注入生成 prompt）</h4><pre id="ent-ctx" class="muted mono" style="white-space:pre-wrap;background:#f8fafc;padding:10px;border-radius:8px;font-size:12px">—</pre></div>`;
    this.loadList();
  },

  switchProj(v) { this._pid = Number(v); this.loadList(); },

  _msg(t, ok) { const m = document.getElementById('ent-msg'); if (m) { m.textContent = t; m.style.color = ok ? '#16a34a' : '#dc2626'; } },

  async loadList() {
    if (!this._pid) return;
    try {
      this._ents = await App.api(`/api/business-entities?project_id=${this._pid}`);
    } catch (e) { this._ents = []; this._msg(e.message, false); return; }
    const box = document.getElementById('ent-list');
    if (!this._ents.length) { box.className = 'empty'; box.textContent = '暂无实体，点「从知识文档抽取」'; return; }
    box.className = '';
    box.innerHTML = this._ents.map(en => {
      const st = en.status === 'published' ? 'green' : (en.status === 'deprecated' ? 'gray' : 'amber');
      const conf = (en.confidence * 100).toFixed(0) + '%';
      const acts = en.status === 'draft'
        ? `<button class="btn small" onclick="EntitiesPage.review(${en.id},'approve')">通过</button>
           <button class="btn ghost small" onclick="EntitiesPage.review(${en.id},'reject')">拒绝</button>` : '';
      return `<div style="border-top:1px solid #f1f5f9;padding:8px">
        <div style="display:flex;justify-content:space-between;align-items:center">
          <span class="mono" style="cursor:pointer;color:#2563eb" onclick="EntitiesPage.detail(${en.id})">${_e(en.name)}</span>
          <span><span class="tag ${st}">${en.status}</span> <span class="muted">置信 ${conf}</span></span>
        </div>
        <div class="muted" style="font-size:12px;margin-top:2px">${_e(en.etype)} · 关系 ${(en.relations||[]).length} 条</div>
        <div style="margin-top:4px">${acts}
          <button class="btn ghost small" onclick="EntitiesPage.touch(${en.id})">改版·标待复核</button></div>
      </div>`;
    }).join('');
  },

  async extract() {
    if (!this._pid) return this._msg('请先选择项目', false);
    let docs = [];
    try { docs = await App.api(`/api/knowledge?project_id=${this._pid}`); } catch (e) {}
    const ready = docs.filter(d => d.status === 'ready');
    if (!ready.length) return this._msg('该项目无 ready 状态的知识文档，请先在知识库上传解析', false);
    const id = prompt('从哪个文档抽取？\n' + ready.map(d => `${d.id}. ${d.name}`).join('\n'), ready[0].id);
    if (!id) return;
    try {
      const r = await App.api('/api/business-entities/extract', { method: 'POST', body: JSON.stringify({ project_id: this._pid, doc_id: Number(id) }) });
      this._msg(`抽取完成：${r.count} 个实体（默认 draft）`, true);
      this.loadList();
    } catch (e) { this._msg(e.message, false); }
  },

  async review(id, decision) {
    try { await App.api(`/api/business-entities/${id}/review`, { method: 'POST', body: JSON.stringify({ decision }) }); this.loadList(); }
    catch (e) { this._msg(e.message, false); }
  },

  async touch(id) {
    try {
      const r = await App.api(`/api/business-entities/${id}/touch`, { method: 'POST', body: JSON.stringify({ reason: '人工触发改版' }) });
      this._msg(`已把 ${r.affected} 条受影响血缘置为 pending_review`, true);
      this.detail(id);
    } catch (e) { this._msg(e.message, false); }
  },

  async detail(id) {
    try {
      const [ent, lines] = await Promise.all([
        App.api(`/api/business-entities/${id}`),
        App.api(`/api/business-entities/${id}/lineage`),
      ]);
      const box = document.getElementById('ent-detail');
      const rows = lines.length
        ? lines.map(l => {
            const st = l.status === 'pending_review' ? 'amber' : 'green';
            return `<tr><td>${l.case_type}#${l.case_id}</td><td class="mono">${_e(l.assertion_ref)}</td>
              <td>${(l.confidence*100).toFixed(0)}%</td><td><span class="tag ${st}">${l.status}</span></td></tr>`;
          }).join('')
        : `<tr><td colspan="4" class="muted">暂无断言引用该实体</td></tr>`;
      box.innerHTML = `<h4 style="margin:0 0 6px">${_e(ent.name)}（${ent.status}）</h4>
        <div class="muted" style="font-size:12px;margin-bottom:6px">来源文档 ${ent.source_doc_id} · 片段 ${ent.source_chunk_id}</div>
        <table style="width:100%;font-size:12px"><thead><tr><th>用例</th><th>断言</th><th>置信</th><th>状态</th></tr></thead>
        <tbody>${rows}</tbody></table>`;
    } catch (e) { document.getElementById('ent-detail').textContent = e.message; }
  },

  async showContext() {
    try {
      const b = await App.api(`/api/business-context?project_id=${this._pid}`);
      document.getElementById('ent-ctx').textContent = b.prompt_supplement || '（无可注入上下文）';
    } catch (e) { this._msg(e.message, false); }
  },
};

window.PAGES['entities'] = function (parts, el) { window.EntitiesPage.load(el); };
