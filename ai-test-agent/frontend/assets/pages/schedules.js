/* 定时任务（Shard C · 调度）：列表 + 新建/编辑 modal + cron 预览 + 启停 + 立即执行 */
window.PAGES = window.PAGES || {};

function _sEsc(s) { return String(s == null ? '' : s).replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c])); }
function _sTime(s) { return _sEsc((s || '').replace('T', ' ').slice(0, 19)) || '—'; }

const TARGET_LABEL = { ui_suite: 'UI 套件', ui_case: 'UI 用例', api_case: 'API 用例', api_suite: 'API 套件', script: '脚本' };

window.SchedPage = {
  _projects: [],

  async load(el) {
    el.innerHTML = '<div class="empty">加载中…</div>';
    try { this._projects = await App.api('/api/projects'); } catch (e) { this._projects = []; }
    el.innerHTML = `
      <div class="card">
        <div style="display:flex;justify-content:space-between;align-items:center">
          <h3 style="margin:0">定时任务</h3>
          <button class="btn primary" onclick="SchedPage.openModal()">+ 新建定时任务</button>
        </div>
      </div>
      <div id="sch-body"></div>
      <div id="sch-modal"></div>`;
    this.reload();
  },

  async reload() {
    const el = document.getElementById('sch-body');
    if (!el) return;
    el.innerHTML = '<div class="empty">加载中…</div>';
    try {
      const list = await App.api('/api/schedules');
      if (!list.length) { el.innerHTML = '<div class="empty">暂无定时任务，点右上角新建</div>'; return; }
      el.innerHTML = `<div class="card" style="overflow:auto"><table style="width:100%;font-size:13px;border-collapse:collapse">
        <thead><tr style="text-align:left;color:#64748b">
          <th style="padding:8px">名称</th><th>目标</th><th>Cron</th><th>启用</th>
          <th>上次执行</th><th>下次执行</th><th style="text-align:right">操作</th></tr></thead>
        <tbody>${list.map(s => `<tr style="border-top:1px solid #f1f5f9">
          <td style="padding:8px">${_sEsc(s.name)}</td>
          <td>${TARGET_LABEL[s.target_type] || s.target_type} #${s.target_id}</td>
          <td class="mono">${_sEsc(s.cron)}</td>
          <td><span class="tag ${s.enabled ? 'green' : 'gray'}">${s.enabled ? '启用中' : '已停用'}</span></td>
          <td class="muted">${_sTime(s.last_run_at)}</td>
          <td class="muted">${_sTime(s.next_run_at)}</td>
          <td style="text-align:right;white-space:nowrap">
            <button class="btn ghost small" onclick="SchedPage.toggle(${s.id}, ${!s.enabled})">${s.enabled ? '停用' : '启用'}</button>
            <button class="btn ghost small" onclick="SchedPage.runNow(${s.id})">立即执行</button>
            <button class="btn ghost small" onclick="SchedPage.openModal(${s.id})">编辑</button>
            <button class="btn ghost small" onclick="SchedPage.remove(${s.id})">删除</button>
          </td>
        </tr>`).join('')}</tbody></table></div>`;
    } catch (e) { el.innerHTML = `<div class="empty">加载失败：${_sEsc(e.message)}</div>`; }
  },

  async toggle(id, enabled) {
    try { await App.api('/api/schedules/' + id, { method: 'PUT', body: JSON.stringify({ enabled }) }); this.reload(); }
    catch (e) { alert(e.message); }
  },
  async runNow(id) {
    try { const r = await App.api('/api/schedules/' + id + '/run', { method: 'POST' });
      alert(r.ok ? '已触发运行' : ('触发未完成：' + (r.reason || ''))); this.reload(); }
    catch (e) { alert(e.message); }
  },
  async remove(id) {
    if (!confirm('确认删除该定时任务？')) return;
    try { await App.api('/api/schedules/' + id, { method: 'DELETE' }); this.reload(); }
    catch (e) { alert(e.message); }
  },

  openModal(editId) {
    const self = this;
    let sched = { name: '', project_id: this._projects[0] ? this._projects[0].id : 0,
      target_type: 'ui_suite', target_id: '', cron: '0 9 * * *', enabled: true };
    if (editId) {
      App.api('/api/schedules').then(list => {
        const found = list.find(x => x.id === editId);
        if (found) self._renderModal(found);
      });
      return;
    }
    this._renderModal(sched);
  },

  _renderModal(s) {
    const projOpts = this._projects.map(p => `<option value="${p.id}" ${s.project_id === p.id ? 'selected' : ''}>${_sEsc(p.name)}</option>`).join('');
    const ttOpts = Object.keys(TARGET_LABEL).map(t =>
      `<option value="${t}" ${s.target_type === t ? 'selected' : ''}>${TARGET_LABEL[t]}</option>`).join('');
    document.getElementById('sch-modal').innerHTML = `
      <div class="modal-mask" style="display:flex" onclick="if(event.target===this)SchedPage.closeModal()">
        <div class="modal-card" style="max-width:560px">
          <h3>${s.id ? '编辑定时任务' : '新建定时任务'}</h3>
          <div class="form-row"><label>名称</label><input id="sc-name" class="ipt" value="${_sEsc(s.name)}" placeholder="如 每日回归套件"></div>
          <div class="form-row"><label>所属项目</label><select id="sc-proj" class="ipt">${projOpts}</select></div>
          <div style="display:flex;gap:10px">
            <div class="form-row" style="flex:1"><label>目标类型</label><select id="sc-tt" class="ipt">${ttOpts}</select></div>
            <div class="form-row" style="flex:1"><label>目标 ID</label><input id="sc-tid" class="ipt" type="number" value="${_sEsc(s.target_id)}" placeholder="如 1"></div>
          </div>
          <div class="form-row">
            <label>Cron 表达式（分 时 日 月 周）</label>
            <input id="sc-cron" class="ipt mono" value="${_sEsc(s.cron)}" placeholder="0 9 * * 1-5">
            <div style="display:flex;gap:8px;margin-top:6px">
              <button class="btn ghost small" onclick="SchedPage.previewCron()">解析最近 5 次执行时间</button>
            </div>
            <div id="sc-preview" class="hint" style="margin-top:6px"></div>
          </div>
          <div class="form-row"><label style="display:inline-flex;align-items:center;gap:6px;cursor:pointer">
            <input id="sc-enabled" type="checkbox" ${s.enabled ? 'checked' : ''}> 启用该定时任务</label></div>
          <div id="sc-msg" class="login-msg"></div>
          <div style="display:flex;gap:10px;margin-top:14px">
            <button class="btn primary" style="flex:1" onclick="SchedPage.save(${s.id || 0})">保存</button>
            <button class="btn ghost" onclick="SchedPage.closeModal()">取消</button>
          </div>
        </div>
      </div>`;
  },
  closeModal() { document.getElementById('sch-modal').innerHTML = ''; },

  async previewCron() {
    const cron = document.getElementById('sc-cron').value.trim();
    const box = document.getElementById('sc-preview');
    try {
      const r = await App.api('/api/schedules/cron-preview?cron=' + encodeURIComponent(cron));
      box.innerHTML = '将在以下时间执行：<br>' + r.next.map(t => `<span class="mono">${_sEsc(t.replace('T', ' ').slice(0, 19))}</span>`).join('<br>');
    } catch (e) { box.innerHTML = '<span style="color:#dc2626">' + _sEsc(e.message) + '</span>'; }
  },

  async save(id) {
    const body = {
      name: document.getElementById('sc-name').value.trim(),
      project_id: Number(document.getElementById('sc-proj').value),
      target_type: document.getElementById('sc-tt').value,
      target_id: Number(document.getElementById('sc-tid').value),
      cron: document.getElementById('sc-cron').value.trim(),
      enabled: document.getElementById('sc-enabled').checked,
    };
    try {
      if (id) await App.api('/api/schedules/' + id, { method: 'PUT', body: JSON.stringify(body) });
      else await App.api('/api/schedules', { method: 'POST', body: JSON.stringify(body) });
      this.closeModal(); this.reload();
    } catch (e) { document.getElementById('sc-msg').textContent = e.message; }
  }
};

window.PAGES['schedules'] = function (parts, el) { window.SchedPage.load(el); };
