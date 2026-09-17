/* 探索调试台（Shard P2 · Midscene 对话式）：说一句 → 跑一步 → 回截图，可逐步回放 */
window.PAGES = window.PAGES || {};

function _xEsc(s) { return String(s == null ? '' : s).replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c])); }

window.ExplorerPage = {
  _history: [],   // [{instruction, steps, result}]
  _running: false,

  async load(el) {
    el.innerHTML = `
      <div class="card">
        <h3 style="margin:0 0 6px">对话式探索调试台</h3>
        <p class="hint" style="margin-bottom:12px">用一句话描述你想在页面上做什么，后端自动翻译成最小 UI 步骤并执行一步，返回实时截图与日志（“说一句跑一步回截图”）。</p>
        <div class="form-row"><label>被测站点 base_url</label>
          <input id="ex-url" class="ipt" placeholder="https://example.com"></div>
        <div class="form-row"><label>一句话指令</label>
          <input id="ex-instr" class="ipt" placeholder="例如：点击“登录”按钮 / 在用户名输入 admin / 断言页面显示欢迎"></div>
        <div style="display:flex;gap:10px">
          <button class="btn primary" id="ex-run" style="flex:1" onclick="ExplorerPage.run()">执行一步</button>
          <button class="btn ghost" onclick="ExplorerPage.clearHistory()">清空历史</button>
        </div>
        <div id="ex-msg" class="login-msg"></div>
      </div>

      <div style="display:grid;grid-template-columns:1.4fr 1fr;gap:14px;margin-top:14px">
        <div class="card">
          <h4 style="margin:0 0 8px">实时画面</h4>
          <div id="ex-shot" class="empty">执行后这里显示当前步截图</div>
          <h4 style="margin:12px 0 6px">执行日志</h4>
          <pre id="ex-logs" class="muted mono" style="white-space:pre-wrap;max-height:260px;overflow:auto;background:#f8fafc;padding:10px;border-radius:8px;font-size:12px">—</pre>
        </div>
        <div class="card">
          <h4 style="margin:0 0 8px">历史步骤（点击回放）</h4>
          <div id="ex-hist" class="empty">暂无历史</div>
        </div>
      </div>`;
  },

  async run() {
    if (this._running) return;
    const url = document.getElementById('ex-url').value.trim();
    const instr = document.getElementById('ex-instr').value.trim();
    const msg = document.getElementById('ex-msg');
    if (!instr) { msg.textContent = '请输入一句话指令'; return; }
    this._running = true;
    document.getElementById('ex-run').disabled = true;
    msg.textContent = '执行中…';
    try {
      const res = await App.api('/api/explorer/run', {
        method: 'POST',
        body: JSON.stringify({ base_url: url, instruction: instr }),
      });
      this._history.unshift({ instruction: instr, base_url: url, result: res });
      this.renderResult(res);
      this.renderHistory();
      msg.textContent = res.degraded
        ? '⚠ UI 执行服务不可达，已降级（仅展示翻译后的步骤）'
        : (res.ok ? '✅ 执行成功' : '❌ 该步未通过，见截图/日志');
    } catch (e) {
      msg.textContent = e.message;
    } finally {
      this._running = false;
      document.getElementById('ex-run').disabled = false;
    }
  },

  renderResult(res) {
    const shot = document.getElementById('ex-shot');
    if (res.screenshot) {
      shot.innerHTML = `<img src="${_xEsc(res.screenshot)}" alt="screenshot" style="width:100%;border:1px solid #e2e8f0;border-radius:8px">`;
    } else if (res.degraded) {
      shot.innerHTML = `<div class="empty">服务降级，无截图。翻译出的步骤：<pre class="mono" style="text-align:left">${_xEsc(JSON.stringify(res.translated_steps || res.steps, null, 2))}</pre></div>`;
    } else {
      shot.innerHTML = `<div class="empty">本步无截图</div>`;
    }
    const logs = (res.logs || []).join('\n') || res.error || '—';
    document.getElementById('ex-logs').textContent = logs;
  },

  renderHistory() {
    const el = document.getElementById('ex-hist');
    if (!this._history.length) { el.className = 'empty'; el.textContent = '暂无历史'; return; }
    el.className = '';
    el.innerHTML = this._history.map((h, i) => {
      const r = h.result || {};
      const tag = r.degraded ? '<span class="tag gray">降级</span>'
        : (r.ok ? '<span class="tag green">通过</span>' : '<span class="tag red">失败</span>');
      return `<div style="border-top:1px solid #f1f5f9;padding:8px;cursor:pointer" onclick="ExplorerPage.replay(${i})">
        <div style="display:flex;justify-content:space-between;align-items:center">
          <span class="mono" style="font-size:13px">${_xEsc(h.instruction)}</span>${tag}
        </div>
        <div class="muted" style="font-size:12px">${_xEsc(r.status || '')}</div>
      </div>`;
    }).join('');
  },

  replay(i) {
    const h = this._history[i];
    if (!h) return;
    document.getElementById('ex-instr').value = h.instruction;
    if (h.base_url) document.getElementById('ex-url').value = h.base_url;
    this.renderResult(h.result || {});
  },

  clearHistory() {
    this._history = [];
    this.renderHistory();
    document.getElementById('ex-shot').innerHTML = '<div class="empty">执行后这里显示当前步截图</div>';
    document.getElementById('ex-logs').textContent = '—';
  },
};

window.PAGES['explorer'] = function (parts, el) { window.ExplorerPage.load(el); };
