/* P2-1 APP 自动化（Airtest 路线，框架版桩）：设备池 + 用例列表 + 执行结果 */
'use strict';
window.PAGES = window.PAGES || {};

const __aa = async (path, opts = {}) => {
  const headers = { 'Content-Type': 'application/json' };
  const tok = localStorage.getItem('at_token') || '';
  if (tok) headers['Authorization'] = 'Bearer ' + tok;
  const r = await fetch('/api/app' + path, { ...opts, headers });
  if (r.status === 204) return null;
  const t = await r.text();
  if (!r.ok) { let m = t; try { m = JSON.parse(t).detail || t; } catch (e) {} throw new Error(m); }
  return t ? JSON.parse(t) : null;
};
const __aaEsc = s => String(s == null ? '' : s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));

window.PAGES['app-auto'] = function (parts, el) {
  const state = { devices: [], cases: [], projects: [], lastRun: null };

  async function load() {
    const hdr = () => { const h = { 'Content-Type': 'application/json' };
      const tok = localStorage.getItem('at_token') || '';
      if (tok) h['Authorization'] = 'Bearer ' + tok; return h; };
    const projResp = await fetch('/api/projects', { headers: hdr() }).then(r => r.ok ? r.json() : []).catch(() => []);
    const [devices, cases] = await Promise.all([__aa('/devices'), __aa('/cases?project_id=1')]);
    state.devices = devices || [];
    state.cases = cases || [];
    state.projects = projResp && projResp.length ? projResp : [{ id: 1, name: '默认项目' }];
    render();
  }

  function banner() {
    return `<div style="border:1px solid #f59e0b;background:#fffbeb;color:#92400e;
        border-radius:8px;padding:10px 14px;margin-bottom:14px;font-size:13px">
      <b>框架版 · 待接入真机（Airtest 桩）</b><br>
      当前驱动为模拟桩：设备动作会落结构化证据但不操作真实手机。接入
      <span class="mono">airtest/pocoui + adb</span> 后无需改前端与用例协议。
    </div>`;
  }

  function render() {
    const devRows = (state.devices || []).map(d => `<tr>
      <td class="mono">${__aaEsc(d.serial)}</td>
      <td>${__aaEsc(d.name || '—')}</td>
      <td><span class="tag purple">${__aaEsc(d.platform)}</span></td>
      <td><span class="tag ${d.status==='busy'?'amber':d.status==='offline'?'red':'green'}">${__aaEsc(d.status)}</span></td>
      <td class="muted">${__aaEsc((d.last_heartbeat_at||'').slice(0,19))}</td>
      <td><a class="link" href="javascript:void(0)" onclick="__aaHb('${__aaEsc(d.serial)}')">心跳</a></td>
    </tr>`).join('') || '<tr><td colspan="6" class="empty">暂无设备（点下方注册一台桩设备）</td></tr>';

    const caseRows = (state.cases || []).map(c => `<tr>
      <td>#${c.id}</td>
      <td>${__aaEsc(c.name)}</td>
      <td><span class="tag gray">${(c.steps||[]).length} 步</span></td>
      <td class="muted">${__aaEsc((c.updated_at||'').slice(0,16))}</td>
      <td><button class="btn primary small" onclick="__aaRun(${c.id})">运行（桩）</button></td>
    </tr>`).join('') || '<tr><td colspan="5" class="empty">暂无 App 用例</td></tr>';

    const run = state.lastRun;
    let runBox = '';
    if (run) {
      const stTag = run.status === 'simulated'
        ? '<span class="tag amber">simulated（桩）</span>'
        : `<span class="tag ${run.status==='passed'?'green':'red'}">${__aaEsc(run.status)}</span>`;
      const steps = (run.steps || []).map(s => `<div class="tl-item ${s.status==='failed'?'err':''}">
        <div class="tl-agent">步骤 ${s.seq} · ${__aaEsc(s.action)}</div>
        <div class="tl-step">${__aaEsc(JSON.stringify(s.target||{}))}</div>
        <div class="tl-detail">${__aaEsc(s.status)} · ${s.duration_ms}ms${s.note?' · '+__aaEsc(s.note):''}</div>
      </div>`).join('');
      runBox = `<div class="card" style="margin-top:14px"><h3>最近运行 #${run.run_id} ${stTag}</h3>
        <div class="muted" style="margin-bottom:8px">驱动模式：${__aaEsc(run.driver_mode)} · 设备：${__aaEsc((run.evidence&&run.evidence.serial)||'—')} · 通过 ${run.passed}/${run.total_steps} · ${run.duration_ms}ms</div>
        <div class="timeline">${steps || '<div class="muted">无步骤</div>'}</div></div>`;
    }

    el.innerHTML = banner() + `
      <div style="display:flex;gap:14px;flex-wrap:wrap">
        <div class="card" style="flex:1;min-width:420px"><h3>设备池</h3>
          <div style="display:flex;gap:8px;flex-wrap:wrap;margin-bottom:10px">
            <input id="dv-serial" class="ipt" style="width:150px" placeholder="serial，如 emulator-5554">
            <input id="dv-name" class="ipt" style="flex:1;min-width:120px" placeholder="设备名（可空）">
            <select id="dv-platform" class="ipt" style="width:110px">
              <option>Android</option><option>iOS</option></select>
            <button class="btn primary" onclick="__aaReg()">注册设备</button>
          </div>
          <table><thead><tr><th>Serial</th><th>名称</th><th>平台</th><th>状态</th><th>最近心跳</th><th></th></tr></thead>
          <tbody>${devRows}</tbody></table>
        </div>
        <div class="card" style="flex:1;min-width:420px"><h3>App 用例</h3>
          <div style="display:flex;gap:8px;flex-wrap:wrap;margin-bottom:10px">
            <input id="ac-name" class="ipt" style="flex:1;min-width:140px" placeholder="用例名，如 登录冒烟">
            <input id="ac-steps" class="ipt" style="flex:2;min-width:200px" placeholder='步骤 JSON，如 [{"action":"click","target":{"text":"登录"}}]'>
            <button class="btn primary" onclick="__aaNewCase()">新建</button>
          </div>
          <table><thead><tr><th>ID</th><th>名称</th><th>步骤</th><th>更新时间</th><th>操作</th></tr></thead>
          <tbody>${caseRows}</tbody></table>
          <div class="hint" style="margin-top:8px">步骤协议：click / input / assert_exists / swipe / screenshot，target 见 docs/app自动化接入.md。</div>
        </div>
      </div>
      ${runBox}`;
  }

  window.__aaReg = async () => {
    try {
      await __aa('/devices', { method: 'POST', body: JSON.stringify({
        serial: document.getElementById('dv-serial').value.trim(),
        name: document.getElementById('dv-name').value.trim(),
        platform: document.getElementById('dv-platform').value,
      }) });
      await load();
    } catch (e) { alert('注册失败：' + e.message); }
  };
  window.__aaHb = async (serial) => { await __aa('/devices/' + encodeURIComponent(serial) + '/heartbeat', { method: 'POST', body: '{}' }); await load(); };
  window.__aaNewCase = async () => {
    const name = document.getElementById('ac-name').value.trim();
    let steps = [];
    const raw = document.getElementById('ac-steps').value.trim();
    if (!name) return alert('请填用例名');
    if (raw) { try { steps = JSON.parse(raw); } catch (e) { return alert('步骤 JSON 解析失败：' + e.message); } }
    try {
      await __aa('/cases', { method: 'POST', body: JSON.stringify({ project_id: 1, name, steps }) });
      await load();
    } catch (e) { alert('新建失败：' + e.message); }
  };
  window.__aaRun = async (id) => {
    try {
      state.lastRun = await __aa('/cases/' + id + '/run', { method: 'POST', body: '{}' });
      render();
    } catch (e) { alert('运行失败：' + e.message); }
  };

  load().catch(e => { el.innerHTML = `<div class="alert">${__aaEsc(e.message)}</div>`; });
};
