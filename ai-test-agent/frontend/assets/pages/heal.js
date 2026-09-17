/* 4c-C2 用例自愈复核页：draft 修订建议「旧值 vs 建议新值」对比，逐条 approve/reject。 */
window.PAGES = window.PAGES || {};

function _hEsc(s) { return String(s == null ? '' : s).replace(/[&<>"]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c])); }
function _hTime(s) { return _hEsc((s || '').replace('T', ' ').slice(0, 19)) || '—'; }
function _hVal(v) {
  if (v == null || v === '') return '<span class="muted">(空)</span>';
  if (typeof v === 'object') return '<span class="muted mono">' + _hEsc(JSON.stringify(v)) + '</span>';
  return _hEsc(String(v));
}

window.HealPage = {
  _tab: 'draft',
  _list: [],

  async load(el) {
    el.innerHTML = `
      <div class="tabs">
        <div class="tab ${this._tab === 'draft' ? 'active' : ''}" data-t="draft" onclick="HealPage.switchTab('draft')">待复核 (draft)</div>
        <div class="tab ${this._tab === 'all' ? 'active' : ''}" data-t="all" onclick="HealPage.switchTab('all')">全部</div>
      </div>
      <div class="card" style="margin-bottom:12px">
        <p class="hint" style="margin:0">Verifier 判定为「脚本错误/用例幻觉」的失败，已由 LLM 据真实响应反推新预期并生成修订草稿。
        <b>草稿不会自动改用例</b>，请逐条核对「旧值 → 新值」，确认无误后点「通过并写回」；不认可则「驳回」。
        判定为「真实 Bug」的失败会自动写入缺陷库，不在此页展示。</p>
      </div>
      <div id="heal-body"></div>`;
    this.refresh();
  },

  switchTab(t) {
    this._tab = t;
    document.querySelectorAll('.tabs .tab').forEach(x => x.classList.toggle('active', x.dataset.t === t));
    this.refresh();
  },

  async refresh() {
    const el = document.getElementById('heal-body');
    el.innerHTML = '<div class="empty">加载中…</div>';
    try {
      const url = this._tab === 'draft' ? '/api/selfheal/revisions?status=draft' : '/api/selfheal/revisions';
      this._list = await App.api(url) || [];
      this.render();
    } catch (e) {
      el.innerHTML = `<div class="empty">${_hEsc(e.message)}</div>`;
    }
  },

  render() {
    const el = document.getElementById('heal-body');
    if (!this._list.length) {
      el.innerHTML = '<div class="card empty">暂无待复核修订。跑完一轮测试后，脚本错误类失败会自动在这里生成草稿。</div>';
      return;
    }
    const rows = this._list.map(r => {
      const before = (r.before || {}).expected;
      const after = (r.after || {}).expected;
      const stTag = { draft: '<span class="tag blue">待复核</span>',
                      approved: '<span class="tag green">已通过·已写回</span>',
                      rejected: '<span class="tag red">已驳回</span>' }[r.status] || r.status;
      const actions = r.status === 'draft'
        ? `<button class="btn primary small" onclick="HealPage.approve(${r.id})">通过并写回</button>
           <button class="btn ghost small" onclick="HealPage.reject(${r.id})">驳回</button>`
        : '<span class="muted">已处理</span>';
      return `<div class="card" style="margin-bottom:10px">
        <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px">
          <div><b>#${r.id}</b> <span class="tag purple">${_hEsc(r.case_type)}</span>
            <span class="tag gray">${_hEsc(r.kind)}</span> ${stTag}
            <span class="muted" style="margin-left:8px">用例 #${r.case_id} · ${_hTime(r.created_at)}</span></div>
          <div style="white-space:nowrap">${actions}</div>
        </div>
        <table style="width:100%;font-size:13px;border-collapse:collapse;margin-top:8px">
          <thead><tr style="text-align:left;color:#64748b"><th style="padding:6px 10px;width:90px">字段</th><th>旧值（当前预期）</th><th>建议新值（写回后）</th></tr></thead>
          <tbody>
            <tr style="border-top:1px solid #f1f5f9">
              <td style="padding:8px 10px">expected</td>
              <td style="padding:8px 10px;color:#c0392b;max-width:380px">${_hVal(before)}</td>
              <td style="padding:8px 10px;color:#16a34a;max-width:380px">${_hVal(after)}</td>
            </tr>
          </tbody></table>
        <div class="muted" style="font-size:12px;margin-top:6px">修订理由：${_hEsc(r.reason || '—')}</div>
      </div>`;
    }).join('');
    el.innerHTML = rows;
  },

  async approve(id) {
    if (!confirm('确认通过这条修订，并把「建议新值」写回用例预期？')) return;
    try {
      const r = await App.api('/api/selfheal/' + id + '/approve', { method: 'POST' });
      if (r.applied_to_case === false) alert('已标记通过，但未找到对应用例行，未写回用例预期（仅落 approved）。');
      this.refresh();
    } catch (e) { alert('操作失败：' + e.message); }
  },

  async reject(id) {
    if (!confirm('驳回这条修订？用例预期保持不变。')) return;
    try { await App.api('/api/selfheal/' + id + '/reject', { method: 'POST' }); this.refresh(); }
    catch (e) { alert('操作失败：' + e.message); }
  },
};

window.PAGES['heal'] = function (parts, el) { window.HealPage.load(el); };
