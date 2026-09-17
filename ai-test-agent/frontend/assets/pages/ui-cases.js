/* UI 用例编排页：左侧案例列表 + 右侧可视化步骤编辑器 + 录制三步向导 + 运行证据 */
window.PAGES = window.PAGES || {};
window.PAGES['ui-cases'] = function (parts, el) {
  const S = (window._uiCasesState = window._uiCasesState || {
    projectId: 0, cases: [], elements: [], editing: null, draft: null, wizardStep: 1, wizardUrl: '',
  });

  const ACTIONS = [
    ['goto', '打开页面'], ['click', '点击'], ['input', '输入'], ['clear', '清空'],
    ['select', '下拉选择'], ['check', '勾选'], ['uncheck', '取消勾选'], ['hover', '悬停'],
    ['scroll', '滚动'], ['keypress', '按键'], ['dragdrop', '拖拽'], ['wait', '等待'],
  ];
  const ASSERT_TYPES = [
    ['', '无断言'], ['text_visible', '文本可见'], ['text_contains', '页面包含文本'],
    ['element_exists', '元素存在'], ['element_visible', '元素可见'],
    ['value_equals', '输入值等于'], ['url_contains', 'URL 包含'],
  ];
  const LOCATOR_TYPES = [
    ['css', 'CSS 选择器'], ['id', 'ID'], ['xpath', 'XPath'], ['text', '文本'],
    ['role', '角色 Role'], ['label', 'Label'], ['placeholder', '占位符'],
    ['testid', 'data-testid'], ['aria', 'aria-label'], ['title', 'title'], ['regex', '正则'],
  ];
  const NEEDS_TARGET = { click: 1, input: 1, clear: 1, select: 1, check: 1, uncheck: 1, hover: 1, dragdrop: 1 };

  const $ = (sel, root) => (root || el).querySelector(sel);
  const $$ = (sel, root) => Array.from((root || el).querySelectorAll(sel));
  const esc = (s) => String(s == null ? '' : s).replace(/[&<>"]/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));

  function emptyStep(seq) {
    return {
      seq, action: 'click',
      target: { element_id: null, locator_type: 'css', locator_value: '' },
      params: {}, assert: null, timeout_ms: 10000, on_fail: 'abort', extract: null,
    };
  }

  async function loadProjects() {
    const projects = await App.api('/api/projects');
    if (!S.projectId && projects[0]) S.projectId = projects[0].id;
    return projects;
  }
  async function loadCases() {
    S.cases = await App.api('/api/ui-cases?project_id=' + S.projectId);
  }
  async function loadElements() {
    S.elements = await App.api('/api/ui-elements?project_id=' + S.projectId);
  }

  // ------------------------------------------------------------ 渲染骨架
  async function boot() {
    el.innerHTML = '<div class="empty">加载中…</div>';
    try {
      const projects = await loadProjects();
      await Promise.all([loadCases(), loadElements()]);
      render(projects);
    } catch (e) {
      el.innerHTML = '<div class="alert">加载失败：' + esc(e.message) + '</div>';
    }
  }

  function render(projects) {
    const d = S.draft;
    el.innerHTML = `
      <div class="grid cols-2" style="grid-template-columns:280px 1fr;">
        <div class="card">
          <div class="form-row">
            <label>项目</label>
            <select id="uc-project">${projects.map(p => `<option value="${p.id}" ${p.id === S.projectId ? 'selected' : ''}>${esc(p.name)}</option>`).join('')}</select>
          </div>
          <button class="btn primary block" id="uc-new">+ 新建用例</button>
          <h4 style="margin-top:14px">用例列表</h4>
          <div id="uc-list">${S.cases.map(c => `
            <div class="link" data-id="${c.id}" style="padding:8px 6px;border-bottom:1px solid #f1f5f9">
              ${esc(c.name)} <span class="muted">${c.engine}</span></div>`).join('') || '<div class="muted">暂无用例</div>'}
          </div>
        </div>
        <div id="uc-editor">${d ? renderEditor(d) : '<div class="card empty">左侧选择用例，或点击「新建用例」</div>'}</div>
      </div>`;

    $('#uc-project').onchange = async (e) => { S.projectId = +e.target.value; await loadCases(); render(projects); };
    $('#uc-new').onclick = () => { S.draft = { id: null, project_id: S.projectId, name: '', description: '', engine: 'playwright', browser: 'chromium', variables: {}, steps: [], status: 'draft', tags: [] }; render(projects); };
    $$('#uc-list .link').forEach(n => n.onclick = async () => {
      S.editing = +n.dataset.id;
      S.draft = await App.api('/api/ui-cases/' + S.editing);
      render(projects);
    });
    if (d) bindEditor(projects);
  }

  // ------------------------------------------------------------ 步骤编辑器
  function renderEditor(d) {
    const steps = d.steps || [];
    return `
      <div class="card">
        <div class="grid cols-2">
          <div class="form-row"><label>用例名称</label><input class="ipt" id="cd-name" value="${esc(d.name)}"></div>
          <div class="form-row"><label>引擎</label>
            <select id="cd-engine">
              <option value="playwright" ${d.engine === 'playwright' ? 'selected' : ''}>Playwright</option>
              <option value="selenium" ${d.engine === 'selenium' ? 'selected' : ''}>Selenium</option>
            </select></div>
        </div>
        <div class="form-row"><label>描述</label><input class="ipt" id="cd-desc" value="${esc(d.description || '')}"></div>
        <div class="form-row"><label>变量（JSON，运行时 {{var}} 引用；base_url 可在此配）</label>
          <textarea id="cd-vars" rows="2">${esc(JSON.stringify(d.variables || {}, null, 0))}</textarea></div>
        <div style="margin:12px 0;display:flex;gap:8px;">
          <button class="btn primary small" id="cd-save">保存</button>
          <button class="btn ghost small" id="cd-run">▶ 运行</button>
          <button class="btn ghost small" id="cd-record">● 录制</button>
          <button class="btn ghost small" id="cd-add-step">+ 添加步骤</button>
        </div>
        <div id="cd-run-result"></div>
      </div>
      <h4 style="margin:14px 0 8px">步骤（${steps.length}）</h4>
      <div id="cd-steps">${steps.map((s, i) => renderStep(s, i)).join('') || '<div class="card muted">暂无步骤，点「添加步骤」或「录制」</div>'}`;
  }

  function renderStep(s, i) {
    const t = s.target || {};
    const ass = s.assert || {};
    const needsT = NEEDS_TARGET[s.action];
    return `
    <div class="card" data-idx="${i}" style="margin-bottom:10px;border-left:3px solid #14b8a6">
      <div style="display:flex;align-items:center;gap:8px;margin-bottom:8px;">
        <b class="mono">#${i + 1}</b>
        <select class="cd-act" style="width:150px">${ACTIONS.map(a => `<option value="${a[0]}" ${s.action === a[0] ? 'selected' : ''}>${a[1]}</option>`).join('')}</select>
        <span style="flex:1"></span>
        <button class="btn ghost small cd-up">↑</button>
        <button class="btn ghost small cd-down">↓</button>
        <button class="btn ghost small cd-del">删除</button>
      </div>
      <div class="grid cols-2" style="gap:10px">
        <div class="form-row" style="margin-bottom:6px"><label>目标元素（元素库）</label>
          <select class="cd-elem"><option value="">— 手填定位 —</option>
            ${S.elements.map(e => `<option value="${e.id}" ${t.element_id === e.id ? 'selected' : ''}>${esc(e.name)}（${e.locator_type}）</option>`).join('')}
          </select></div>
        <div class="form-row" style="margin-bottom:6px"><label>定位方式</label>
          <select class="cd-lt">${LOCATOR_TYPES.map(l => `<option value="${l[0]}" ${t.locator_type === l[0] ? 'selected' : ''}>${l[1]}</option>`).join('')}</select></div>
      </div>
      <div class="form-row" style="margin-bottom:6px"><label>定位值（CSS/xpath/文本…）</label>
        <input class="ipt cd-lv" value="${esc(t.locator_value || '')}" placeholder="${s.action === 'goto' ? 'URL 填在下方参数里' : '#id 或 .cls 或 //*...'}"></div>
      <div class="grid cols-2" style="gap:10px">
        <div class="form-row" style="margin-bottom:6px"><label>参数（value / url / key / deltaY）</label>
          <input class="ipt cd-params" value="${esc(JSON.stringify(s.params || {}))}"></div>
        <div class="form-row" style="margin-bottom:6px"><label>断言类型</label>
          <select class="cd-at">${ASSERT_TYPES.map(a => `<option value="${a[0]}" ${ass.type === a[0] ? 'selected' : ''}>${a[1]}</option>`).join('')}</select></div>
      </div>
      <div class="grid cols-3" style="gap:10px">
        <div class="form-row" style="margin-bottom:6px"><label>断言期望值</label><input class="ipt cd-ae" value="${esc(ass.expected || '')}"></div>
        <div class="form-row" style="margin-bottom:6px"><label>步骤超时(ms)</label><input class="ipt cd-to" type="number" value="${s.timeout_ms || 10000}"></div>
        <div class="form-row" style="margin-bottom:6px"><label>失败策略</label>
          <select class="cd-of"><option value="abort" ${s.on_fail !== 'continue' ? 'selected' : ''}>中止</option><option value="continue" ${s.on_fail === 'continue' ? 'selected' : ''}>继续</option></select></div>
      </div>
      <div class="form-row" style="margin-bottom:0"><label>提取变量（变量名，如 token；留空不提取）</label>
        <input class="ipt cd-ex" value="${esc((s.extract && s.extract.var) || '')}" placeholder="提取后供后续步骤/用例 {{var}} 引用"></div>
    </div>`;
  }

  // 从 DOM 收集草稿
  function collectDraft() {
    const d = S.draft;
    d.name = $('#cd-name').value.trim();
    d.description = $('#cd-desc').value;
    d.engine = $('#cd-engine').value;
    try { d.variables = JSON.parse($('#cd-vars').value || '{}'); } catch (e) { d.variables = {}; }
    d.steps = $$('#cd-steps .card').map((card, i) => {
      const act = $('.cd-act', card).value;
      const paramsRaw = $('.cd-params', card).value;
      let params = {}; try { params = JSON.parse(paramsRaw || '{}'); } catch (e) {}
      const at = $('.cd-at', card).value;
      return {
        seq: i + 1, action: act,
        target: { element_id: +$('.cd-elem', card).value || null, locator_type: $('.cd-lt', card).value, locator_value: $('.cd-lv', card).value },
        params,
        assert: at ? { type: at, expected: $('.cd-ae', card).value } : null,
        timeout_ms: +$('.cd-to', card).value || 10000,
        on_fail: $('.cd-of', card).value,
        extract: $('.cd-ex', card).value.trim() ? { var: $('.cd-ex', card).value.trim(), source: 'text' } : null,
      };
    });
    return d;
  }

  function bindEditor(projects) {
    $('#cd-save').onclick = async () => {
      const d = collectDraft();
      if (!d.name) { alert('请填写用例名称'); return; }
      const url = d.id ? '/api/ui-cases/' + d.id : '/api/ui-cases';
      const method = d.id ? 'PUT' : 'POST';
      const saved = await App.api(url, { method, body: JSON.stringify(d) });
      S.draft = saved; S.editing = saved.id;
      await loadCases();
      el.querySelector('#page-title'); // noop
      render(projects);
    };
    $('#cd-add-step').onclick = () => { S.draft.steps = S.draft.steps || []; S.draft.steps.push(emptyStep(S.draft.steps.length + 1)); refreshStepsOnly(projects); };
    $('#cd-run').onclick = async () => {
      const d = collectDraft();
      const url = d.id ? '/api/ui-cases/' + d.id : null;
      if (!url) { alert('请先保存用例再运行'); return; }
      const box = $('#cd-run-result');
      box.innerHTML = '<div class="alert">运行中…（等待浏览器执行，最长约 120s）</div>';
      try {
        const r = await App.api(url + '/run', { method: 'POST' });
        box.innerHTML = renderRunResult(r);
      } catch (e) { box.innerHTML = '<div class="alert">运行失败：' + esc(e.message) + '</div>'; }
    };
    $('#cd-record').onclick = () => openWizard(projects);

    // 步骤行事件（增删改即时同步到 draft.steps）
    function refreshStepsOnly() {
      collectDraft();
      const holder = $('#cd-steps');
      holder.innerHTML = S.draft.steps.map((s, i) => renderStep(s, i)).join('') || '<div class="card muted">暂无步骤</div>';
      bindStepRows(projects);
    }
    function bindStepRows() {
      $$('#cd-steps .card').forEach((card, i) => {
        $('.cd-up', card).onclick = () => { const s = S.draft.steps; if (i > 0) { [s[i-1], s[i]] = [s[i], s[i-1]]; refreshStepsOnly(); } };
        $('.cd-down', card).onclick = () => { const s = S.draft.steps; if (i < s.length - 1) { [s[i+1], s[i]] = [s[i], s[i+1]]; refreshStepsOnly(); } };
        $('.cd-del', card).onclick = () => { S.draft.steps.splice(i, 1); refreshStepsOnly(); };
        $('.cd-elem', card).onchange = (e) => {
          const el = S.elements.find(x => x.id === +e.target.value);
          if (el) { $('.cd-lt', card).value = el.locator_type; $('.cd-lv', card).value = el.locator_value; }
        };
      });
    }
    bindStepRows(projects);
  }

  function renderRunResult(r) {
    if (r.degraded) return `<div class="alert">⚠ UI 执行服务不可达，已降级：${esc(r.error || '')}<br><span class="muted">请确认 ui_service 已启动（默认 http://127.0.0.1:8399）。</span></div>`;
    const steps = r.steps || [];
    const rows = steps.map(s => `
      <div style="border:1px solid #e5e7eb;border-left:4px solid ${s.status === 'passed' ? '#10b981' : '#dc2626'};border-radius:8px;padding:8px 12px;margin:6px 0">
        <div style="display:flex;gap:10px;align-items:center">
          <span class="tag ${s.status === 'passed' ? 'green' : 'red'}">${s.status === 'passed' ? '通过' : '失败'}</span>
          <b class="mono">#${s.seq}</b><span>${esc(s.name)}</span>
          <span class="muted">${s.duration_ms}ms</span>
        </div>
        ${s.error ? `<div class="alert" style="margin:6px 0 0">${esc(s.error)}</div>` : ''}
        ${(s.logs || []).map(l => `<div class="muted mono">${esc(l)}</div>`).join('')}
        ${s.screenshot ? `<img src="${esc(s.screenshot)}" style="max-width:320px;border:1px solid #e5e7eb;border-radius:6px;margin-top:6px">` : ''}
        ${s.video ? `<div class="muted" style="margin-top:4px"><a class="link" href="${esc(s.video)}" target="_blank">▶ 录制视频</a></div>` : ''}
      </div>`).join('');
    return `<div class="card" style="margin-top:12px"><b>运行 #${r.run_id}</b>：${r.passed} 通过 / ${r.failed} 失败
      ${r.simulated ? '<span class="tag amber">模拟模式</span>' : ''}
      <div style="margin-top:8px">${rows}</div></div>`;
  }

  // ------------------------------------------------------------ 录制三步向导
  function openWizard(projects) {
    S.wizardStep = 1;
    const mask = document.createElement('div');
    mask.className = 'modal-mask';
    mask.id = 'uc-wizard-mask';
    document.body.appendChild(mask);
    const draw = () => {
      const stepsBar = `<div class="steps" style="margin-bottom:16px">
        <div class="step ${S.wizardStep >= 1 ? 'active' : ''}">1 输入 URL</div>
        <div class="step ${S.wizardStep >= 2 ? 'active' : ''}">2 粘贴 codegen 脚本</div>
        <div class="step ${S.wizardStep >= 3 ? 'active' : ''}">3 预览导入</div></div>`;
      let body = '';
      if (S.wizardStep === 1) {
        body = `<div class="form-row"><label>目标 URL</label><input class="ipt" id="wz-url" value="${esc(S.wizardUrl)}" placeholder="https://example.com/login"></div>
          <div class="hint">下一步会引导你用 Playwright codegen 在本机录制并把脚本粘贴进来。</div>`;
      } else if (S.wizardStep === 2) {
        body = `<div class="hint" style="margin-bottom:8px">本机执行：<code>npx playwright codegen ${esc(S.wizardUrl || '<目标URL>')}</code>，在打开的浏览器里操作，把终端生成的脚本粘贴到下方：</div>
          <textarea id="wz-code" rows="10" style="width:100%;font-family:monospace;font-size:12px" placeholder="await page.goto('https://...')&#10;await page.getByLabel('用户名').fill('admin')&#10;await page.getByRole('button',{name:'登录'}).click()"></textarea>`;
      } else {
        body = `<div class="muted" style="margin-bottom:8px">识别出 <b>${(S.wizardSteps || []).length}</b> 个步骤，点「导入为步骤」追加到用例：</div>
          <div id="wz-preview" style="max-height:260px;overflow:auto">${(S.wizardSteps || []).map((s, i) => `<div class="muted mono" style="padding:3px 0">${i + 1}. ${s.action} ${esc(s.target.locator_value || s.params.url || '')}</div>`).join('')}</div>`;
      }
      mask.innerHTML = `<div class="modal-card" style="max-width:640px">
        <h3 style="margin-bottom:12px">录制向导</h3>${stepsBar}${body}
        <div style="display:flex;gap:8px;margin-top:16px">
          <button class="btn ghost small" id="wz-close">关闭</button>
          <span style="flex:1"></span>
          ${S.wizardStep > 1 ? '<button class="btn ghost small" id="wz-back">上一步</button>' : ''}
          <button class="btn primary small" id="wz-next">${S.wizardStep === 3 ? '导入为步骤' : '下一步'}</button>
        </div></div>`;
      $('#wz-close', mask).onclick = () => mask.remove();
      $('#wz-back', mask).onclick = () => { S.wizardStep--; draw(); };
      $('#wz-next', mask).onclick = async () => {
        if (S.wizardStep === 1) {
          S.wizardUrl = $('#wz-url', mask).value.trim();
          S.wizardStep = 2; draw();
        } else if (S.wizardStep === 2) {
          const code = $('#wz-code', mask).value;
          try {
            const r = await App.api('/api/ui-import-record', { method: 'POST', body: JSON.stringify({ codegen: code, auto_save: false }) });
            S.wizardSteps = r.steps;
            S.wizardStep = 3; draw();
          } catch (e) { alert('解析失败：' + e.message); }
        } else {
          S.draft.steps = (S.draft.steps || []).concat(S.wizardSteps || []);
          mask.remove();
          collectDraft();
          render(projects);
        }
      };
    };
    draw();
  }

  boot();
};
