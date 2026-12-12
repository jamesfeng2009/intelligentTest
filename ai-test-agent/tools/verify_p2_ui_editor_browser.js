/* R14-03：真实 Chromium 验证 UI 步骤添加、删除、排序和保存重开。 */
const { chromium } = require('../ui_service/node_modules/playwright');
const fs = require('fs');

const base = process.env.R14_WEB_BASE;
const outDir = process.env.R14_OUT_DIR;
const checks = [];
const errors = [];
function ok(name, cond, detail = '') {
  if (!cond) throw new Error(`${name}: ${detail}`);
  checks.push(name);
  console.log(`  ok - ${name}`);
}

(async () => {
  const browser = await chromium.launch({ headless: true });
  const page = await browser.newPage({ viewport: { width: 1500, height: 1050 } });
  page.on('pageerror', e => errors.push('pageerror: ' + e.message));
  page.on('console', m => {
    if (m.type() === 'error' && !m.text().includes('favicon.ico')) errors.push('console: ' + m.text());
  });
  page.on('response', r => {
    if (r.url().includes('/api/') && r.status() >= 500) errors.push(`HTTP ${r.status()} ${r.url()}`);
  });
  page.on('dialog', async d => { throw new Error('unexpected dialog: ' + d.message()); });
  let caseId;
  try {
    await page.goto(base, { waitUntil: 'networkidle' });
    await page.fill('#login-user', 'admin');
    await page.fill('#login-pass', '123456');
    await page.click('button[onclick="App.login()"]');
    await page.waitForSelector('#app-view', { state: 'visible' });

    const created = await page.evaluate(async () => {
      const token = localStorage.getItem('at_token');
      const h = { 'Content-Type': 'application/json', Authorization: 'Bearer ' + token };
      async function req(path, body, method) {
        const r = await fetch(path, { method: method || (body ? 'POST' : 'GET'), headers: h, body: body ? JSON.stringify(body) : undefined });
        if (!r.ok) throw new Error(`${path}: ${r.status} ${await r.text()}`);
        return r.status === 204 ? null : r.json();
      }
      const project = await req('/api/projects', { name: 'R14-UI-EDITOR' });
      const mk = (seq, value) => ({ seq, action: 'input',
        target: { element_id: null, locator_type: 'css', locator_value: value },
        params: { value }, assert: null, timeout_ms: 10000, on_fail: 'abort', extract: null });
      const uiCase = await req('/api/ui-cases', { project_id: project.id, name: '步骤结构编辑',
        browser: 'chromium', variables: {}, steps: [mk(1, '#first'), mk(2, '#second')] });
      return { pid: project.id, caseId: uiCase.id };
    });
    caseId = created.caseId;

    await page.goto(base + '/#/ui-cases', { waitUntil: 'networkidle' });
    await page.waitForSelector('#uc-list .link');
    await page.click(`#uc-list .link[data-id="${caseId}"]`);
    await page.waitForSelector('#cd-steps .card');
    const locators = () => page.$$eval('#cd-steps .cd-lv', xs => xs.map(x => x.value));
    ok('初始两步按顺序渲染', JSON.stringify(await locators()) === JSON.stringify(['#first', '#second']));

    await page.click('#cd-add-step');
    await page.waitForFunction(() => document.querySelectorAll('#cd-steps .card').length === 3);
    ok('添加步骤 2→3 且保留已有定位值', JSON.stringify(await locators()) === JSON.stringify(['#first', '#second', '']));
    const third = page.locator('#cd-steps .card').nth(2);
    await third.locator('.cd-lv').fill('#third');
    await third.locator('.cd-params').fill('{"value":"third"}');

    await page.locator('#cd-steps .card').nth(1).locator('.cd-up').click();
    await page.waitForFunction(() => document.querySelectorAll('#cd-steps .card').length === 3);
    let now = await locators();
    ok('上移交换步骤且不被旧 DOM 撤销', JSON.stringify(now) === JSON.stringify(['#second', '#first', '#third']), now);

    await page.locator('#cd-steps .card').nth(0).locator('.cd-down').click();
    now = await locators();
    ok('下移恢复顺序', JSON.stringify(now) === JSON.stringify(['#first', '#second', '#third']), now);

    await page.locator('#cd-steps .card').nth(1).locator('.cd-del').click();
    await page.waitForFunction(() => document.querySelectorAll('#cd-steps .card').length === 2);
    now = await locators();
    ok('删除步骤 3→2 且保留剩余顺序', JSON.stringify(now) === JSON.stringify(['#first', '#third']), now);

    await page.click('#cd-save');
    await page.waitForFunction(() => document.querySelector('#cd-version')?.textContent.includes('v2'));
    const apiSaved = await page.evaluate(async id => {
      const token = localStorage.getItem('at_token');
      const r = await fetch('/api/ui-cases/' + id, { headers: { Authorization: 'Bearer ' + token } });
      if (!r.ok) throw new Error(await r.text());
      return r.json();
    }, caseId);
    const saved = apiSaved.steps.map(s => s.target.locator_value);
    ok('保存后 API 步骤数、顺序和 seq 正确', JSON.stringify(saved) === JSON.stringify(['#first', '#third']) &&
      apiSaved.steps.map(s => s.seq).join(',') === '1,2', saved);

    await page.click(`#uc-list .link[data-id="${caseId}"]`);
    await page.waitForSelector('#cd-steps .card');
    ok('重新打开后结构仍持久化', JSON.stringify(await locators()) === JSON.stringify(['#first', '#third']));
    await page.screenshot({ path: `${outDir}/ui_step_editor.png`, fullPage: true });
    ok('无未处理 pageerror/console/5xx', errors.length === 0, errors.join('\n'));
    fs.writeFileSync(`${outDir}/ui_editor_checks.json`, JSON.stringify({
      result: 'pass', checks, errors, case_id: caseId, project_id: created.pid,
      note: '真实 Chromium；favicon.ico 404 噪声按既有基线排除。',
    }, null, 2));
    console.log(`R14 UI EDITOR PASS: ${checks.length} checks`);
  } catch (e) {
    fs.writeFileSync(`${outDir}/ui_editor_checks.json`, JSON.stringify({ result: 'fail', checks, errors, error: e.stack }, null, 2));
    await page.screenshot({ path: `${outDir}/ui_step_editor_failure.png`, fullPage: true }).catch(() => {});
    throw e;
  } finally {
    await browser.close();
  }
})();
