/* 运行报告（Shard C · 证据）：列表 + 详情步骤时间线 + 实时进度 + 离线报告下载 */
window.PAGES = window.PAGES || {};

function _rEsc(s) { return String(s == null ? '' : s).replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c])); }
function _rStatusTag(st) {
  const cls = (['success','passed','done','ok'].includes(st)) ? 'green'
    : (['failed','error','timeout','failure'].includes(st)) ? 'red' : 'blue';
  return `<span class="tag ${cls}">${_rEsc(st)}</span>`;
}
function _rDur(r) {
  if (!r.started_at || !r.finished_at) return '—';
  const ms = new Date(r.finished_at) - new Date(r.started_at);
  if (isNaN(ms) || ms < 0) return '—';
  return (ms / 1000).toFixed(1) + 's';
}
function _rTime(s) { return _rEsc((s || '').replace('T', ' ').slice(0, 19)); }

/* 全局命名空间（供 onclick 调用） */
window.RunsPage = {
  _poll: null,

  async loadList(el) {
    el.innerHTML = '<div class="empty">加载中…</div>';
    let projects = [];
    try { projects = await App.api('/api/projects'); } catch (e) {}
    const projOpts = projects.map(p => `<option value="${p.id}">${_rEsc(p.name)}</option>`).join('');
    el.innerHTML = `
      <div class="card">
        <div style="display:flex;gap:12px;flex-wrap:wrap;align-items:flex-end">
          <div class="form-row" style="margin:0;min-width:180px;flex:1">
            <label>项目</label>
            <select id="rf-proj" class="ipt"><option value="">全部</option>${projOpts}</select>
          </div>
          <div class="form-row" style="margin:0;min-width:140px;flex:1">
            <label>状态</label>
            <select id="rf-status" class="ipt">
              <option value="">全部</option>
              <option value="running">运行中</option>
              <option value="success">成功</option>
              <option value="failed">失败</option>
            </select>
          </div>
          <div class="form-row" style="margin:0;min-width:160px;flex:1">
            <label>目标类型</label>
            <select id="rf-type" class="ipt">
              <option value="">全部</option>
              <option value="ui_suite">UI 套件</option>
              <option value="ui_case">UI 用例</option>
              <option value="api_case">API 用例</option>
              <option value="api_suite">API 套件</option>
              <option value="script">脚本</option>
            </select>
          </div>
          <button class="btn primary" onclick="RunsPage.reloadList()">查询</button>
        </div>
      </div>
      <div id="rf-body"></div>`;
    ['rf-proj', 'rf-status', 'rf-type'].forEach(id =>
      document.getElementById(id).onchange = () => this.reloadList());
    this.reloadList();
  },

  async reloadList() {
    const el = document.getElementById('rf-body');
    if (!el) return;
    el.innerHTML = '<div class="empty">加载中…</div>';
    const p = document.getElementById('rf-proj').value;
    const s = document.getElementById('rf-status').value;
    const t = document.getElementById('rf-type').value;
    const qs = new URLSearchParams();
    if (p) qs.set('project_id', p);
    if (s) qs.set('status', s);
    if (t) qs.set('target_type', t);
    try {
      const runs = await App.api('/api/asset-runs?' + qs.toString());
      if (!runs.length) { el.innerHTML = '<div class="empty">暂无运行记录</div>'; return; }
      el.innerHTML = `<div class="card" style="overflow:auto"><table style="width:100%;font-size:13px;border-collapse:collapse">
        <thead><tr style="text-align:left;color:#64748b">
          <th style="padding:8px">#</th><th>目标</th><th>引擎/浏览器</th><th>状态</th>
          <th>通过/失败</th><th>耗时</th><th>触发</th><th>开始时间</th><th></th></tr></thead>
        <tbody>${runs.map(r => `<tr style="border-top:1px solid #f1f5f9">
          <td style="padding:8px">${r.id}</td>
          <td>${_rEsc(r.target_type)} #${r.target_id}</td>
          <td class="muted">${_rEsc(r.engine)} / ${_rEsc(r.browser)}</td>
          <td>${_rStatusTag(r.status)}</td>
          <td><span class="tag green">${r.passed}</span> <span class="tag red">${r.failed}</span></td>
          <td>${_rDur(r)}</td>
          <td class="muted">${_rEsc(r.trigger_type)}</td>
          <td class="muted">${_rTime(r.started_at)}</td>
          <td><a class="link" href="#/runs/${r.id}">详情</a></td>
        </tr>`).join('')}</tbody></table></div>`;
    } catch (e) { el.innerHTML = `<div class="empty">加载失败：${_rEsc(e.message)}</div>`; }
  },

  async loadDetail(id, el) {
    if (this._poll) { clearTimeout(this._poll); this._poll = null; }
    el.innerHTML = '<div class="empty">加载中…</div>';
    const self = this;

    async function load() {
      let r;
      try { r = await App.api('/api/asset-runs/' + id); }
      catch (e) { el.innerHTML = `<div class="empty">${_rEsc(e.message)}</div>`; return; }
      render(r);
      if (r.status === 'running') {
        self._poll = setTimeout(load, 2000);
      } else { self._poll = null; }
    }

    function render(r) {
      const steps = r.steps || [];
      const stepHtml = steps.map((st, i) => {
        const ok = st.status === 'passed';
        const cls = ok ? 'tl-item' : 'tl-item err';
        const name = _rEsc(st.name || '步骤 ' + (i + 1));
        const stTag = ok
          ? '<span class="tag green">passed</span>'
          : `<span class="tag red">${_rEsc(st.status || 'failed')}</span>`;
        const durTxt = st.duration_ms ? (Number(st.duration_ms) / 1000).toFixed(1) + 's' : '—';
        const err = st.error ? `<div class="tl-detail" style="color:#b91c1c">${_rEsc(st.error)}</div>` : '';
        const logs = st.logs || [];
        const logsHtml = logs.length
          ? `<details style="margin-top:4px"><summary class="muted" style="cursor:pointer">日志（${logs.length} 行）</summary>
               <div class="tl-detail" style="background:#0f172a;color:#e2e8f0;padding:8px;border-radius:6px;margin-top:4px">${_rEsc(logs.join('\n'))}</div></details>`
          : '';
        let media = '';
        if (st.screenshot) media += `<img src="${_rEsc(st.screenshot)}" style="max-width:220px;border:1px solid #e5e7eb;border-radius:6px;margin-top:6px;cursor:zoom-in" onclick="RunsPage.zoom(this.src)">`;
        if (st.gif) media += `<img src="${_rEsc(st.gif)}" style="max-width:220px;border:1px solid #e5e7eb;border-radius:6px;margin:6px 0 0 6px;cursor:zoom-in" onclick="RunsPage.zoom(this.src)">`;
        if (st.video) media += `<div style="margin-top:6px"><a class="link" href="${_rEsc(st.video)}" target="_blank">▶ 视频证据</a></div>`;
        return `<div class="${cls}">
          <div class="tl-step"><b>#${i + 1}</b> ${name} ${stTag} <span class="muted">· ${durTxt}</span></div>
          ${err}${logsHtml}${media}</div>`;
      }).join('');

      el.innerHTML = `
        <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:12px">
          <a class="link" href="#/runs">← 返回列表</a>
          <div>
            <button class="btn ghost small" onclick="RunsPage.reloadDetail(${id})">刷新</button>
            <button class="btn primary small" onclick="RunsPage.downloadReport(${id})">下载离线报告</button>
          </div>
        </div>
        <div class="card">
          <h3>运行 #${r.id} ${_rStatusTag(r.status)}</h3>
          <div class="kv"><span class="k">目标</span><span class="v">${_rEsc(r.target_type)} #${r.target_id}</span></div>
          <div class="kv"><span class="k">引擎/浏览器</span><span class="v">${_rEsc(r.engine)} / ${_rEsc(r.browser)}</span></div>
          <div class="kv"><span class="k">通过/失败/总数</span><span class="v"><span class="tag green">${r.passed}</span> / <span class="tag red">${r.failed}</span> / ${r.total}</span></div>
          <div class="kv"><span class="k">触发</span><span class="v">${_rEsc(r.trigger_type)} · ${_rEsc(r.trigger_by)}</span></div>
          <div class="kv"><span class="k">开始</span><span class="v">${_rTime(r.started_at)}</span></div>
          <div class="kv"><span class="k">结束</span><span class="v">${_rTime(r.finished_at)}</span></div>
          <div class="kv"><span class="k">耗时</span><span class="v">${_rDur(r)}</span></div>
          ${r.summary ? `<div class="kv"><span class="k">摘要</span><span class="v">${_rEsc(r.summary)}</span></div>` : ''}
        </div>
        <div class="card">
          <h3>步骤证据时间线（${steps.length} 步）${r.status === 'running' ? ' <span class="muted">· 每 2s 自动刷新…</span>' : ''}</h3>
          ${steps.length ? `<div class="timeline">${stepHtml}</div>` : '<div class="empty">暂无步骤证据</div>'}
        </div>
        <div id="runs-zoom-mask" class="modal-mask" style="display:none" onclick="this.style.display='none'">
          <img style="max-width:92%;max-height:92%;border-radius:8px" id="runs-zoom-img">
        </div>`;
    }
    load();
  },

  reloadDetail(id) {
    window.PAGES['runs'](['runs', String(id)], document.getElementById('content'));
  },
  zoom(src) {
    const mask = document.getElementById('runs-zoom-mask');
    if (!mask) return;
    document.getElementById('runs-zoom-img').src = src;
    mask.style.display = 'flex';
  },
  async downloadReport(id) {
    try {
      const resp = await fetch('/api/asset-runs/' + id + '/report', {
        headers: { 'Authorization': 'Bearer ' + App.token }
      });
      if (!resp.ok) throw new Error('HTTP ' + resp.status);
      const blob = await resp.blob();
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url; a.download = 'asset-run-' + id + '.html';
      document.body.appendChild(a); a.click(); a.remove();
      URL.revokeObjectURL(url);
    } catch (e) { alert('下载失败：' + e.message); }
  }
};

window.PAGES['runs'] = function (parts, el) {
  if (parts[1]) window.RunsPage.loadDetail(parts[1], el);
  else window.RunsPage.loadList(el);
};
