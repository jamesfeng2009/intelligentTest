/* B3 置信人工审核：只列待确认（低置信/无出处）断言，高置信已自动激活 */
window.PAGES = window.PAGES || {};

function _e(s) { return String(s == null ? '' : s).replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c])); }

window.ReviewPage = {
  _items: [],

  async load(el) {
    el.innerHTML = `
      <div class="card">
        <h3 style="margin:0 0 8px">置信人工审核（B3）</h3>
        <p class="hint" style="margin-bottom:10px">生成时模型对每条断言标注 confidence 与 source_ref。低置信（&lt;0.6）或无出处断言自动进入此队列；高置信断言直接激活，不在此列出。</p>
        <div style="display:flex;gap:10px"><button class="btn primary" onclick="ReviewPage.loadList()">刷新待审核</button></div>
        <div id="rv-msg" class="login-msg" style="margin-top:8px"></div>
      </div>
      <div class="card" style="margin-top:14px"><h4 style="margin:0 0 8px">待确认断言队列</h4><div id="rv-list" class="empty">加载中…</div></div>`;
    this.loadList();
  },

  async loadList() {
    try { this._items = await App.api('/api/reviews/assertions'); }
    catch (e) { this._items = []; }
    const box = document.getElementById('rv-list');
    if (!this._items.length) { box.className = 'empty'; box.textContent = '暂无待确认项，所有断言均高置信已激活 ✅'; return; }
    box.className = '';
    box.innerHTML = this._items.map(it => `
      <div style="border-top:1px solid #f1f5f9;padding:10px">
        <div style="display:flex;justify-content:space-between;align-items:center">
          <span class="mono">${it.case_type}#${it.case_id} · ${_e(it.assertion_ref)}</span>
          <span><span class="tag amber">${(it.confidence*100).toFixed(0)}%</span></span>
        </div>
        <div class="muted" style="font-size:12px;margin-top:4px">原因：${_e(it.reason)} · 出处：${_e(it.source_ref) || '无'}</div>
        <div style="margin-top:6px">
          <button class="btn small" onclick="ReviewPage.resolve(${it.id},'approve')">采纳</button>
          <button class="btn ghost small" onclick="ReviewPage.resolve(${it.id},'reject')">驳回</button>
        </div>
      </div>`).join('');
  },

  async resolve(id, decision) {
    try {
      await App.api(`/api/reviews/assertions/${id}/resolve`, { method: 'POST', body: JSON.stringify({ decision, note: '人工' }) });
      this.loadList();
    } catch (e) { document.getElementById('rv-msg').textContent = e.message; }
  },
};

window.PAGES['review'] = function (parts, el) { window.ReviewPage.load(el); };
