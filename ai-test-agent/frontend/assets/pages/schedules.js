/* 定时任务（Shard C · 调度）：列表 + 新建/编辑 modal + cron 预览 + 启停 + 立即执行 */
window.PAGES = window.PAGES || {};

function _sEsc(s) { return String(s == null ? '' : s).replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c])); }
function _sTime(s) { return _sEsc((s || '').replace('T', ' ').slice(0, 19)) || '—'; }

const TARGET_LABEL = { ui_suite: 'UI 套件', ui_case: 'UI 用例', api_case: 'API 用例', api_suite: 'API 套件', script: '脚本' };
const RUN_STATUS_LABEL = {
  scheduled: '等待/重试中', triggered: '已触发', running: '运行中', success: '通过',
  failed: '失败', error: '执行错误', timeout: '超时', skipped: '已跳过',
  blocked: '阻断', missed: '已错过',
};
const RUN_STATUS_COLOR = {
  success: 'green', failed: 'red', error: 'red', timeout: 'orange',
  blocked: 'orange', skipped: 'gray', missed: 'gray', running: 'blue',
  triggered: 'blue', scheduled: 'orange',
};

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
          <td class="muted">${_sTime(s.last_run_at)}${s.last_result && s.last_result.run_id ? `<br><a class="link" href="#/runs/${s.last_result.run_id}">run #${s.last_result.run_id}</a> ${s.last_result.gate ? _sEsc(s.last_result.gate.decision || s.last_result.status) : (s.last_result.ok ? '已触发' : '触发失败')}` : ''}</td>
          <td class="muted">${_sTime(s.next_run_at)}</td>
          <td style="text-align:right;white-space:nowrap">
            <button class="btn ghost small" onclick="SchedPage.toggle(${s.id}, ${!s.enabled})">${s.enabled ? '停用' : '启用'}</button>
            <button class="btn ghost small" onclick="SchedPage.runNow(${s.id})">立即执行</button>
            <button class="btn ghost small" onclick="SchedPage.history(${s.id})">历史</button>
            <button class="btn ghost small" onclick="SchedPage.openModal(${s.id})">编辑</button>
            <button class="btn ghost small" onclick="SchedPage.remove(${s.id})">删除</button>
          </td>
        </tr>`).join('')}</tbody></table></div>`;
    } catch (e) { el.innerHTML = `<div class="empty">加载失败：${_sEsc(e.message)}</div>`; }
  },

  async toggle(id, enabled) {
    try {
      const action = enabled ? 'resume' : 'pause';
      await App.api('/api/schedules/' + id + '/' + action, { method: 'POST' });
      await this.reload();
    } catch (e) { alert(e.message); }
  },
  async runNow(id) {
    if (!confirm('确认立即执行？若目标包含写请求，仅允许在已授权测试环境运行。')) return;
    try {
      const r = await App.api('/api/schedules/' + id + '/run', {
        method: 'POST', body: JSON.stringify({ confirm_write_scope: true }) });
      const gate = r.gate && r.gate.decision ? `，门禁 ${r.gate.decision}（exit ${r.gate.exit_code}）` : '';
      const scheduleStatus = r.schedule_status || r.status;
      const state = RUN_STATUS_LABEL[scheduleStatus] || scheduleStatus;
      alert(`调度 #${r.schedule_run_id || r.id}：${state}${r.run_id ? '，run #' + r.run_id : ''}${gate}` +
        (r.error && ['failed', 'error', 'timeout', 'blocked', 'missed'].includes(scheduleStatus) ? '\n' + r.error : '') +
        (['running', 'triggered', 'scheduled'].includes(scheduleStatus) ? '\n可在“历史”中刷新查看终态。' : ''));
      await this.reload();
    } catch (e) { alert(e.message); }
  },
  async history(id) {
    document.getElementById('sch-modal').innerHTML = `
      <div class="modal-mask" style="display:flex" onclick="if(event.target===this)SchedPage.closeModal()">
        <div class="modal-card" style="max-width:1080px;width:94vw">
          <div style="display:flex;justify-content:space-between;align-items:center">
            <h3 style="margin:0">调度执行历史 · #${id}</h3>
            <div><button class="btn ghost small" onclick="SchedPage.history(${id})">刷新</button>
            <button class="btn ghost small" onclick="SchedPage.closeModal()">关闭</button></div>
          </div>
          <div id="sch-history-body" class="muted" style="margin-top:12px">加载中…</div>
        </div>
      </div>`;
    try {
      const data = await App.api('/api/schedules/' + id + '/runs?limit=100');
      const rows = data.items || [];
      const body = document.getElementById('sch-history-body');
      if (!rows.length) { body.innerHTML = '<div class="empty">暂无执行历史</div>'; return; }
      body.innerHTML = `<div style="overflow:auto;max-height:65vh"><table style="width:100%;font-size:12px;border-collapse:collapse">
        <thead><tr style="text-align:left;color:#64748b"><th style="padding:7px">ID/状态</th><th>计划/开始/结束</th>
          <th>尝试/HTTP</th><th>运行/门禁</th><th>原因与安全错误</th></tr></thead>
        <tbody>${rows.map(r => {
          const status = r.status || 'unknown';
          const color = RUN_STATUS_COLOR[status] || 'gray';
          const attempts = (r.attempt_history || []).map(a => `#${a.attempt}:${_sEsc(a.reason_code || a.http_status || 'ok')}`).join('<br>');
          return `<tr class="sch-history-row" data-run-status="${_sEsc(status)}" style="border-top:1px solid #e2e8f0;vertical-align:top">
            <td style="padding:7px;white-space:nowrap">#${r.id}<br><span class="tag ${color}">${_sEsc(RUN_STATUS_LABEL[status] || status)}</span>${r.queued ? '<br>排队中' : ''}${r.catch_up ? '<br>补跑一次' : ''}</td>
            <td class="muted" style="white-space:nowrap">计划 ${_sTime(r.scheduled_for)}<br>开始 ${_sTime(r.started_at)}<br>结束 ${_sTime(r.finished_at)}</td>
            <td>${r.attempts || 0} / ${_sEsc(r.http_status || '—')}<br><span class="muted">${attempts}</span></td>
            <td>${r.run_id ? `<a class="link" href="#/runs/${r.run_id}">run #${r.run_id}</a>` : '—'}<br>${r.gate && r.gate.decision ? _sEsc(r.gate.decision) + ' / exit ' + _sEsc(r.gate.exit_code) : '—'}</td>
            <td style="max-width:390px;word-break:break-word"><span class="mono">${_sEsc(r.reason_code || '')}</span><br>${_sEsc(r.error || '')}</td>
          </tr>`;
        }).join('')}</tbody></table></div>`;
    } catch (e) {
      document.getElementById('sch-history-body').innerHTML = `<div class="empty">历史加载失败：${_sEsc(e.message)}</div>`;
    }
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
          <div class="form-row"><label>所属项目</label><select id="sc-proj" class="ipt" onchange="SchedPage.loadTargets()">${projOpts}</select></div>
          <div style="display:flex;gap:10px">
            <div class="form-row" style="flex:1"><label>目标类型</label><select id="sc-tt" class="ipt" onchange="SchedPage.loadTargets()">${ttOpts}</select></div>
            <div class="form-row" style="flex:1"><label>目标</label><div id="sc-target-wrap"><input id="sc-tid" class="ipt" type="number" value="${_sEsc(s.target_id)}" placeholder="如 1"></div></div>
          </div>
          <div class="form-row"><label>调度覆盖参数（JSON，可选）</label><textarea id="sc-params" class="ipt" rows="3" placeholder='{"variables":{"key":"value"},"timeout_seconds":300}'>${_sEsc(JSON.stringify(s.params || {}, null, 2))}</textarea>
            <div class="hint">可覆盖环境、变量、超时和门禁；请勿在此填写 Token、密码等密钥。</div></div>
          <div class="form-row">
            <label>Cron 表达式（分 时 日 月 周）</label>
            <input id="sc-cron" class="ipt mono" value="${_sEsc(s.cron)}" placeholder="0 9 * * 1-5">
            <div style="display:flex;gap:8px;margin-top:6px">
              <button class="btn ghost small" onclick="SchedPage.previewCron()">解析最近 5 次执行时间</button>
            </div>
            <div id="sc-preview" class="hint" style="margin-top:6px"></div>
          </div>
          <div class="form-row" style="display:flex;gap:18px;flex-wrap:wrap;align-items:center">
            <label style="display:inline-flex;align-items:center;gap:6px;cursor:pointer">
              <input id="sc-enabled" type="checkbox" ${s.enabled ? 'checked' : ''}> 启用该定时任务</label>
            <label>重入策略
              <select id="sc-reentry" class="ipt" style="width:130px">
                <option value="skip" ${(s.reentry_policy || s.params?.reentry_policy || 'skip') === 'skip' ? 'selected' : ''}>skip（默认）</option>
                <option value="queue" ${(s.reentry_policy || s.params?.reentry_policy) === 'queue' ? 'selected' : ''}>queue（最多 1 次）</option>
              </select>
            </label>
            <label style="display:inline-flex;align-items:center;gap:6px;cursor:pointer" title="仅可证明全部为 GET/HEAD/OPTIONS 的目标会自动补跑一次">
              <input id="sc-catch-up" type="checkbox" ${(s.catch_up_once || s.params?.catch_up_once) ? 'checked' : ''}> 只读任务错过后补跑一次</label>
          </div>
          <div id="sc-msg" class="login-msg"></div>
          <div style="display:flex;gap:10px;margin-top:14px">
            <button class="btn primary" style="flex:1" onclick="SchedPage.save(${s.id || 0})">保存</button>
            <button class="btn ghost" onclick="SchedPage.closeModal()">取消</button>
          </div>
        </div>
      </div>`;
    this.loadTargets();
  },
  closeModal() { document.getElementById('sch-modal').innerHTML = ''; },

  async loadTargets() {
    const wrap = document.getElementById('sc-target-wrap');
    const type = document.getElementById('sc-tt')?.value;
    const pid = Number(document.getElementById('sc-proj')?.value || 0);
    const current = Number(document.getElementById('sc-tid')?.value || 0);
    if (!wrap) return;
    const path = type === 'api_suite' ? '/api/api-suites?project_id=' + pid
      : type === 'api_case' ? '/api/api-cases?project_id=' + pid : '';
    if (!path) {
      wrap.innerHTML = `<input id="sc-tid" class="ipt" type="number" value="${current}" placeholder="目标 ID">`;
      return;
    }
    wrap.innerHTML = '<select id="sc-tid" class="ipt"><option value="0">加载中…</option></select>';
    try {
      const rows = await App.api(path);
      wrap.innerHTML = `<select id="sc-tid" class="ipt"><option value="0">请选择</option>` + rows.map(x =>
        `<option value="${x.id}" ${x.id === current ? 'selected' : ''}>#${x.id} ${_sEsc(x.name)}</option>`).join('') + '</select>';
    } catch (e) {
      wrap.innerHTML = `<input id="sc-tid" class="ipt" type="number" value="${current}" title="${_sEsc(e.message)}">`;
    }
  },

  async previewCron() {
    const cron = document.getElementById('sc-cron').value.trim();
    const box = document.getElementById('sc-preview');
    try {
      const r = await App.api('/api/schedules/cron-preview?cron=' + encodeURIComponent(cron));
      box.innerHTML = '将在以下时间执行：<br>' + r.next.map(t => `<span class="mono">${_sEsc(t.replace('T', ' ').slice(0, 19))}</span>`).join('<br>');
    } catch (e) { box.innerHTML = '<span style="color:#dc2626">' + _sEsc(e.message) + '</span>'; }
  },

  async save(id) {
    let params = {};
    try {
      params = JSON.parse(document.getElementById('sc-params').value.trim() || '{}');
      if (!params || Array.isArray(params) || typeof params !== 'object') throw new Error('必须是 JSON 对象');
    } catch (e) {
      document.getElementById('sc-msg').textContent = '覆盖参数不是有效 JSON 对象：' + e.message;
      return;
    }
    const body = {
      name: document.getElementById('sc-name').value.trim(),
      project_id: Number(document.getElementById('sc-proj').value),
      target_type: document.getElementById('sc-tt').value,
      target_id: Number(document.getElementById('sc-tid').value),
      cron: document.getElementById('sc-cron').value.trim(),
      enabled: document.getElementById('sc-enabled').checked,
      params: {
        ...params,
        reentry_policy: document.getElementById('sc-reentry').value,
        queue_max: 1,
        catch_up_once: document.getElementById('sc-catch-up').checked,
      },
    };
    try {
      if (id) await App.api('/api/schedules/' + id, { method: 'PUT', body: JSON.stringify(body) });
      else await App.api('/api/schedules', { method: 'POST', body: JSON.stringify(body) });
      this.closeModal(); this.reload();
    } catch (e) { document.getElementById('sc-msg').textContent = e.message; }
  }
};

window.PAGES['schedules'] = function (parts, el) { window.SchedPage.load(el); };
