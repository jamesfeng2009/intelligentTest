/* UI 套件页：套件 CRUD + 多选用例排序 + 前置失败跳过 + 运行汇总证据 */
window.PAGES = window.PAGES || {};
window.PAGES['ui-suite'] = function (parts, el) {
  const S = (window._uiSuiteState = window._uiSuiteState || {
    projectId: 0, suites: [], cases: [], editing: null, draft: null,
  });
  const esc = (s) => String(s == null ? '' : s).replace(/[&<>"]/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));
  const $ = (sel, root) => (root || el).querySelector(sel);
  const $$ = (sel, root) => Array.from((root || el).querySelectorAll(sel, root));

  async function loadProjects() {
    const projects = await App.api('/api/projects');
    if (!S.projectId && projects[0]) S.projectId = projects[0].id;
    return projects;
  }
  async function loadAll() {
    S.suites = await App.api('/api/ui-suites?project_id=' + S.projectId);
    S.cases = await App.api('/api/ui-cases?project_id=' + S.projectId);
  }

  async function boot() {
    el.innerHTML = '<div class="empty">加载中…</div>';
    try {
      const projects = await loadProjects();
      await loadAll();
      render(projects);
    } catch (e) { el.innerHTML = '<div class="alert">加载失败：' + esc(e.message) + '</div>'; }
  }

  function render(projects) {
    const d = S.draft;
    el.innerHTML = `
      <div class="grid cols-2" style="grid-template-columns:280px 1fr;">
        <div class="card">
          <div class="form-row"><label>项目</label>
            <select id="us-project">${projects.map(p => `<option value="${p.id}" ${p.id === S.projectId ? 'selected' : ''}>${esc(p.name)}</option>`).join('')}</select></div>
          <button class="btn primary block" id="us-new">+ 新建套件</button>
          <h4 style="margin-top:14px">套件列表</h4>
          <div id="us-list">${S.suites.map(s => `<div class="link" data-id="${s.id}" style="padding:8px 6px;border-bottom:1px solid #f1f5f9">${esc(s.name)} <span class="muted">${(s.case_ids || []).length} 用例</span></div>`).join('') || '<div class="muted">暂无套件</div>'}</div>
        </div>
        <div id="us-editor">${d ? renderEditor(d) : '<div class="card empty">左侧选择套件，或点击「新建套件」</div>'}</div>
      </div>`;
    $('#us-project').onchange = async (e) => { S.projectId = +e.target.value; await loadAll(); render(projects); };
    $('#us-new').onclick = () => { S.draft = { id: null, project_id: S.projectId, name: '', description: '', case_ids: [], variables: {}, pre_fail_skip: true, engine: 'playwright' }; render(projects); };
    $$('#us-list .link').forEach(n => n.onclick = async () => {
      S.editing = +n.dataset.id;
      S.draft = await App.api('/api/ui-suites/' + S.editing);
      render(projects);
    });
    if (d) bindEditor(projects);
  }

  function renderEditor(d) {
    const chosen = d.case_ids || [];
    const chosenCases = chosen.map(id => S.cases.find(c => c.id === id)).filter(Boolean);
    const available = S.cases.filter(c => !chosen.includes(c.id));
    return `
      <div class="card">
        <div class="grid cols-2">
          <div class="form-row"><label>套件名称</label><input class="ipt" id="sd-name" value="${esc(d.name)}"></div>
          <div class="form-row"><label>引擎</label>
            <select id="sd-engine"><option value="playwright" ${d.engine === 'playwright' ? 'selected' : ''}>Playwright</option><option value="selenium" ${d.engine === 'selenium' ? 'selected' : ''}>Selenium</option></select></div>
        </div>
        <div class="form-row"><label>描述</label><input class="ipt" id="sd-desc" value="${esc(d.description || '')}"></div>
        <div class="form-row"><label><input type="checkbox" id="sd-skip" ${d.pre_fail_skip ? 'checked' : ''}> 前置用例失败则跳过后续</label></div>
        <div class="form-row"><label>套件变量（JSON）</label><textarea id="sd-vars" rows="2">${esc(JSON.stringify(d.variables || {}, null, 0))}</textarea></div>
        <div style="display:flex;gap:8px;margin-top:8px">
          <button class="btn primary small" id="sd-save">保存</button>
          <button class="btn ghost small" id="sd-run">▶ 运行套件</button>
        </div>
        <div id="sd-run-result"></div>
      </div>
      <div class="grid cols-2" style="gap:16px">
        <div class="card"><h4>已选用例（按顺序执行 ${chosenCases.length}）</h4>
          <div id="sd-chosen">${chosenCases.map((c, i) => `
            <div style="display:flex;gap:6px;align-items:center;padding:6px 0;border-bottom:1px solid #f1f5f9">
              <span class="mono muted">${i + 1}</span><span style="flex:1">${esc(c.name)}</span>
              <button class="btn ghost small sd-up" data-id="${c.id}">↑</button>
              <button class="btn ghost small sd-down" data-id="${c.id}">↓</button>
              <button class="btn ghost small sd-rm" data-id="${c.id}">移除</button>
            </div>`).join('') || '<div class="muted">未选用例</div>'}</div>
        </div>
        <div class="card"><h4>可选可用例</h4>
          <div id="sd-avail">${available.map(c => `<div style="display:flex;gap:6px;align-items:center;padding:6px 0;border-bottom:1px solid #f1f5f9">
              <span style="flex:1">${esc(c.name)}</span><button class="btn ghost small sd-add" data-id="${c.id}">加入</button></div>`).join('') || '<div class="muted">全部已加入</div>'}</div>
        </div>
      </div>`;
  }

  function collect() {
    const d = S.draft;
    d.name = $('#sd-name').value.trim();
    d.description = $('#sd-desc').value;
    d.engine = $('#sd-engine').value;
    d.pre_fail_skip = $('#sd-skip').checked;
    try { d.variables = JSON.parse($('#sd-vars').value || '{}'); } catch (e) { d.variables = {}; }
    return d;
  }

  function bindEditor(projects) {
    $('#sd-save').onclick = async () => {
      const d = collect();
      if (!d.name) { alert('请填写套件名称'); return; }
      const url = d.id ? '/api/ui-suites/' + d.id : '/api/ui-suites';
      const saved = await App.api(url, { method: d.id ? 'PUT' : 'POST', body: JSON.stringify(d) });
      S.draft = saved; S.editing = saved.id;
      await loadAll(); render(projects);
    };
    $('#sd-run').onclick = async () => {
      const d = collect();
      if (!d.id) { alert('请先保存套件'); return; }
      const box = $('#sd-run-result');
      box.innerHTML = '<div class="alert">套件运行中…（按序执行各用例，最长数分钟）</div>';
      try {
        const r = await App.api('/api/ui-suites/' + d.id + '/run', { method: 'POST' });
        box.innerHTML = renderResult(r);
      } catch (e) { box.innerHTML = '<div class="alert">运行失败：' + esc(e.message) + '</div>'; }
    };
    $$('#sd-avail .sd-add').forEach(b => b.onclick = () => { S.draft.case_ids.push(+b.dataset.id); collect(); renderEditorInto(projects); });
    $$('#sd-chosen .sd-rm').forEach(b => b.onclick = () => { S.draft.case_ids = S.draft.case_ids.filter(x => x !== +b.dataset.id); collect(); renderEditorInto(projects); });
    $$('#sd-chosen .sd-up').forEach(b => b.onclick = () => { const a = S.draft.case_ids; const i = a.indexOf(+b.dataset.id); if (i > 0) { [a[i-1], a[i]] = [a[i], a[i-1]]; } collect(); renderEditorInto(projects); });
    $$('#sd-chosen .sd-down').forEach(b => b.onclick = () => { const a = S.draft.case_ids; const i = a.indexOf(+b.dataset.id); if (i >= 0 && i < a.length - 1) { [a[i+1], a[i]] = [a[i], a[i+1]]; } collect(); renderEditorInto(projects); });
  }
  function renderEditorInto(projects) {
    $('#us-editor').innerHTML = renderEditor(S.draft);
    bindEditor(projects);
  }

  function renderResult(r) {
    if (r.degraded) return `<div class="alert">⚠ UI 执行服务不可达：${esc(r.error || '服务未启动')}</div>`;
    const cases = r.cases || [];
    const rows = cases.map(c => `
      <div style="border:1px solid #e5e7eb;border-left:4px solid ${c.status === 'success' ? '#10b981' : (c.status === 'skipped' ? '#94a3b8' : '#dc2626')};border-radius:8px;padding:8px 12px;margin:6px 0">
        <div style="display:flex;gap:10px;align-items:center">
          <span class="tag ${c.status === 'success' ? 'green' : (c.status === 'skipped' ? 'gray' : 'red')}">${c.status}</span>
          <b>${esc(c.name)}</b><span class="muted">${c.passed || 0}通过/${c.failed || 0}失败</span>
        </div>
        ${c.error ? `<div class="alert" style="margin:6px 0 0">${esc(c.error)}</div>` : ''}
        ${(c.steps || []).map(s => s.screenshot ? `<img src="${esc(s.screenshot)}" style="max-width:240px;border:1px solid #e5e7eb;border-radius:6px;margin:6px 6px 0 0">` : '').join('')}
      </div>`).join('');
    return `<div class="card" style="margin-top:12px"><b>运行 #${r.run_id}</b>：${r.passed} 通过 / ${r.failed} 失败
      <div style="margin-top:8px">${rows}</div></div>`;
  }

  boot();
};
