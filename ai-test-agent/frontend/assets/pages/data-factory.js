/* 数据工厂（P0-2）：左侧分类导航 + 函数卡片 + 试算表单 + 结果复制/插入引用 + 收藏 + 历史 */
window.PAGES = window.PAGES || {};

function _dfEsc(s) { return String(s == null ? '' : s).replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c])); }
function _dfTime(s) { return _dfEsc((s || '').replace('T', ' ').slice(0, 19)) || '—'; }

/* 解析签名 name(a, b=2, c='x') -> [{name, def}] */
function _dfParseSig(sig) {
  const m = /\((.*)\)\s*$/.exec(sig || '');
  if (!m || !m[1].trim()) return [];
  // 顶层逗号切分（参数内不含嵌套逗号）
  return m[1].split(',').map(part => {
    const p = part.trim();
    const eq = p.indexOf('=');
    if (eq < 0) return { name: p, def: null };
    return { name: p.slice(0, eq).trim(), def: p.slice(eq + 1).trim() };
  }).filter(x => x.name);
}

/* 把表单字符串按字面量转成 JS 值：数字/布尔/空串->空字符串（保留原样）/其余去引号当字符串 */
function _dfCoerce(v) {
  if (v === '') return '';
  if (v === 'true') return true;
  if (v === 'false') return false;
  if (v === 'null') return null;
  if (!isNaN(Number(v)) && v.trim() !== '') return Number(v);
  return v;
}

