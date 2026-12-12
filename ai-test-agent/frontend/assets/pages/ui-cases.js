/* UI 用例编排页：左侧案例列表 + 右侧可视化步骤编辑器 + 录制三步向导 + 运行证据 */
window.PAGES = window.PAGES || {};
window.PAGES['ui-cases'] = function (parts, el) {
  const S = (window._uiCasesState = window._uiCasesState || {
    projectId: 0, cases: [], elements: [], requirements: [], apiCases: [], environments: [], editing: null,
    draft: null, wizardStep: 1, wizardUrl: '',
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
  async function loadRelations() {
    const [reqs, apis] = await Promise.all([
      App.api('/api/trace/requirements?project_id=' + S.projectId),
      App.api('/api/api-cases?project_id=' + S.projectId),
    ]);
    S.requirements = reqs.items || reqs || [];
    S.apiCases = apis.items || apis || [];
    const envs = await App.api('/api/api-environments?project_id=' + S.projectId);
    S.environments = envs.items || envs || [];
  }

  // ------------------------------------------------------------ 渲染骨架
  async function boot() {
    el.innerHTML = '<div class="empty">加载中…</div>';
    try {
      const projects = await loadProjects();
      await Promise.all([loadCases(), loadElements(), loadRelations()]);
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

    $('#uc-project').onchange = async (e) => {
      S.projectId = +e.target.value; S.draft = null;
      await Promise.all([loadCases(), loadElements(), loadRelations()]); render(projects);
    };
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
        <div class="form-row"><label>浏览器（运行时可覆盖）</label>
          <select id="cd-browser"><option value="chromium" ${(d.browser||'chromium')==='chromium'?'selected':''}>Chromium</option>
            <option value="firefox" ${d.browser==='firefox'?'selected':''}>Firefox（需已安装）</option>
            <option value="webkit" ${d.browser==='webkit'?'selected':''}>WebKit（需已安装）</option></select></div>
        <div class="form-row"><label>描述</label><input class="ipt" id="cd-desc" value="${esc(d.description || '')}"></div>
        <div class="grid cols-3" style="gap:8px">
          <div class="form-row"><label>关联需求（可多选）</label><select id="cd-reqs" multiple size="3">
            ${S.requirements.map(x => `<option value="${x.id}" ${(d.requirement_ids||[]).includes(x.id)?'selected':''}>${esc(x.req_key || x.id)} ${esc(x.title || '')}</option>`).join('')}</select></div>
          <div class="form-row"><label>关联页面元素（可多选）</label><select id="cd-elements" multiple size="3">
            ${S.elements.map(x => `<option value="${x.id}" ${(d.element_ids||[]).includes(x.id)?'selected':''}>${esc(x.name)}</option>`).join('')}</select></div>
          <div class="form-row"><label>API setup（全部成功才启动 UI）</label><select id="cd-setups" multiple size="3">
            ${S.apiCases.map(x => `<option value="${x.id}" ${(d.api_setup_case_ids||[]).includes(x.id)?'selected':''}>${esc(x.name)} #${x.id}</option>`).join('')}</select></div>
        </div>
        <div class="grid cols-2">
          <div class="form-row"><label>运行环境（调试/定时覆盖）</label><select id="cd-env">
            <option value="0">用例绑定/项目默认环境</option>
            ${S.environments.map(x => `<option value="${x.id}">${esc(x.name)} · ${esc(x.base_url || '')}</option>`).join('')}</select></div>
          <div class="form-row"><label>Trace</label><select id="cd-trace-mode">
            <option value="retain-on-failure">仅失败保留</option><option value="on">始终保留</option>
            <option value="off">关闭</option></select></div>
        </div>
        <div class="form-row"><label>变量（JSON，运行时 {{var}} 引用；base_url 可在此配）</label>
          <textarea id="cd-vars" rows="2">${esc(JSON.stringify(d.variables || {}, null, 0))}</textarea></div>
        <div class="hint" id="cd-version">${d.id ? `v${d.version || 1} · ${esc((d.content_hash || '').slice(0, 12))} · ${d.reviewed ? '当前版本已审批' : '未审批/变更后需重新审批'}` : '新建用例默认草稿'}</div>
        <div style="margin:12px 0;display:flex;gap:8px;flex-wrap:wrap;">
          <button class="btn primary small" id="cd-save">保存</button>
          <button class="btn ghost small" id="cd-run">▶ 调试运行</button>
          ${d.id && !d.reviewed ? '<button class="btn ghost small" id="cd-review">✓ 审批当前版本</button>' : ''}
          ${d.id ? '<button class="btn ghost small" id="cd-trace">追溯/运行证据</button>' : ''}
          ${d.id ? '<button class="btn ghost small" id="cd-history">版本/回滚</button>' : ''}
          <button class="btn ghost small" id="cd-record">● 录制</button>
          <button class="btn ghost small" id="cd-add-step">+ 添加步骤</button>
        </div>
        <div id="cd-history-box"></div>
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
    d.browser = $('#cd-browser').value;
    const selected = (id) => $$('#' + id + ' option:checked').map(x => +x.value);
    d.requirement_ids = selected('cd-reqs');
    d.element_ids = selected('cd-elements');
    d.api_setup_case_ids = selected('cd-setups');
    try { d.variables = JSON.parse($('#cd-vars').value || '{}'); }
    catch (e) { throw new Error('变量 JSON 格式错误，未保存'); }
    d.steps = $$('#cd-steps .card').map((card, i) => {
      const act = $('.cd-act', card).value;
      const paramsRaw = $('.cd-params', card).value;
      let params = {};
      try { params = JSON.parse(paramsRaw || '{}'); }
      catch (e) { throw new Error(`步骤 ${i + 1} 的参数 JSON 格式错误，未保存`); }
      const at = $('.cd-at', card).value;
      return {
        seq: i + 1, action: act,
        target: { ...(((S.draft.steps || [])[i] || {}).target || {}),
                  element_id: +$('.cd-elem', card).value || null,
                  locator_type: $('.cd-lt', card).value, locator_value: $('.cd-lv', card).value },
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
      let d;
      try { d = collectDraft(); } catch (e) { alert(e.message); return; }
      if (!d.name) { alert('请填写用例名称'); return; }
      if (d.id) d.version = S.draft.version;
      const url = d.id ? '/api/ui-cases/' + d.id : '/api/ui-cases';
      const method = d.id ? 'PUT' : 'POST';
      let saved;
      try { saved = await App.api(url, { method, body: JSON.stringify(d) }); }
      catch (e) { alert('保存失败（可能已被他人更新，请重新加载）：' + e.message); return; }
      S.draft = saved; S.editing = saved.id;
      await loadCases();
      el.querySelector('#page-title'); // noop
      render(projects);
    };
    $('#cd-add-step').onclick = () => {
      try { collectDraft(); } catch (e) { alert(e.message); return; }
      S.draft.steps.push(emptyStep(S.draft.steps.length + 1));
      refreshStepsOnly();
    };
    $('#cd-run').onclick = async () => {
      const d = collectDraft();
      if (!d.id) { alert('请先保存用例再运行'); return; }
      const box = $('#cd-run-result');
      box.innerHTML = '<div class="alert">先保存当前编辑，再等待浏览器执行…</div>';
      try {
        d.version = S.draft.version;
        const saved = await App.api('/api/ui-cases/' + d.id, { method: 'PUT', body: JSON.stringify(d) });
        S.draft = saved;
        await loadCases();
        const versionHint = $('#cd-version');
        if (versionHint) versionHint.textContent = `v${saved.version} · ${(saved.content_hash || '').slice(0,12)} · 调试保存后为草稿，回归前需重新审批`;
        const runBody = { browser: saved.browser || 'chromium', trace: $('#cd-trace-mode').value };
        const envId = +$('#cd-env').value || 0;
        if (envId) runBody.environment_id = envId;
        const r = await App.api('/api/ui-cases/' + saved.id + '/run', {
          method: 'POST', body: JSON.stringify(runBody) });
        box.innerHTML = renderRunResult(r);
        try {
          const artifacts = await App.api('/api/asset-runs/' + r.run_id + '/artifacts');
          const list = artifacts.items || [];
          const shots = list.filter(x => x.kind === 'screenshot');
          box.querySelectorAll('.uc-step-shot').forEach((img, i) => {
            if (shots[i]) { img.dataset.evidenceUrl = shots[i].download_url; img.dataset.artifactId = shots[i].artifact_id; }
          });
          const evidenceBox = $('#cd-artifact-list', box);
          if (evidenceBox) evidenceBox.innerHTML = list.map(a =>
            `<div><a class="link" href="${esc(a.download_url)}" data-artifact-id="${a.artifact_id}" data-filename="${esc(a.filename)}">${esc(a.kind)} · ${esc(a.filename)} · ${a.size_bytes} bytes</a></div>`).join('') || '<span class="muted">无已登记产物</span>';
          bindEvidence(box);
        } catch (e) {
          const evidenceBox = $('#cd-artifact-list', box);
          if (evidenceBox) evidenceBox.textContent = '产物索引加载失败：' + e.message;
        }
      } catch (e) { box.innerHTML = '<div class="alert">运行失败：' + esc(e.message) + '</div>'; }
    };
    $('#cd-record').onclick = () => openWizard(projects);
    if ($('#cd-review')) $('#cd-review').onclick = async () => {
      const current = S.draft;
      const note = prompt('审批说明（将绑定当前内容 hash）', '已核对步骤、选择器和断言');
      if (note === null) return;
      try {
        const saved = await App.api('/api/ui-cases/' + current.id + '/review', {method:'POST',
          body: JSON.stringify({version:current.version, content_hash:current.content_hash, decision:'approved', note})});
        S.draft = saved; render(projects);
      } catch (e) { alert('审批失败：' + e.message); }
    };
    if ($('#cd-trace')) $('#cd-trace').onclick = async () => {
      try {
        const t = await App.api('/api/ui-cases/' + S.draft.id + '/trace');
        const box = $('#cd-history-box');
        box.innerHTML = `<div class="card" style="margin:8px 0"><h4>追溯与最近运行</h4>
          <div class="hint">需求：${t.requirements.map(x => esc(x.req_key)).join('、') || '—'}；
            元素：${t.elements.map(x => esc(x.name)).join('、') || '—'}；
            API setup：${t.api_setups.map(x => `#${x.id} ${esc(x.name)}`).join('、') || '—'}</div>
          ${t.runs.map(r => `<div style="padding:7px 0;border-bottom:1px solid #eee">
            <a class="link" href="#/runs" data-run-id="${r.run_id}">Run #${r.run_id}</a>
            · v${r.case_version || '?'} · ${esc(r.browser || '')}
            · ${esc((r.case_content_hash || '').slice(0, 12))}
            · setup ${r.api_setup_runs.map(x => `#${x.run_id}:${esc(x.status)}`).join(',') || '—'}
            · <a class="link" href="${esc(r.report_url)}" data-report-url="${esc(r.report_url)}">报告</a>
            · <a class="link" href="${esc(r.artifacts_url)}" data-artifacts-run="${r.run_id}">证据/下载</a>
          </div>`).join('') || '<div class="muted">暂无运行</div>'}</div>`;
        box.querySelectorAll('[data-report-url]').forEach(a => a.onclick = async (e) => {
          e.preventDefault();
          try {
            const blob = await App.blob(a.dataset.reportUrl);
            const url = URL.createObjectURL(blob);
            window.open(url, '_blank', 'noopener');
            setTimeout(() => URL.revokeObjectURL(url), 60000);
          } catch (err) { alert(err.message); }
        });
        box.querySelectorAll('[data-artifacts-run]').forEach(a => a.onclick = async (e) => {
          e.preventDefault();
          const data = await App.api(a.getAttribute('href'));
          const list = data.items || [];
          const detail = list.map(x => `${x.kind}:${x.filename}`).join('\n') || '暂无已登记产物';
          const first = list.find(x => x.kind === 'trace' || x.kind === 'video' || x.kind === 'screenshot');
          if (first && confirm(detail + '\n\n下载第一个产物？')) await downloadArtifact(first);
          else alert(detail);
        });
      } catch (e) { alert('加载追溯失败：' + e.message); }
    };
    if ($('#cd-history')) $('#cd-history').onclick = async () => {
      const current = S.draft;
      try {
        const rows = await App.api('/api/ui-cases/' + current.id + '/revisions');
        const box = $('#cd-history-box');
        box.innerHTML = `<div class="card" style="margin:8px 0"><h4>历史版本</h4>${rows.map(x =>
          `<div style="padding:6px 0;border-bottom:1px solid #eee">v${x.version} · ${esc(x.changed_by)} · ${esc(x.change_note)}
           <button class="btn ghost small" data-rollback="${x.version}">恢复为新版本</button>
           <pre class="muted" style="max-height:120px;overflow:auto;white-space:pre-wrap">${esc(x.diff || '')}</pre></div>`).join('')}</div>`;
        box.querySelectorAll('[data-rollback]').forEach(btn => btn.onclick = async () => {
          if (!confirm(`确认以 v${btn.dataset.rollback} 内容创建新版本？当前历史不会被覆盖，回滚后需重新审批。`)) return;
          try {
            const saved = await App.api('/api/ui-cases/' + current.id + '/rollback', {method:'POST',
              body: JSON.stringify({version:current.version, target_version:+btn.dataset.rollback, note:'从版本历史回滚'})});
            S.draft = saved; render(projects);
          } catch (e) { alert('回滚失败：' + e.message); }
        });
      } catch (e) { alert('加载历史失败：' + e.message); }
    };

    // 结构操作前先把当前 DOM 编辑收集到 draft；重绘本身不得再从旧 DOM 反向覆盖新数组。
    function refreshStepsOnly() {
      const holder = $('#cd-steps');
      holder.innerHTML = S.draft.steps.map((s, i) => renderStep(s, i)).join('') || '<div class="card muted">暂无步骤</div>';
      bindStepRows(projects);
    }
    function mutateSteps(fn) {
      try { collectDraft(); } catch (e) { alert(e.message); return; }
      fn(S.draft.steps);
      S.draft.steps.forEach((s, i) => { s.seq = i + 1; });
      refreshStepsOnly();
    }
    function bindStepRows() {
      $$('#cd-steps .card').forEach((card, i) => {
        $('.cd-up', card).onclick = () => mutateSteps(s => { if (i > 0) [s[i-1], s[i]] = [s[i], s[i-1]]; });
        $('.cd-down', card).onclick = () => mutateSteps(s => { if (i < s.length - 1) [s[i+1], s[i]] = [s[i], s[i+1]]; });
        $('.cd-del', card).onclick = () => mutateSteps(s => s.splice(i, 1));
        $('.cd-elem', card).onchange = (e) => {
          const el = S.elements.find(x => x.id === +e.target.value);
          if (el) { $('.cd-lt', card).value = el.locator_type; $('.cd-lv', card).value = el.locator_value; }
        };
      });
    }
    bindStepRows(projects);
  }

  async function downloadArtifact(a) {
    const blob = await App.blob(a.download_url);
    const url = URL.createObjectURL(blob);
    const link = document.createElement('a');
    link.href = url; link.download = a.filename || ('artifact-' + a.artifact_id);
    document.body.appendChild(link); link.click(); link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 10000);
  }

  async function bindEvidence(root) {
    root.querySelectorAll('[data-artifact-id]').forEach(a => {
      a.onclick = async (e) => {
        e.preventDefault();
        try { await downloadArtifact({ artifact_id: a.dataset.artifactId,
          filename: a.dataset.filename, download_url: a.getAttribute('href') }); }
        catch (err) { alert(err.message); }
      };
    });
    root.querySelectorAll('img[data-evidence-url]').forEach(async img => {
      try {
        const blob = await App.blob(img.dataset.evidenceUrl);
        img.src = URL.createObjectURL(blob);
      } catch (e) { img.alt = '证据加载失败：' + e.message; }
    });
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
        ${s.screenshot ? `<img class="uc-step-shot" alt="步骤截图（加载中）" style="max-width:320px;border:1px solid #e5e7eb;border-radius:6px;margin-top:6px">` : ''}
      </div>`).join('');
    return `<div class="card" style="margin-top:12px"><b>运行 #${r.run_id}</b>：${r.passed} 通过 / ${r.failed} 失败
      <span class="tag ${r.simulated ? 'orange' : 'green'}">${r.simulated ? '⚠ simulated：未启动浏览器' : '真实浏览器执行'}</span>
      <span class="muted">v${r.case_version || '?'} · ${esc((r.content_hash || '').slice(0,12))}</span>
      <div style="margin-top:8px">${rows}</div>
      <h4>截图 / 视频 / Trace 产物</h4><div id="cd-artifact-list" class="hint">加载中…</div></div>`;
  }

  // ------------------------------------------------------------ 录制三步向导
  function openWizard(projects) {
    S.wizardStep = 1;
    S.wizardMode = S.wizardMode || 'record';
    const mask = document.createElement('div');
    mask.className = 'modal-mask';
    mask.id = 'uc-wizard-mask';
    document.body.appendChild(mask);
    const draw = () => {
      const stepsBar = `<div class="steps" style="margin-bottom:16px">
        <div class="step ${S.wizardStep >= 1 ? 'active' : ''}">1 输入 URL</div>
        <div class="step ${S.wizardStep >= 2 ? 'active' : ''}">2 ${S.wizardMode === 'natural' ? '输入明确指令' : '粘贴 codegen 脚本'}</div>
        <div class="step ${S.wizardStep >= 3 ? 'active' : ''}">3 预览导入</div></div>`;
      let body = '';
      if (S.wizardStep === 1) {
        body = `<div class="form-row"><label>导入方式</label><select id="wz-mode" class="ipt">
            <option value="record" ${S.wizardMode==='record'?'selected':''}>Playwright codegen 录制脚本</option>
            <option value="natural" ${S.wizardMode==='natural'?'selected':''}>确定性自然语言步骤</option></select></div>
          <div class="form-row"><label>目标 URL</label><input class="ipt" id="wz-url" value="${esc(S.wizardUrl)}" placeholder="https://example.com/login"></div>
          <div class="hint">${S.wizardMode==='natural' ? '只转换明确指令，不猜测缺失定位器；无法识别的行会提示，草稿仍需人工核对。' : '下一步引导你用 Playwright codegen 在本机录制并粘贴脚本。'}</div>`;
      } else if (S.wizardStep === 2 && S.wizardMode === 'natural') {
        body = `<div class="hint">示例：打开 ${esc(S.wizardUrl || 'https://example.com')}；填写 label=用户名 为 admin；点击 role=button[name=登录]；等待文本 首页</div>
          <textarea id="wz-code" rows="10" style="width:100%;font-family:monospace;font-size:12px" placeholder="打开 https://...&#10;填写 label=关键词 为 hello&#10;点击 role=button[name=搜索]&#10;等待文本 查询完成"></textarea>`;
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
      if ($('#wz-mode', mask)) $('#wz-mode', mask).onchange = e => { S.wizardMode = e.target.value; draw(); };
      $('#wz-next', mask).onclick = async () => {
        if (S.wizardStep === 1) {
          S.wizardUrl = $('#wz-url', mask).value.trim();
          S.wizardStep = 2; draw();
        } else if (S.wizardStep === 2) {
          const code = $('#wz-code', mask).value;
          try {
            const endpoint = S.wizardMode === 'natural' ? '/api/ui-import-natural' : '/api/ui-import-record';
            const payload = S.wizardMode === 'natural' ? { text: code, auto_save: false } : { codegen: code, auto_save: false };
            const r = await App.api(endpoint, { method: 'POST', body: JSON.stringify(payload) });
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
