/* Hermes 对话引擎（四期 A2）：流式气泡 + 工具卡片实时 + 中断 + 写工具确认卡片 + MCP 管理 */
window.PAGES = window.PAGES || {};

function _cEsc(s) { return String(s == null ? '' : s).replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c])); }

window.ChatPage = {
  ws: null,
  sessionId: 0,
  projectId: null,
  busy: false,
  toolCards: {},

  async load(parts, content) {
    let projects = [];
    try { projects = await App.api('/api/projects'); } catch (e) {}
    const projOpts = projects.map(p => `<option value="${p.id}">${_cEsc(p.name)}</option>`).join('');
    content.innerHTML = `
      <div class="chat-layout">
        <div class="chat-side">
          <div style="display:flex;gap:6px;margin-bottom:8px">
            <select id="ch-proj" class="ipt" style="flex:1"><option value="">无项目</option>${projOpts}</select>
            <button class="btn ghost small" onclick="ChatPage.newSession()">新会话</button>
          </div>
          <div id="ch-sessions" class="chat-sessions"></div>
          <div class="chat-mcp" style="margin-top:10px">
            <div style="font-weight:600;margin:6px 0">MCP 服务</div>
            <button class="btn ghost small block" onclick="ChatPage.mcpPanel()">管理 MCP</button>
          </div>
        </div>
        <div class="chat-main">
          <div id="ch-log" class="chat-log"></div>
          <div id="ch-toolbar" style="display:flex;gap:8px;margin-top:8px">
            <input id="ch-input" class="ipt" placeholder="问我：查项目 / 拉用例 / 检索PRD并评审 / 跑套件…" />
            <button id="ch-send" class="btn primary" onclick="ChatPage.send()">发送</button>
            <button id="ch-stop" class="btn ghost" style="display:none" onclick="ChatPage.interrupt()">中断</button>
          </div>
        </div>
      </div>`;
    document.getElementById('ch-proj').onchange = e => { this.projectId = e.target.value ? Number(e.target.value) : null; };
    document.getElementById('ch-input').onkeydown = e => { if (e.key === 'Enter') this.send(); };
    await this.loadSessions();
    this.connectWs();
  },

  async loadSessions() {
    const box = document.getElementById('ch-sessions');
    if (!box) return;
    let list = [];
    try { list = await App.api('/api/chat/sessions'); } catch (e) {}
    box.innerHTML = list.map(s =>
      `<div class="chat-session-item ${s.id === this.sessionId ? 'active' : ''}" onclick="ChatPage.openSession(${s.id})">
        ${_cEsc(s.title || '未命名')}</div>`).join('')
      || '<div class="empty" style="color:#999">暂无会话</div>';
  },

  async newSession() {
    try {
      const s = await App.api('/api/chat/sessions', { method: 'POST', body: JSON.stringify({ project_id: this.projectId, title: '新会话' }) });
      this.sessionId = s.id;
      await this.loadSessions();
      this.clearLog();
      this.connectWs();
    } catch (e) { alert(e.message); }
  },

  async openSession(id) {
    this.sessionId = id;
    this.clearLog();
    try {
      const s = await App.api('/api/chat/sessions/' + id);
      (s.messages || []).forEach(m => this.addBubble(m.role === 'user' ? 'user' : 'bot', m.content));
    } catch (e) {}
    await this.loadSessions();
    this.connectWs();
  },

  clearLog() { const log = document.getElementById('ch-log'); if (log) log.innerHTML = ''; },

  addBubble(role, text) {
    const log = document.getElementById('ch-log');
    const div = document.createElement('div');
    div.className = 'bubble ' + (role === 'user' ? 'me' : 'them');
    div.innerHTML = _cEsc(text);
    log.appendChild(div);
    log.scrollTop = log.scrollHeight;
    return div;
  },

  connectWs() {
    if (this.ws) { try { this.ws.close(); } catch (e) {} this.ws = null; }
    const proto = location.protocol === 'https:' ? 'wss' : 'ws';
    const url = `${proto}://${location.host}/api/chat/ws?token=${encodeURIComponent(App.token)}&session_id=${this.sessionId || 0}&project_id=${this.projectId ?? ''}`;
    const ws = new WebSocket(url);
    this.ws = ws;
    ws.onmessage = ev => this.onEvent(JSON.parse(ev.data));
    ws.onclose = () => { this.busy = false; this.toggleBusy(); };
  },

  onEvent(ev) {
    const log = document.getElementById('ch-log');
    if (ev.type === 'thinking') { this.addBubble('them', '…思考中'); }
    else if (ev.type === 'text_delta') {
      // 流式增量：追加到最后一个 them 气泡；done 时收尾
      let last = log.lastElementChild;
      if (!last || !last.classList.contains('them') || last.dataset.stream !== '1') {
        last = this.addBubble('them', ''); last.dataset.stream = '1';
      }
      last.innerHTML += _cEsc(ev.text || '');
      log.scrollTop = log.scrollHeight;
      if (ev.done) delete last.dataset.stream;
    }
    else if (ev.type === 'tool_call') {
      const id = 'tc_' + Date.now() + '_' + Object.keys(this.toolCards).length;
      this.toolCards[id] = ev.name;
      const div = document.createElement('div');
      div.className = 'tool-card';
      div.id = id;
      div.innerHTML = `<div class="tool-head">🔧 ${_cEsc(ev.name)} <span class="tool-args">${_cEsc(JSON.stringify(ev.args || {}))}</span></div><div class="tool-body">执行中…</div>`;
      log.appendChild(div); log.scrollTop = log.scrollHeight;
    }
    else if (ev.type === 'tool_result') {
      const cards = [...document.querySelectorAll('.tool-card')];
      const card = cards[cards.length - 1];
      if (card) {
        const err = ev.result && ev.result.error;
        card.querySelector('.tool-body').innerHTML =
          `<span class="tag ${err ? 'red' : 'green'}">${err ? '错误' : '完成'}</span> ${ev.latency_ms}ms<br><pre>${_cEsc(JSON.stringify(ev.result, null, 1).slice(0, 600))}</pre>`;
      }
    }
    else if (ev.type === 'confirm') {
      const div = document.createElement('div');
      div.className = 'tool-card confirm';
      div.innerHTML = `<div class="tool-head">⚠️ 待确认：${_cEsc(ev.tool)}（${_cEsc(ev.point)}）</div>
        <div class="tool-body"><pre>${_cEsc(JSON.stringify(ev.args || null, null, 1))}</pre>
        <button class="btn primary small" onclick="ChatPage.approve(${ev.pending_id}, this)">批准执行</button>
        <button class="btn ghost small" onclick="ChatPage.reject(${ev.pending_id}, this)">拒绝</button></div>`;
      log.appendChild(div); log.scrollTop = log.scrollHeight;
    }
    else if (ev.type === 'done') { this.busy = false; this.toggleBusy(); }
    else if (ev.type === 'interrupted') { this.addBubble('them', '（已中断）'); this.busy = false; this.toggleBusy(); }
    else if (ev.type === 'error') { this.addBubble('them', '⚠️ ' + (ev.message || '')); this.busy = false; this.toggleBusy(); }
  },

  async send() {
    const input = document.getElementById('ch-input');
    const text = input.value.trim();
    if (!text || this.busy) return;
    if (!this.sessionId) { try { await this.newSession(); } catch (e) {} }
    input.value = '';
    this.addBubble('user', text);
    this.busy = true; this.toggleBusy();
    if (!this.ws || this.ws.readyState !== 1) this.connectWs();
    this.ws.send(JSON.stringify({ type: 'user_message', content: text, project_id: this.projectId }));
  },

  interrupt() { if (this.ws && this.ws.readyState === 1) this.ws.send(JSON.stringify({ type: 'interrupt' })); },

  toggleBusy() {
    const s = document.getElementById('ch-stop'); const b = document.getElementById('ch-send');
    if (s) s.style.display = this.busy ? '' : 'none';
    if (b) b.disabled = this.busy;
  },

  async approve(id, btn) {
    try {
      const r = await App.api(`/api/chat/pending-actions/${id}/approve`, { method: 'POST' });
      btn.closest('.tool-body').innerHTML = `<span class="tag green">已执行</span><pre>${_cEsc(JSON.stringify(r.result, null, 1).slice(0, 500))}</pre>`;
    } catch (e) { alert(e.message); }
  },
  async reject(id, btn) {
    try {
      await App.api(`/api/chat/pending-actions/${id}/reject`, { method: 'POST' });
      btn.closest('.tool-body').innerHTML = '<span class="tag blue">已拒绝</span>';
    } catch (e) { alert(e.message); }
  },

  async mcpPanel() {
    let list = [];
    try { list = await App.api('/api/mcp/servers'); } catch (e) {}
    const html = `
      <h3>MCP 服务管理</h3>
      <div id="mcp-list">${list.map(s => `<div class="card" style="margin:6px 0">
        ${_cEsc(s.name)} <span class="tag blue">${_cEsc(s.transport)}</span> ${_cEsc(s.endpoint)}
        <button class="btn ghost small" onclick="ChatPage.delMcp(${s.id})">删除</button></div>`).join('') || '<div class="empty">暂无</div>'}</div>
      <div class="form-row"><label>名称</label><input id="m-name" class="ipt" placeholder="filesystem"></div>
      <div class="form-row"><label>协议</label>
        <select id="m-trans" class="ipt"><option value="stdio">stdio</option><option value="sse">sse</option><option value="http">http</option></select></div>
      <div class="form-row"><label>endpoint(sse/http)</label><input id="m-ep" class="ipt" placeholder="http://..."></div>
      <div class="form-row"><label>config(stdio: {"command":"...","args":[]})</label><input id="m-cfg" class="ipt"></div>
      <button class="btn primary" onclick="ChatPage.saveMcp()">测试连接并保存（热挂载）</button>`;
    const log = document.getElementById('ch-log');
    const div = document.createElement('div'); div.className = 'tool-card'; div.innerHTML = html;
    log.appendChild(div);
  },
  async saveMcp() {
    const body = {
      name: document.getElementById('m-name').value.trim(),
      transport: document.getElementById('m-trans').value,
      endpoint: document.getElementById('m-ep').value.trim(),
      config: (() => { try { return JSON.parse(document.getElementById('m-cfg').value || '{}'); } catch (e) { return {}; } })(),
    };
    try {
      const r = await App.api('/api/mcp/servers', { method: 'POST', body: JSON.stringify(body) });
      alert('已保存并热挂载：' + JSON.stringify(r.probe));
      this.mcpPanel();
    } catch (e) { alert(e.message); }
  },
  async delMcp(id) {
    try { await App.api('/api/mcp/servers/' + id, { method: 'DELETE' }); this.mcpPanel(); } catch (e) { alert(e.message); }
  },
};