window.DataFactoryPage = {
  _cats: ['全部'],
  _funcs: [],
  _activeCat: '全部',
  _q: '',
  _favOnly: false,
  _current: null,       // 当前试算函数
  _result: '',

  async load(el) {
    el.innerHTML = `
      <div style="display:flex;gap:16px;align-items:center;margin-bottom:12px;flex-wrap:wrap">
        <input id="df-q" placeholder="搜索函数名 / 描述 / 签名" style="flex:1;min-width:200px;padding:8px 10px;border:1px solid #e2e8f0;border-radius:6px"
               oninput="DataFactory.onQ(this.value)">
        <label style="font-size:13px;color:#475569;cursor:pointer">
          <input type="checkbox" onchange="DataFactory.onFav(this.checked)"> 仅收藏
        </label>
        <button class="btn ghost" onclick="DataFactory.openCustom()">+ 自定义函数</button>
      </div>
      <div style="display:flex;gap:16px;align-items:flex-start">
        <div id="df-cats" style="width:150px;flex:none;display:flex;flex-direction:column;gap:4px"></div>
        <div style="flex:1;min-width:0">
          <div id="df-list"></div>
        </div>
        <div id="df-detail" style="width:380px;flex:none"></div>
      </div>
      <div id="df-modal"></div>`;
    await Promise.all([this.loadCats(), this.loadFuncs()]);
  },

  async loadCats() {
    try { this._cats = ['全部'].concat(await App.api('/api/data-factory/categories')); }
    catch (e) { this._cats = ['全部']; }
    this.renderCats();
  },

  renderCats() {
    const box = document.getElementById('df-cats');
    if (!box) return;
    box.innerHTML = this._cats.map(c =>
      `<div class="menu-item" style="cursor:pointer;padding:7px 10px;border-radius:6px;${c === this._activeCat ? 'background:#eef2ff;color:#4f46e5;font-weight:600' : 'color:#475569'}"
        onclick="DataFactory.selCat('${_dfEsc(c)}')">${_dfEsc(c)}</div>`).join('');
  },

  selCat(c) { this._activeCat = c; this.renderCats(); this.loadFuncs(); },
  onQ(v) { this._q = v; clearTimeout(this._t); this._t = setTimeout(() => this.loadFuncs(), 250); },
  onFav(f) { this._favOnly = f; this.loadFuncs(); },

  async loadFuncs() {
    const list = document.getElementById('df-list');
    list.innerHTML = '<div class="empty">加载中…</div>';
    try {
      const params = new URLSearchParams();
      if (this._activeCat !== '全部') params.set('category', this._activeCat);
      if (this._q) params.set('q', this._q);
      if (this._favOnly) params.set('favorite', 'true');
      this._funcs = await App.api('/api/data-factory/funcs?' + params.toString());
      if (!this._current && this._funcs.length) this._current = this._funcs[0];
      this.renderList();
      this.renderDetail();
    } catch (e) { list.innerHTML = `<div class="empty">${_dfEsc(e.message)}</div>`; }
  },

  renderList() {
    const box = document.getElementById('df-list');
    if (!box) return;
    if (!this._funcs.length) { box.innerHTML = '<div class="empty">暂无函数</div>'; return; }
    box.innerHTML = '<div style="display:grid;grid-template-columns:repeat(auto-fill,minmax(240px,1fr));gap:10px">' +
      this._funcs.map(f => `
      <div class="card" style="padding:12px;cursor:pointer;${this._current && this._current.id === f.id ? 'border:1px solid #4f46e5' : ''}"
           onclick="DataFactory.pick(${f.id})">
        <div style="display:flex;justify-content:space-between;align-items:center">
          <span class="mono" style="font-weight:600">${_dfEsc(f.name)}</span>
          <span onclick="event.stopPropagation();DataFactory.fav(${f.id}, ${f.favorite})"
                style="cursor:pointer;font-size:16px">${f.favorite ? '⭐' : '☆'}</span>
        </div>
        <div class="muted" style="font-size:12px;margin:4px 0">${_dfEsc(f.description)}</div>
        <div class="mono" style="font-size:11px;color:#64748b;word-break:break-all">${_dfEsc(f.signature)}</div>
      </div>`).join('') + '</div>';
  },

  pick(id) {
    this._current = this._funcs.find(f => f.id === id) || null;
    this._result = '';
    this.renderList(); this.renderDetail();
  },

  async fav(id, cur) {
    await App.api('/api/data-factory/favorite/' + id, { method: 'POST' });
    await this.loadFuncs();
  },

  renderDetail() {
    const box = document.getElementById('df-detail');
    if (!box) return;
    const f = this._current;
    if (!f) { box.innerHTML = ''; return; }
    const params = _dfParseSig(f.signature);
    const inputs = params.map((p, i) => `
      <div style="margin-bottom:8px">
        <label class="mono" style="font-size:12px;color:#475569">${_dfEsc(p.name)}</label>
        <input id="df-arg-${i}" value="${p.def != null ? _dfEsc(p.def) : ''}"
               style="width:100%;margin-top:3px;padding:6px 8px;border:1px solid #e2e8f0;border-radius:6px;font-size:13px">
      </div>`).join('') || '<div class="muted" style="font-size:12px">该函数无参数</div>';

    box.innerHTML = `
      <div class="card" style="position:sticky;top:12px">
        <h3 style="margin:0 0 4px" class="mono">${_dfEsc(f.name)}</h3>
        <span class="tag purple">${_dfEsc(f.category)}</span>
        <p class="muted" style="font-size:13px;margin:8px 0">${_dfEsc(f.description)}</p>
        <div class="mono" style="font-size:12px;color:#64748b;background:#f8fafc;padding:6px;border-radius:4px">例: ${_dfEsc(f.example)}</div>
        <div style="margin-top:12px">${inputs}</div>
        <div style="display:flex;gap:8px;margin-top:10px">
          <button class="btn primary" onclick="DataFactory.run()">试算</button>
          <button class="btn ghost" onclick="DataFactory.copyResult()">复制结果</button>
          <button class="btn ghost" onclick="DataFactory.insertRef()">插入引用</button>
        </div>
        <div id="df-result" style="margin-top:10px"></div>
      </div>
      <div class="card" style="margin-top:12px"><h3 style="margin:0 0 8px">历史记录</h3><div id="df-hist"></div></div>`;
    this.loadHistory();
  },

  collectArgs() {
    const f = this._current;
    const params = _dfParseSig(f.signature);
    return params.map((p, i) => {
      const el = document.getElementById('df-arg-' + i);
      return _dfCoerce(el ? el.value : '');
    });
  },

  async run() {
    const f = this._current;
    const out = document.getElementById('df-result');
    out.innerHTML = '<div class="muted">运行中…</div>';
    try {
      const r = await App.api('/api/data-factory/run', {
        method: 'POST', body: JSON.stringify({ func_name: f.name, args: this.collectArgs() }),
      });
      this._result = r.result;
      out.innerHTML = `<div class="muted" style="font-size:12px">结果</div>
        <div class="mono" style="background:#0f172a;color:#4ade80;padding:10px;border-radius:6px;word-break:break-all;white-space:pre-wrap">${_dfEsc(r.result)}</div>`;
      this.loadHistory();
    } catch (e) {
      out.innerHTML = `<div style="color:#dc2626;font-size:13px">${_dfEsc(e.message)}</div>`;
    }
  },

  copyResult() {
    navigator.clipboard && navigator.clipboard.writeText(this._result);
  },

  buildRef() {
    const f = this._current;
    const args = this.collectArgs().map(a => (typeof a === 'string' ? JSON.stringify(a) : String(a))).join(', ');
    return `\${${f.name}(${args})}`;
  },

  insertRef() {
    const ref = this.buildRef();
    navigator.clipboard && navigator.clipboard.writeText(ref);
    const out = document.getElementById('df-result');
    out.insertAdjacentHTML('beforeend',
      `<div class="mono" style="margin-top:6px;font-size:12px;color:#4f46e5">已复制引用：${_dfEsc(ref)}</div>`);
  },

  async loadHistory() {
    const box = document.getElementById('df-hist');
    if (!box) return;
    try {
      const rows = await App.api('/api/data-factory/history?limit=8');
      box.innerHTML = rows.length ? `<table style="width:100%;font-size:12px;border-collapse:collapse">
        ${rows.map(r => `<tr style="border-top:1px solid #f1f5f9">
          <td class="mono" style="padding:5px">${_dfEsc(r.func_name)}</td>
          <td class="muted" style="padding:5px;max-width:140px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${_dfEsc(String(r.result))}</td>
          <td class="muted" style="padding:5px">${_dfTime(r.created_at)}</td></tr>`).join('')}</table>`
        : '<div class="empty">暂无历史</div>';
    } catch (e) { box.innerHTML = `<div class="empty">${_dfEsc(e.message)}</div>`; }
  },

  openCustom() {
    const modal = document.getElementById('df-modal');
    modal.innerHTML = `<div style="position:fixed;inset:0;background:rgba(0,0,0,.4);z-index:99;display:flex;align-items:center;justify-content:center"
      onclick="if(event.target===this)this.innerHTML=''">
      <div class="card" style="width:460px;max-width:92vw">
        <h3 style="margin-top:0">登记自定义函数</h3>
        <div style="margin-bottom:8px"><label class="muted" style="font-size:12px">函数名（标识符）</label>
          <input id="dc-name" style="width:100%;padding:6px 8px;border:1px solid #e2e8f0;border-radius:6px" placeholder="greet"></div>
        <div style="margin-bottom:8px"><label class="muted" style="font-size:12px">形参（逗号分隔）</label>
          <input id="dc-params" style="width:100%;padding:6px 8px;border:1px solid #e2e8f0;border-radius:6px" placeholder="name, n"></div>
        <div style="margin-bottom:8px"><label class="muted" style="font-size:12px">表达式（AST 白名单，如 name + ' hi ' + n）</label>
          <textarea id="dc-expr" rows="3" style="width:100%;padding:6px 8px;border:1px solid #e2e8f0;border-radius:6px;font-family:monospace"></textarea></div>
        <div id="dc-err" style="color:#dc2626;font-size:12px"></div>
        <div style="text-align:right;margin-top:8px">
          <button class="btn ghost" onclick="document.getElementById('df-modal').innerHTML=''">取消</button>
          <button class="btn primary" onclick="DataFactory.saveCustom()">保存</button>
        </div>
      </div></div>`;
  },

  async saveCustom() {
    const body = {
      name: document.getElementById('dc-name').value.trim(),
      params: document.getElementById('dc-params').value.split(',').map(s => s.trim()).filter(Boolean),
      expr: document.getElementById('dc-expr').value.trim(),
      description: '自定义函数',
    };
    try {
      await App.api('/api/data-factory/custom', { method: 'POST', body: JSON.stringify(body) });
      document.getElementById('df-modal').innerHTML = '';
      await this.loadCats(); await this.loadFuncs();
    } catch (e) {
      document.getElementById('dc-err').textContent = e.message;
    }
  },
};

window.PAGES['data-factory'] = function (parts, el) { window.DataFactoryPage.load(el); };
