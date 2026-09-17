/* UI 元素库（页面树 + 元素库）— 三期自动化资产
 * 注册到 window.PAGES['ui-elements']，由 app.js 动态加载。
 * 仅用 fetch(App.api) 调后端，样式复用现有 .btn/.ipt/.form-row/.modal-mask/.card/.tag 等。 */
(function () {
  'use strict';

  var LOCATORS = ['id','css','xpath','text','role','label','placeholder','testid','aria','title','url','regex'];
  var ELEMTYPES = ['button','input','text','link','select','checkbox','radio','table','image','iframe','custom'];
  var FORCEACTIONS = ['force_click','no_wait','scroll_into_view','ignore_https_errors','slow_mo'];

  // 本页状态（模块级，跨渲染保留选中项目/筛选）
  var S = {
    projects: [], projectId: 0,
    tree: [],          // 后端返回的嵌套树
    flat: {},          // id -> node
    byParent: {},      // parentId -> [node]
    elements: [],
    selectedPage: 0,   // 0 = 全部
    q: '',
    el: null,          // #content 容器
  };

  function esc(s) { return App.esc(s); }
  function api(path, opts) { return App.api(path, opts || {}); }

  /* ---------- 初始化 ---------- */
  async function init(parts, el) {
    S.el = el;
    el.innerHTML = '<div class="empty">加载中…</div>';
    try {
      var projects = await api('/api/projects');
      S.projects = projects || [];
      if (!S.projectId && S.projects.length) S.projectId = S.projects[0].id;
      if (S.projectId && !S.projects.find(function (p) { return p.id === S.projectId; })) {
        S.projectId = S.projects.length ? S.projects[0].id : 0;
      }
      await reloadAll();
    } catch (e) {
      el.innerHTML = '<div class="alert">' + esc(e.message) + '</div>';
    }
  }

  async function reloadAll() {
    if (!S.projectId) {
      S.el.innerHTML = '<div class="empty">请先在「项目」页创建一个项目</div>';
      return;
    }
    await Promise.all([loadTree(), loadElements()]);
    render();
  }

  async function loadTree() {
    var tree = await api('/api/ui-pages?project_id=' + S.projectId);
    S.tree = tree || [];
    S.flat = {}; S.byParent = {};
    indexTree(S.tree, 0);
  }
  function indexTree(nodes, parentId) {
    (nodes || []).forEach(function (n) {
      S.flat[n.id] = n;
      (S.byParent[parentId] = S.byParent[parentId] || []).push(n);
      indexTree(n.children || [], n.id);
    });
  }

  async function loadElements() {
    var qp = new URLSearchParams({ project_id: S.projectId });
    if (S.selectedPage) qp.set('page_id', S.selectedPage);
    if (S.q) qp.set('q', S.q);
    var list = await api('/api/ui-elements?' + qp.toString());
    S.elements = list || [];
  }

  /* ---------- 渲染 ---------- */
  function render() {
    var projOpts = S.projects.map(function (p) {
      return '<option value="' + p.id + '"' + (S.projectId === p.id ? ' selected' : '') + '>' + esc(p.name) + '</option>';
    }).join('');

    S.el.innerHTML =
      '<div class="card">' +
        '<div style="display:flex;gap:10px;flex-wrap:wrap;align-items:center">' +
          '<label class="muted">项目</label>' +
          '<select id="uie-proj" class="ipt" style="width:200px" onchange="UIE.onProjectChange(this.value)">' + projOpts + '</select>' +
          '<input id="uie-q" class="ipt" style="flex:1;min-width:160px" placeholder="按元素名 / 定位值搜索" value="' + esc(S.q) + '" onkeydown="if(event.key===\'Enter\')UIE.onSearch()">' +
          '<button class="btn ghost small" onclick="UIE.onSearch()">搜索</button>' +
          '<button class="btn primary" onclick="UIE.openElementModal(null)">+ 新建元素</button>' +
          '<button class="btn ghost" onclick="UIE.openImportModal()">批量导入</button>' +
        '</div>' +
      '</div>' +
      '<div style="display:flex;gap:16px;align-items:flex-start;flex-wrap:wrap">' +
        '<div class="card" style="width:300px;flex-shrink:0">' +
          '<div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:10px">' +
            '<h3 style="margin:0">页面树</h3>' +
            '<button class="btn ghost small" onclick="UIE.openPageModal(null)">+ 根页面</button>' +
          '</div>' +
          '<div id="uie-tree">' + renderTree() + '</div>' +
        '</div>' +
        '<div class="card" style="flex:1;min-width:480px">' +
          '<div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:10px">' +
            '<h3 style="margin:0">元素库（' + S.elements.length + ' 个）</h3>' +
            '<span class="muted">' + (S.selectedPage ? '已筛选页面：' + (S.flat[S.selectedPage] ? esc(S.flat[S.selectedPage].name) : '#') : '全部页面') + '</span>' +
          '</div>' +
          '<div style="overflow-x:auto"><table><thead><tr>' +
            '<th>名称</th><th>所属页</th><th>类型</th><th>定位策略</th><th>定位值</th><th>超时</th><th>健康度</th><th>引用</th><th>操作</th>' +
          '</tr></thead><tbody id="uie-rows">' + renderRows() + '</tbody></table></div>' +
        '</div>' +
      '</div>' +
      '<div id="uie-modal-host"></div>';
  }

  function renderTree() {
    var all = '<div class="pt-node' + (S.selectedPage === 0 ? ' active' : '') + '" onclick="UIE.selectPage(0)" ' +
      'style="padding:6px 8px;border-radius:6px;cursor:pointer;' + (S.selectedPage === 0 ? 'background:#f0fdf4;' : '') + '">' +
      '📁 全部页面</div>';
    return all + renderNodes(S.tree, 0);
  }
  function renderNodes(nodes, depth) {
    var pad = 10 + depth * 16;
    return (nodes || []).map(function (n) {
      var active = S.selectedPage === n.id;
      return '<div class="pt-node" data-id="' + n.id + '" style="padding:6px 8px 6px ' + pad + 'px;border-radius:6px;cursor:pointer;' + (active ? 'background:#f0fdf4;' : '') + '">' +
        '<span onclick="UIE.selectPage(' + n.id + ')" style="flex:1">' + (n.children && n.children.length ? '📂' : '📄') + ' ' + esc(n.name) + '</span>' +
        '<span style="float:right;white-space:nowrap">' +
          '<a class="link" href="javascript:void(0)" onclick="event.stopPropagation();UIE.openPageModal(' + n.id + ')">改</a> ' +
          '<a class="link" href="javascript:void(0)" onclick="event.stopPropagation();UIE.openPageModal(null,' + n.id + ')">子</a> ' +
          '<a class="link" href="javascript:void(0)" onclick="event.stopPropagation();UIE.movePage(' + n.id + ',-1)">↑</a> ' +
          '<a class="link" href="javascript:void(0)" onclick="event.stopPropagation();UIE.movePage(' + n.id + ',1)">↓</a> ' +
          '<a class="link" style="color:#dc2626" href="javascript:void(0)" onclick="event.stopPropagation();UIE.deletePage(' + n.id + ')">删</a>' +
        '</span>' +
      '</div>' + (n.children && n.children.length ? renderNodes(n.children, depth + 1) : '');
    }).join('');
  }

  function healthDot(h) {
    h = h || {};
    var st = h.status || 'unknown';
    var color = { healthy: '#16a34a', stale: '#d97706', broken: '#dc2626' }[st] || '#9ca3af';
    var title = (h.last_checked ? new Date(h.last_checked).toLocaleString() : '') + (h.error ? '\n' + h.error : '');
    return '<span title="' + esc(title) + '" style="display:inline-block;width:10px;height:10px;border-radius:50%;background:' + color + '"></span> <span class="muted">' + esc(st) + '</span>';
  }

  function renderRows() {
    if (!S.elements.length) {
      return '<tr><td colspan="9" class="empty">暂无元素，点「新建元素」添加，或「批量导入」</td></tr>';
    }
    return S.elements.map(function (e) {
      return '<tr>' +
        '<td>' + esc(e.name) + (e.note ? '<div class="muted" style="font-size:11px">' + esc(e.note) + '</div>' : '') + '</td>' +
        '<td>' + esc(e.page_name || '（未归属）') + '</td>' +
        '<td><span class="tag gray">' + esc(e.element_type) + '</span></td>' +
        '<td><span class="tag blue">' + esc(e.locator_type) + '</span></td>' +
        '<td class="mono" style="max-width:220px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="' + esc(e.locator_value) + '">' + esc(e.locator_value) + '</td>' +
        '<td>' + (e.timeout_ms / 1000) + 's</td>' +
        '<td>' + healthDot(e.health) + '</td>' +
        '<td>' + (e.ref_count || 0) + '</td>' +
        '<td style="white-space:nowrap">' +
          '<a class="link" href="javascript:void(0)" onclick="UIE.validateElement(' + e.id + ',this)">验证</a> · ' +
          '<a class="link" href="javascript:void(0)" onclick="UIE.openElementModal(' + e.id + ')">改</a> · ' +
          '<a class="link" style="color:#dc2626" href="javascript:void(0)" onclick="UIE.deleteElement(' + e.id + ')">删</a>' +
        '</td></tr>';
    }).join('');
  }

  /* ---------- 事件 ---------- */
  function reloadElList() { loadElements().then(renderRowsIntoTable); }
  function renderRowsIntoTable() {
    var tbody = document.getElementById('uie-rows');
    if (tbody) tbody.innerHTML = renderRows();
  }

  async function onProjectChange(v) {
    S.projectId = parseInt(v, 10); S.selectedPage = 0; S.q = '';
    await reloadAll();
  }
  function onSearch() {
    var v = (document.getElementById('uie-q') || {}).value || '';
    S.q = v.trim();
    reloadElList();
  }
  function selectPage(id) { S.selectedPage = id; render(); }

  /* ---------- 页面树操作 ---------- */
  function pageOptions(selected) {
    var opts = ['<option value="0">（根 / 无父级）</option>'];
    Object.keys(S.flat).forEach(function (id) {
      var n = S.flat[id];
      var label = '';
      var cur = n, depth = 0;
      while (cur) { depth++; var pid = cur.parent_id; cur = S.flat[pid]; }
      for (var i = 0; i < depth; i++) label += '— ';
      opts.push('<option value="' + n.id + '"' + (String(selected) === String(n.id) ? ' selected' : '') + '>' + label + esc(n.name) + '</option>');
    });
    return opts.join('');
  }

  function openPageModal(id, presetParent) {
    var p = id ? S.flat[id] : null;
    var parentSel = p ? p.parent_id || 0 : (presetParent || 0);
    host(
      '<div class="modal-mask" style="display:flex" onclick="if(event.target===this)UIE.closeModal()">' +
        '<div class="modal-card" style="max-width:480px"><h3>' + (p ? '编辑页面 #' + p.id : '新建页面') + '</h3>' +
          '<div class="form-row"><label>页面名称</label><input id="pm-name" class="ipt" value="' + esc(p ? p.name : '') + '"></div>' +
          '<div class="form-row"><label>URL（在线验证用 base_url）</label><input id="pm-url" class="ipt" placeholder="https://..." value="' + esc(p ? p.url : '') + '"></div>' +
          '<div class="form-row"><label>父页面</label><select id="pm-parent" class="ipt">' + pageOptions(parentSel) + '</select></div>' +
          '<div id="pm-msg" class="login-msg"></div>' +
          '<div style="display:flex;gap:10px;margin-top:14px">' +
            '<button class="btn primary" style="flex:1" onclick="UIE.savePage(' + (id || 'null') + ')">保存</button>' +
            '<button class="btn ghost" onclick="UIE.closeModal()">取消</button>' +
          '</div>' +
        '</div></div>'
    );
  }

  async function savePage(id) {
    var body = {
      project_id: S.projectId,
      name: document.getElementById('pm-name').value.trim(),
      url: document.getElementById('pm-url').value.trim(),
      parent_id: parseInt(document.getElementById('pm-parent').value, 10) || 0,
    };
    if (!body.name) { document.getElementById('pm-msg').textContent = '请填写页面名称'; return; }
    try {
      if (id) await api('/api/ui-pages/' + id, { method: 'PUT', body: JSON.stringify(body) });
      else await api('/api/ui-pages', { method: 'POST', body: JSON.stringify(body) });
      closeModal(); await reloadAll();
    } catch (e) { document.getElementById('pm-msg').textContent = e.message; }
  }

  async function deletePage(id) {
    var n = S.flat[id];
    if (!confirm('删除页面「' + (n ? n.name : id) + '」？其子页面将提升为根，归属元素变为未归属。')) return;
    await api('/api/ui-pages/' + id, { method: 'DELETE' });
    if (S.selectedPage === id) S.selectedPage = 0;
    await reloadAll();
  }

  async function movePage(id, dir) {
    var node = S.flat[id];
    if (!node) return;
    var sibs = S.byParent[node.parent_id || 0] || [];
    var idx = sibs.findIndex(function (x) { return x.id === id; });
    var swap = idx + dir;
    if (idx < 0 || swap < 0 || swap >= sibs.length) return;
    var a = sibs[idx], b = sibs[swap];
    // 交换 sort_order；若相等则按位置重排
    var soA = a.sort_order || idx, soB = b.sort_order || swap;
    if (soA === soB) { soA = idx; soB = swap; }
    await api('/api/ui-pages/' + a.id, { method: 'PUT', body: JSON.stringify({ sort_order: soB }) });
    await api('/api/ui-pages/' + b.id, { method: 'PUT', body: JSON.stringify({ sort_order: soA }) });
    await reloadAll();
  }

  /* ---------- 元素操作 ---------- */
  function locatorOptions(sel) {
    return LOCATORS.map(function (l) {
      return '<option value="' + l + '"' + (sel === l ? ' selected' : '') + '>' + l + '</option>';
    }).join('');
  }
  function elemTypeOptions(sel) {
    return ELEMTYPES.map(function (t) {
      return '<option value="' + t + '"' + (sel === t ? ' selected' : '') + '>' + t + '</option>';
    }).join('');
  }
  function pageSelectOptions(sel) {
    var opts = ['<option value="0"' + (String(sel) === '0' ? ' selected' : '') + '>（未归属）</option>'];
    Object.keys(S.flat).forEach(function (id) {
      var n = S.flat[id];
      opts.push('<option value="' + n.id + '"' + (String(sel) === String(n.id) ? ' selected' : '') + '>' + esc(n.name) + '</option>');
    });
    return opts.join('');
  }

  function openElementModal(id) {
    var e = id ? S.elements.find(function (x) { return x.id === id; }) : null;
    if (id && !e) { /* 可能在筛选外，从全量拉一次 */ }
    var cur = e || {
      name: '', element_type: 'button', locator_type: 'css', locator_value: '',
      timeout_ms: 5000, force_actions: [], page_id: S.selectedPage || 0, note: '',
    };
    var faBox = FORCEACTIONS.map(function (f) {
      var on = (cur.force_actions || []).indexOf(f) >= 0 ? ' checked' : '';
      return '<label style="margin-right:14px;font-size:13px"><input type="checkbox" class="uie-fa" value="' + f + '"' + on + '> ' + f + '</label>';
    }).join('');

    host(
      '<div class="modal-mask" style="display:flex" onclick="if(event.target===this)UIE.closeModal()">' +
        '<div class="modal-card" style="max-width:560px"><h3>' + (e ? '编辑元素 #' + e.id : '新建元素') + '</h3>' +
          '<div class="form-row"><label>元素名称</label><input id="em-name" class="ipt" value="' + esc(cur.name) + '"></div>' +
          '<div style="display:flex;gap:10px;flex-wrap:wrap">' +
            '<div class="form-row" style="flex:1"><label>所属页面</label><select id="em-page" class="ipt">' + pageSelectOptions(cur.page_id) + '</select></div>' +
            '<div class="form-row" style="flex:1"><label>元素类型</label><select id="em-type" class="ipt">' + elemTypeOptions(cur.element_type) + '</select></div>' +
          '</div>' +
          '<div style="display:flex;gap:10px;flex-wrap:wrap">' +
            '<div class="form-row" style="flex:1"><label>定位策略</label><select id="em-lt" class="ipt">' + locatorOptions(cur.locator_type) + '</select></div>' +
            '<div class="form-row" style="flex:1"><label>超时 (ms)</label><input id="em-to" class="ipt" type="number" value="' + (cur.timeout_ms || 5000) + '"></div>' +
          '</div>' +
          '<div class="form-row"><label>定位值</label><input id="em-lv" class="ipt" value="' + esc(cur.locator_value) + '" placeholder="如 #login / .btn / //button[@id=...] / 文本"></div>' +
          '<div class="form-row"><label>强制操作</label><div>' + faBox + '</div></div>' +
          '<div class="form-row"><label>备注</label><input id="em-note" class="ipt" value="' + esc(cur.note || '') + '"></div>' +
          '<div id="em-msg" class="login-msg"></div>' +
          '<div style="display:flex;gap:10px;margin-top:14px">' +
            '<button class="btn primary" style="flex:1" onclick="UIE.saveElement(' + (id || 'null') + ')">保存</button>' +
            '<button class="btn ghost" onclick="UIE.closeModal()">取消</button>' +
          '</div>' +
        '</div></div>'
    );
  }

  async function saveElement(id) {
    var fas = [].slice.call(document.querySelectorAll('.uie-fa:checked')).map(function (c) { return c.value; });
    var body = {
      project_id: S.projectId,
      name: document.getElementById('em-name').value.trim(),
      page_id: parseInt(document.getElementById('em-page').value, 10) || 0,
      element_type: document.getElementById('em-type').value,
      locator_type: document.getElementById('em-lt').value,
      locator_value: document.getElementById('em-lv').value.trim(),
      timeout_ms: parseInt(document.getElementById('em-to').value, 10) || 5000,
      force_actions: fas,
      note: document.getElementById('em-note').value.trim(),
    };
    if (!body.name) { document.getElementById('em-msg').textContent = '请填写元素名称'; return; }
    if (!body.locator_value) { document.getElementById('em-msg').textContent = '请填写定位值'; return; }
    try {
      if (id) await api('/api/ui-elements/' + id, { method: 'PUT', body: JSON.stringify(body) });
      else await api('/api/ui-elements', { method: 'POST', body: JSON.stringify(body) });
      closeModal(); await reloadElList();
    } catch (e) { document.getElementById('em-msg').textContent = e.message; }
  }

  async function deleteElement(id) {
    if (!confirm('确认删除该元素？引用它的用例将失效。')) return;
    await api('/api/ui-elements/' + id, { method: 'DELETE' });
    await reloadElList();
  }

  async function validateElement(id, btn) {
    var old = btn.textContent; btn.textContent = '验证中…'; btn.disabled = true;
    try {
      var r = await api('/api/ui-elements/' + id + '/validate', { method: 'POST' });
      if (r.degraded) {
        alert('⚠ ' + r.reason + '\n（ui_service 未启动，在线验证不可用；请启动 ui_service 后重试）');
      } else if (r.ok) {
        alert('✅ 验证通过：元素存在且可见' + (r.duration_ms != null ? '（' + r.duration_ms + 'ms）' : ''));
      } else {
        alert('❌ 验证失败：' + (r.reason || r.status || '未知'));
      }
      await reloadElList();
    } catch (e) {
      alert('验证请求失败：' + e.message);
    } finally {
      btn.textContent = old; btn.disabled = false;
    }
  }

  /* ---------- 批量导入 ---------- */
  function openImportModal() {
    host(
      '<div class="modal-mask" style="display:flex" onclick="if(event.target===this)UIE.closeModal()">' +
        '<div class="modal-card" style="max-width:640px"><h3>批量导入元素</h3>' +
          '<p class="hint" style="margin:4px 0 10px">粘贴 JSON 数组，每项：{name, element_type, locator_type, locator_value, [page_id], [timeout_ms], [force_actions], [note]}</p>' +
          '<div class="form-row"><label>归属页面（可被单项 page_id 覆盖）</label><select id="im-page" class="ipt">' + pageSelectOptions(S.selectedPage || 0) + '</select></div>' +
          '<textarea id="im-json" class="ipt" rows="10" placeholder=\'[\n  {"name":"登录按钮","element_type":"button","locator_type":"css","locator_value":"#login-btn"},\n  {"name":"用户名输入","element_type":"input","locator_type":"label","locator_value":"用户名"}\n]\' style="font-family:monospace;font-size:12px"></textarea>' +
          '<div id="im-msg" class="login-msg"></div>' +
          '<div style="display:flex;gap:10px;margin-top:14px">' +
            '<button class="btn primary" style="flex:1" onclick="UIE.doImport()">导入</button>' +
            '<button class="btn ghost" onclick="UIE.closeModal()">取消</button>' +
          '</div>' +
        '</div></div>'
    );
  }

  async function doImport() {
    var msg = document.getElementById('im-msg');
    var text = document.getElementById('im-json').value.trim();
    var items;
    try { items = JSON.parse(text); } catch (e) { msg.textContent = 'JSON 解析失败：' + e.message; return; }
    if (!Array.isArray(items) || !items.length) { msg.textContent = '请提供非空数组'; return; }
    var body = { project_id: S.projectId, page_id: parseInt(document.getElementById('im-page').value, 10) || 0, items: items };
    try {
      var r = await api('/api/ui-elements/batch', { method: 'POST', body: JSON.stringify(body) });
      msg.textContent = '导入完成：成功 ' + r.created + ' 条' + (r.skipped ? '，跳过 ' + r.skipped + ' 条（字段缺失或非法）' : '');
      setTimeout(function () { closeModal(); reloadElList(); }, 900);
    } catch (e) { msg.textContent = '导入失败：' + e.message; }
  }

  /* ---------- 工具 ---------- */
  function host(html) {
    document.getElementById('uie-modal-host').innerHTML = html;
  }
  function closeModal() {
    document.getElementById('uie-modal-host').innerHTML = '';
  }

  window.UIE = {
    init: init, onProjectChange: onProjectChange, onSearch: onSearch, selectPage: selectPage,
    openPageModal: openPageModal, savePage: savePage, deletePage: deletePage, movePage: movePage,
    openElementModal: openElementModal, saveElement: saveElement, deleteElement: deleteElement,
    validateElement: validateElement, openImportModal: openImportModal, doImport: doImport,
    closeModal: closeModal,
  };

  window.PAGES = window.PAGES || {};
  window.PAGES['ui-elements'] = function (parts, el) { init(parts, el); };
})();
