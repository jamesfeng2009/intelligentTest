/* 通知中心（Shard C · 通知）：通道管理 + 规则管理 + 投递记录（双层标志分两列） */
window.PAGES = window.PAGES || {};

function _nEsc(s) { return String(s == null ? '' : s).replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c])); }
function _nTime(s) { return _nEsc((s || '').replace('T', ' ').slice(0, 19)) || '—'; }

window.NotifyPage = {
  _tab: 'channels',
  _channels: [],

  async load(el) {
    el.innerHTML = `
      <div class="tabs">
        <div class="tab ${this._tab === 'channels' ? 'active' : ''}" data-t="channels" onclick="NotifyPage.switchTab('channels')">通道管理</div>
        <div class="tab ${this._tab === 'rules' ? 'active' : ''}" data-t="rules" onclick="NotifyPage.switchTab('rules')">规则管理</div>
        <div class="tab ${this._tab === 'records' ? 'active' : ''}" data-t="records" onclick="NotifyPage.switchTab('records')">投递记录</div>
      </div>
      <div id="nt-body"></div>
      <div id="nt-modal"></div>`;
    this.refresh();
  },

  switchTab(t) {
    this._tab = t;
    document.querySelectorAll('#nt-body') || 0;
    document.querySelectorAll('.tabs .tab').forEach(x =>
      x.classList.toggle('active', x.dataset.t === t));
    this.refresh();
  },

  async refresh() {
    if (this._tab === 'channels') await this.loadChannels();
    else if (this._tab === 'rules') await this.loadRules();
    else await this.loadRecords();
  },

  /* ---------- 通道 ---------- */
  async loadChannels() {
    const el = document.getElementById('nt-body');
    el.innerHTML = '<div class="empty">加载中…</div>';
    try {
      const list = await App.api('/api/notify-channels');
      this._channels = list;
      el.innerHTML = `
        <div class="card">
          <div style="display:flex;justify-content:space-between;align-items:center">
            <h3 style="margin:0">通知通道</h3>
            <button class="btn primary" onclick="NotifyPage.openChannelModal()">+ 新建通道</button>
          </div>
        </div>
        <div class="card" style="overflow:auto">
        ${list.length ? `<table style="width:100%;font-size:13px;border-collapse:collapse">
          <thead><tr style="text-align:left;color:#64748b"><th style="padding:8px">名称</th><th>类型</th><th>配置</th><th>启用</th><th style="text-align:right">操作</th></tr></thead>
          <tbody>${list.map(c => `<tr style="border-top:1px solid #f1f5f9">
            <td style="padding:8px">${_nEsc(c.name)}</td>
            <td><span class="tag purple">${_nEsc(c.channel_type)}</span></td>
            <td class="muted mono" style="max-width:320px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${_nEsc(JSON.stringify(c.config))}</td>
            <td><span class="tag ${c.enabled ? 'green' : 'gray'}">${c.enabled ? '启用' : '停用'}</span></td>
            <td style="text-align:right;white-space:nowrap">
              <button class="btn ghost small" onclick="NotifyPage.openChannelModal(${c.id})">编辑</button>
              <button class="btn ghost small" onclick="NotifyPage.removeChannel(${c.id})">删除</button>
            </td></tr>`).join('')}</tbody></table>`
        : '<div class="empty">暂无通道，先新建一个（邮件 / 飞书 / 企微 / 钉钉）</div>'}
        </div>`;
    } catch (e) { el.innerHTML = `<div class="empty">${_nEsc(e.message)}</div>`; }
  },

  openChannelModal(id) {
    let ch = { name: '', channel_type: 'feishu', config: {}, enabled: true };
    if (id) {
      App.api('/api/notify-channels').then(list => {
        const f = list.find(x => x.id === id);
        if (f) this._renderChannelModal(f);
      });
      return;
    }
    this._renderChannelModal(ch);
  },

  _renderChannelModal(c) {
    const cfg = c.config || {};
    const fields = {
      feishu: `<div class="form-row"><label>Webhook URL</label><input id="nc-webhook" class="ipt" value="${_nEsc(cfg.webhook || '')}" placeholder="https://open.feishu.cn/open-apis/bot/v2/hook/..."></div>`,
      wecom:  `<div class="form-row"><label>Webhook URL</label><input id="nc-webhook" class="ipt" value="${_nEsc(cfg.webhook || '')}" placeholder="https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=..."></div>`,
      dingtalk: `<div class="form-row"><label>Webhook URL</label><input id="nc-webhook" class="ipt" value="${_nEsc(cfg.webhook || '')}" placeholder="https://oapi.dingtalk.com/robot/send?access_token=..."></div>`,
      email: `
        <div style="display:flex;gap:10px">
          <div class="form-row" style="flex:2"><label>SMTP Host</label><input id="nc-host" class="ipt" value="${_nEsc(cfg.host || '')}" placeholder="smtp.exmail.qq.com"></div>
          <div class="form-row" style="flex:1"><label>Port</label><input id="nc-port" class="ipt" value="${_nEsc(cfg.port || 465)}"></div>
        </div>
        <div style="display:flex;gap:10px">
          <div class="form-row" style="flex:1"><label>账号</label><input id="nc-user" class="ipt" value="${_nEsc(cfg.user || '')}"></div>
          <div class="form-row" style="flex:1"><label>密码/授权码</label><input id="nc-pass" class="ipt" type="password" value="${_nEsc(cfg.password || '')}" placeholder="留空表示不修改"></div>
        </div>
        <div style="display:flex;gap:10px">
          <div class="form-row" style="flex:1"><label>发件人</label><input id="nc-from" class="ipt" value="${_nEsc(cfg.from || '')}"></div>
          <div class="form-row" style="flex:1"><label>收件人（逗号分隔）</label><input id="nc-to" class="ipt" value="${_nEsc(cfg.to || '')}"></div>
        </div>`
    };
    document.getElementById('nt-modal').innerHTML = `
      <div class="modal-mask" style="display:flex" onclick="if(event.target===this)NotifyPage.closeModal()">
        <div class="modal-card" style="max-width:560px">
          <h3>${c.id ? '编辑通道' : '新建通道'}</h3>
          <div class="form-row"><label>名称</label><input id="nc-name" class="ipt" value="${_nEsc(c.name)}" placeholder="如 团队飞书群"></div>
          <div class="form-row"><label>类型</label>
            <select id="nc-type" class="ipt" onchange="NotifyPage.onChannelTypeChange()">
              ${['feishu','wecom','dingtalk','email'].map(t => `<option value="${t}" ${c.channel_type === t ? 'selected' : ''}>${{feishu:'飞书',wecom:'企业微信',dingtalk:'钉钉',email:'邮件(SMTP)'}[t]}</option>`).join('')}
            </select></div>
          <div id="nc-fields">${fields[c.channel_type] || ''}</div>
          <div class="form-row"><label style="display:inline-flex;align-items:center;gap:6px;cursor:pointer">
            <input id="nc-enabled" type="checkbox" ${c.enabled ? 'checked' : ''}> 启用</label></div>
          <div id="nc-msg" class="login-msg"></div>
          <div style="display:flex;gap:10px;margin-top:14px">
            <button class="btn primary" style="flex:1" onclick="NotifyPage.saveChannel(${c.id || 0})">保存</button>
            <button class="btn ghost" onclick="NotifyPage.closeModal()">取消</button>
          </div>
        </div>
      </div>`;
  },
  onChannelTypeChange() {
    const t = document.getElementById('nc-type').value;
    this._renderChannelModal({ id: 0, name: document.getElementById('nc-name').value, channel_type: t, config: {}, enabled: document.getElementById('nc-enabled') ? document.getElementById('nc-enabled').checked : true });
  },
  async saveChannel(id) {
    const type = document.getElementById('nc-type').value;
    const cfg = {};
    if (type === 'email') {
      cfg.host = document.getElementById('nc-host').value.trim();
      cfg.port = Number(document.getElementById('nc-port').value || 465);
      cfg.user = document.getElementById('nc-user').value.trim();
      cfg.from = document.getElementById('nc-from').value.trim();
      cfg.to = document.getElementById('nc-to').value.trim();
      const p = document.getElementById('nc-pass').value;
      if (p) cfg.password = p;
    } else {
      cfg.webhook = document.getElementById('nc-webhook').value.trim();
    }
    const body = {
      name: document.getElementById('nc-name').value.trim(),
      channel_type: type, config: cfg,
      enabled: document.getElementById('nc-enabled').checked,
    };
    try {
      if (id) await App.api('/api/notify-channels/' + id, { method: 'PUT', body: JSON.stringify(body) });
      else await App.api('/api/notify-channels', { method: 'POST', body: JSON.stringify(body) });
      this.closeModal(); this.loadChannels();
    } catch (e) { document.getElementById('nc-msg').textContent = e.message; }
  },
  async removeChannel(id) {
    if (!confirm('删除该通道？引用它的规则将不再投递到这里。')) return;
    try { await App.api('/api/notify-channels/' + id, { method: 'DELETE' }); this.loadChannels(); }
    catch (e) { alert(e.message); }
  },

  /* ---------- 规则 ---------- */
  async loadRules() {
    const el = document.getElementById('nt-body');
    el.innerHTML = '<div class="empty">加载中…</div>';
    try {
      const [rules, chans] = await Promise.all([
        App.api('/api/notify-rules'), App.api('/api/notify-channels')]);
      this._channels = chans;
      const chName = id => (chans.find(c => c.id === id) || {}).name || '#' + id;
      el.innerHTML = `
        <div class="card">
          <div style="display:flex;justify-content:space-between;align-items:center">
            <h3 style="margin:0">通知规则</h3>
            <button class="btn primary" onclick="NotifyPage.openRuleModal()">+ 新建规则</button>
          </div>
        </div>
        <div class="card" style="overflow:auto">
        ${rules.length ? `<table style="width:100%;font-size:13px;border-collapse:collapse">
          <thead><tr style="text-align:left;color:#64748b"><th style="padding:8px">名称</th><th>触发条件</th><th>通道</th><th>目标过滤</th><th>启用</th><th style="text-align:right">操作</th></tr></thead>
          <tbody>${rules.map(r => `<tr style="border-top:1px solid #f1f5f9">
            <td style="padding:8px">${_nEsc(r.name)}</td>
            <td>${r.on_success ? '<span class="tag green">成功时</span>' : ''} ${r.on_failure ? '<span class="tag red">失败时</span>' : ''}</td>
            <td class="muted">${(r.channel_ids || []).map(chName).join('、')}</td>
            <td class="muted">${r.target_type ? _nEsc(r.target_type) + (r.target_id ? ' #' + r.target_id : ' 全部') : '全部目标'}</td>
            <td><span class="tag ${r.enabled ? 'green' : 'gray'}">${r.enabled ? '启用' : '停用'}</span></td>
            <td style="text-align:right;white-space:nowrap">
              <button class="btn ghost small" onclick="NotifyPage.openRuleModal(${r.id})">编辑</button>
              <button class="btn ghost small" onclick="NotifyPage.removeRule(${r.id})">删除</button>
            </td></tr>`).join('')}</tbody></table>`
        : '<div class="empty">暂无规则</div>'}
        </div>`;
    } catch (e) { el.innerHTML = `<div class="empty">${_nEsc(e.message)}</div>`; }
  },

  openRuleModal(id) {
    const self = this;
    const render = (chans) => {
      let rule = { name: '', channel_ids: [], on_success: true, on_failure: true, target_type: '', target_id: 0, enabled: true };
      if (id) {
        App.api('/api/notify-rules').then(list => {
          const f = list.find(x => x.id === id);
          if (f) self._renderRuleModal(f);
        });
        return;
      }
      self._renderRuleModal(rule);
    };
    App.api('/api/notify-channels').then(chans => { this._channels = chans; render(chans); });
  },
  _renderRuleModal(r) {
    const chans = this._channels || [];
    const chOpts = chans.map(c =>
      `<label style="display:flex;align-items:center;gap:6px;font-size:13px;margin-bottom:6px;cursor:pointer">
        <input type="checkbox" name="nr-ch" value="${c.id}" ${(r.channel_ids || []).includes(c.id) ? 'checked' : ''}>
        ${_nEsc(c.name)} <span class="muted">(${_nEsc(c.channel_type)})</span></label>`).join('');
    document.getElementById('nt-modal').innerHTML = `
      <div class="modal-mask" style="display:flex" onclick="if(event.target===this)NotifyPage.closeModal()">
        <div class="modal-card" style="max-width:520px">
          <h3>${r.id ? '编辑规则' : '新建规则'}</h3>
          <div class="form-row"><label>规则名称</label><input id="nr-name" class="ipt" value="${_nEsc(r.name)}"></div>
          <div class="form-row"><label>触发条件（两个独立开关）</label>
            <label style="display:flex;align-items:center;gap:6px;font-size:13px;margin-bottom:4px;cursor:pointer"><input type="checkbox" id="nr-ok" ${r.on_success ? 'checked' : ''}> 任务<b>成功</b>时通知</label>
            <label style="display:flex;align-items:center;gap:6px;font-size:13px;cursor:pointer"><input type="checkbox" id="nr-fail" ${r.on_failure ? 'checked' : ''}> 任务<b>失败</b>时通知</label></div>
          <div class="form-row"><label>通知通道（多选）</label><div>${chOpts || '<span class="muted">请先在「通道管理」新建通道</span>'}</div></div>
          <div style="display:flex;gap:10px">
            <div class="form-row" style="flex:1"><label>目标类型（空=全部）</label>
              <select id="nr-tt" class="ipt">
                <option value="">全部</option>
                ${['ui_suite','ui_case','api_case','api_suite','script'].map(t => `<option value="${t}" ${r.target_type === t ? 'selected' : ''}>${t}</option>`).join('')}
              </select></div>
            <div class="form-row" style="flex:1"><label>目标 ID（0=全部）</label><input id="nr-tid" class="ipt" type="number" value="${r.target_id || 0}"></div>
          </div>
          <div class="form-row"><label style="display:inline-flex;align-items:center;gap:6px;cursor:pointer">
            <input id="nr-enabled" type="checkbox" ${r.enabled ? 'checked' : ''}> 启用</label></div>
          <div id="nr-msg" class="login-msg"></div>
          <div style="display:flex;gap:10px;margin-top:14px">
            <button class="btn primary" style="flex:1" onclick="NotifyPage.saveRule(${r.id || 0})">保存</button>
            <button class="btn ghost" onclick="NotifyPage.closeModal()">取消</button>
          </div>
        </div>
      </div>`;
  },
  async saveRule(id) {
    const channel_ids = Array.from(document.querySelectorAll('input[name="nr-ch"]:checked')).map(x => Number(x.value));
    const body = {
      name: document.getElementById('nr-name').value.trim(),
      on_success: document.getElementById('nr-ok').checked,
      on_failure: document.getElementById('nr-fail').checked,
      channel_ids,
      target_type: document.getElementById('nr-tt').value,
      target_id: Number(document.getElementById('nr-tid').value || 0),
      enabled: document.getElementById('nr-enabled').checked,
    };
    try {
      if (id) await App.api('/api/notify-rules/' + id, { method: 'PUT', body: JSON.stringify(body) });
      else await App.api('/api/notify-rules', { method: 'POST', body: JSON.stringify(body) });
      this.closeModal(); this.loadRules();
    } catch (e) { document.getElementById('nr-msg').textContent = e.message; }
  },
  async removeRule(id) {
    if (!confirm('删除该规则？')) return;
    try { await App.api('/api/notify-rules/' + id, { method: 'DELETE' }); this.loadRules(); }
    catch (e) { alert(e.message); }
  },

  /* ---------- 投递记录（双层标志分两列） ---------- */
  async loadRecords() {
    const el = document.getElementById('nt-body');
    el.innerHTML = '<div class="empty">加载中…</div>';
    try {
      const list = await App.api('/api/notify-records?limit=200');
      el.innerHTML = `<div class="card">
        <h3>投递记录</h3>
        <p class="hint" style="margin-bottom:10px">「任务事件」= 运行本身成败；「渠道投递」= 该通道是否成功送达，二者独立落库。</p>
        <div style="overflow:auto">
        ${list.length ? `<table style="width:100%;font-size:13px;border-collapse:collapse">
          <thead><tr style="text-align:left;color:#64748b">
            <th style="padding:8px">#</th><th>运行</th><th>任务事件</th><th>渠道投递</th><th>通道</th><th>明细</th><th>时间</th></tr></thead>
          <tbody>${list.map(r => `<tr style="border-top:1px solid #f1f5f9">
            <td style="padding:8px">${r.id}</td>
            <td><a class="link" href="#/runs/${r.run_id}">运行 #${r.run_id}</a></td>
            <td>${r.task_event === 'success' ? '<span class="tag green">成功</span>' : '<span class="tag red">失败</span>'}</td>
            <td>${r.delivered ? '<span class="tag green">已送达</span>' : '<span class="tag red">未送达</span>'}</td>
            <td class="muted">通道 #${r.channel_id}</td>
            <td class="muted" style="max-width:260px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${_nEsc(r.detail)}">${_nEsc(r.detail)}</td>
            <td class="muted">${_nTime(r.created_at)}</td>
          </tr>`).join('')}</tbody></table>`
        : '<div class="empty">暂无投递记录</div>'}
        </div></div>`;
    } catch (e) { el.innerHTML = `<div class="empty">${_nEsc(e.message)}</div>`; }
  },

  closeModal() { document.getElementById('nt-modal').innerHTML = ''; }
};

window.PAGES['notify'] = function (parts, el) { window.NotifyPage.load(el); };
