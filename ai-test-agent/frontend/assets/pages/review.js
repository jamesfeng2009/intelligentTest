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
      <div class="card" style="margin-top:14px"><h4 style="margin:0 0 8px">待确认断言队列</h4><div id="rv-list" class="empty">加载中…</div></div>
      <div class="card" style="margin-top:14px">
        <h4 style="margin:0 0 8px">多人评审：用例评论 / 回复（P2-3）</h4>
        <div style="display:flex;gap:8px;flex-wrap:wrap">
          <input id="rc-case" class="ipt" style="width:110px" placeholder="用例ID" type="number">
          <select id="rc-type" class="ipt" style="width:150px">
            <option value="functional">功能用例（旧）</option>
            <option value="api_case">API 资产（新）</option>
            <option value="ui_case">UI 资产（新）</option>
            <option value="api">API 用例（旧）</option>
            <option value="ui">UI 用例（旧）</option>
          </select>
          <select id="rc-tpl" class="ipt" style="width:160px">
            <option value="">不使用模板</option>
            <option value="functional">功能用例评审模板</option>
            <option value="ui">UI 用例评审模板</option>
            <option value="api">API 用例评审模板</option>
          </select>
          <button class="btn ghost small" onclick="ReviewComments.load()">拉取评论</button>
        </div>
        <textarea id="rc-content" class="ipt" rows="2" style="margin-top:8px" placeholder="评审意见（选模板时可留空，自动生成检查项）"></textarea>
        <div style="margin-top:6px"><button class="btn primary small" onclick="ReviewComments.post()">发表评论</button>
        <span id="rc-msg" class="login-msg" style="margin-left:8px"></span></div>
        <div id="rc-list" class="empty" style="margin-top:10px">输入用例 ID 后点「拉取评论」</div>
      </div>`;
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

/* P2-3 多人评审评论：发表 / 回复（parent_id 层级，无实时 IM） */
window.ReviewComments = {
  _curCase: 0, _curType: 'functional',

  _inputs() {
    this._curCase = parseInt(document.getElementById('rc-case').value) || 0;
    this._curType = document.getElementById('rc-type').value;
  },

  async post(parentId) {
    this._inputs();
    if (!this._curCase) { this._m('请先填用例 ID'); return; }
    const body = {
      case_id: this._curCase, case_type: this._curType,
      content: document.getElementById('rc-content').value,
      template_type: document.getElementById('rc-tpl').value,
    };
    if (parentId) body.parent_id = parentId;
    try {
      await App.api('/api/review-comments', { method: 'POST', body: JSON.stringify(body) });
      document.getElementById('rc-content').value = '';
      this.load();
    } catch (e) { this._m('发表失败：' + e.message); }
  },

  async load() {
    this._inputs();
    const box = document.getElementById('rc-list');
    if (!this._curCase) { box.className = 'empty'; box.textContent = '请先填用例 ID'; return; }
    try {
      const r = await App.api(`/api/review-comments?case_id=${this._curCase}&case_type=${this._curType}`);
      if (!r.count) { box.className = 'empty'; box.textContent = '暂无评论，发表第一条吧'; return; }
      const render = (c, depth) => `
        <div style="border-left:2px solid #e5e7eb;padding:6px 10px;margin:4px 0 4px ${depth * 18}px;background:${depth ? '#f8fafc' : '#fff'}">
          <div style="display:flex;justify-content:space-between">
            <b>${_e(c.author)}</b>
            <span class="muted" style="font-size:11px">${(c.created_at||'').slice(5,16)}${c.template_type ? ' · 模板:'+_e(c.template_type) : ''}</span>
          </div>
          <div style="white-space:pre-wrap;font-size:13px;margin:4px 0">${_e(c.content)}</div>
          <a class="link" href="javascript:void(0)" onclick="ReviewComments.reply(${c.id})">回复</a>
        </div>` + (c.replies || []).map(x => render(x, depth + 1)).join('');
      box.className = '';
      box.innerHTML = (r.tree || []).map(c => render(c, 0)).join('');
    } catch (e) { box.className = 'empty'; box.textContent = '加载失败：' + e.message; }
  },

  reply(parentId) {
    const text = prompt('回复评论：');
    if (text == null) return;
    document.getElementById('rc-content').value = text;
    this.post(parentId);
  },

  _m(t) { const el = document.getElementById('rc-msg'); if (el) el.textContent = t; },
};

window.PAGES['review'] = function (parts, el) { window.ReviewPage.load(el); };
