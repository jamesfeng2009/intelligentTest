/* P1-06 TR-6.5 真实 Chromium 调度页走查；由 verify_p1_scheduler_browser.py 启动。 */
const { chromium } = require('../ui_service/node_modules/playwright');

const base = process.env.P1_WEB_BASE;
const shotDir = process.env.P1_SHOT_DIR;
const checks = [];
const errors = [];
const dialogs = [];
let dialogWaiters = [];
function waitDialog(pattern, timeout = 30000) {
  const found = dialogs.find(x => pattern.test(x));
  if (found) return Promise.resolve(found);
  return new Promise((resolve, reject) => {
    const waiter = { pattern, resolve, timer: null };
    waiter.timer = setTimeout(() => {
      dialogWaiters = dialogWaiters.filter(x => x !== waiter);
      reject(new Error(`dialog timeout: ${pattern}; observed=${JSON.stringify(dialogs)}`));
    }, timeout);
    dialogWaiters.push(waiter);
  });
}

function ok(name, cond, detail = '') {
  if (!cond) throw new Error(`${name}: ${detail}`);
  checks.push(name);
  console.log(`  ok - ${name}`);
}

(async () => {
  const browser = await chromium.launch({ headless: true });
  const page = await browser.newPage({ viewport: { width: 1500, height: 1000 } });
  await page.addInitScript(demoBase => { window.__DEMO_BASE__ = demoBase; }, process.env.P1_DEMO_BASE);
  page.on('pageerror', e => errors.push('pageerror: ' + e.message));
  page.on('console', m => {
    if (m.type() === 'error') errors.push('console: ' + m.text());
  });
  page.on('response', r => {
    if (r.url().includes('/api/') && r.status() >= 500) errors.push(`HTTP ${r.status()} ${r.url()}`);
  });
  page.on('dialog', async d => {
    const message = d.message();
    dialogs.push(message);
    for (const w of [...dialogWaiters]) {
      if (w.pattern.test(message)) {
        clearTimeout(w.timer);
        dialogWaiters = dialogWaiters.filter(x => x !== w);
        w.resolve(message);
      }
    }
    await d.accept();
  });

  try {
    await page.goto(base, { waitUntil: 'networkidle' });
    await page.fill('#login-user', 'admin');
    await page.fill('#login-pass', '123456');
    await page.click('button[onclick="App.login()"]');
    await page.waitForSelector('#app-view', { state: 'visible' });

    const assets = await page.evaluate(async () => {
      const token = localStorage.getItem('at_token');
      const h = { 'Content-Type': 'application/json', Authorization: 'Bearer ' + token };
      async function req(path, body) {
        const r = await fetch(path, { method: body ? 'POST' : 'GET', headers: h, body: body ? JSON.stringify(body) : undefined });
        if (!r.ok) throw new Error(`${path}: ${r.status} ${await r.text()}`);
        return r.json();
      }
      const project = await req('/api/projects', { name: 'P1调度浏览器' });
      const env = await req('/api/api-environments', { project_id: project.id, name: 'demo', base_url: window.__DEMO_BASE__ });
      const makeCase = async (name, expected) => req('/api/api-cases', {
        project_id: project.id, name, environment_id: env.id, status: 'enabled', reviewed_by: 'qa',
        steps: [{ type: 'request', name: 'products', method: 'GET', path: '/api/v1/products',
          assertions: [{ target: 'status_code', comparator: 'equals', expected }] }],
      });
      const passCase = await makeCase('pass', 200);
      const failCase = await makeCase('fail', 500);
      const suite = async (name, c) => req('/api/api-suites', { project_id: project.id, name,
        environment_id: env.id, cases: [{ case_id: c.id, sort_order: 0 }] });
      return { pid: project.id, env: env.id, passSuite: (await suite('UI-pass-suite', passCase)).id,
        failSuite: (await suite('UI-fail-suite', failCase)).id };
    });

    await page.goto(base + '/#/schedules');
    await page.waitForSelector('button:has-text("+ 新建定时任务")');
    ok('调度页加载且无前端初始化异常', await page.locator('#sch-body').isVisible());

    await page.click('button:has-text("+ 新建定时任务")');
    await page.fill('#sc-name', '浏览器真实回归');
    await page.selectOption('#sc-proj', String(assets.pid));
    await page.selectOption('#sc-tt', 'api_suite');
    await page.waitForFunction(() => document.querySelector('#sc-tid option[value]:not([value="0"])'));
    await page.selectOption('#sc-tid', String(assets.passSuite));
    await page.fill('#sc-cron', '*/5 * * * *');
    await page.selectOption('#sc-reentry', 'skip');
    await page.click('button:has-text("解析最近 5 次执行时间")');
    await page.waitForFunction(() => document.querySelectorAll('#sc-preview .mono').length === 5);
    ok('cron 预览返回 5 个真实未来时间', await page.locator('#sc-preview .mono').count() === 5);
    await page.screenshot({ path: `${shotDir}/01-create.png`, fullPage: true });
    await page.click('button[onclick="SchedPage.save(0)"]');
    await page.waitForFunction(() => document.getElementById('sch-modal')?.innerHTML === '', { timeout: 15000 });
    const row = page.locator('tbody tr', { hasText: '浏览器真实回归' });
    await row.waitFor();
    ok('新建调度出现在列表并显示启用中', (await row.innerText()).includes('启用中'));

    await row.locator('button:has-text("立即执行")').click();
    const runDialog = await waitDialog(/调度 #\d+：通过/);
    await page.waitForTimeout(300);
    const scheduleRunId = Number(runDialog.match(/调度 #(\d+)/)[1]);
    await row.locator('button:has-text("历史")').click();
    await page.waitForSelector(`.sch-history-row:has-text("#${scheduleRunId}")`);
    await page.waitForFunction(id => [...document.querySelectorAll('.sch-history-row')]
      .find(x => x.innerText.includes(`#${id}`))?.dataset.runStatus === 'success', scheduleRunId);
    const historyText = await page.locator('#sch-history-body').innerText();
    ok('真实套件执行后历史显示通过、HTTP 200、run 与 exit 0，alert 含 run',
      runDialog.includes('run #') && historyText.includes('通过') && historyText.includes('200') &&
      historyText.includes('run #') && historyText.includes('passed / exit 0'), historyText);
    await page.screenshot({ path: `${shotDir}/02-history.png`, fullPage: true });
    await page.click('button[onclick="SchedPage.closeModal()"]');

    await row.locator('button:has-text("停用")').click();
    await page.waitForFunction(() => {
      const tr = [...document.querySelectorAll('tbody tr')].find(x => x.innerText.includes('浏览器真实回归'));
      return tr && tr.innerText.includes('已停用') && tr.querySelector('button')?.innerText === '启用';
    });
    ok('停用后列表显示已停用且可重新启用', true);
    await row.locator('button:has-text("启用")').click();
    await page.waitForFunction(() => {
      const tr = [...document.querySelectorAll('tbody tr')].find(x => x.innerText.includes('浏览器真实回归'));
      return tr && tr.innerText.includes('启用中');
    });
    ok('恢复后重新启用并显示下次执行时间', (await row.innerText()).includes('*/5 * * * *'));

    await row.locator('button:has-text("编辑")').click();
    await page.waitForSelector('#sc-reentry');
    await page.selectOption('#sc-reentry', 'queue');
    await page.click('button[onclick^="SchedPage.save("]');
    await page.waitForFunction(() => document.getElementById('sch-modal')?.innerHTML === '', { timeout: 15000 });
    const savedParams = await page.evaluate(async (pid) => {
      const token = localStorage.getItem('at_token');
      const list = await (await fetch('/api/schedules?project_id=' + pid,
        { headers: { Authorization: 'Bearer ' + token } })).json();
      return list.find(x => x.name === '浏览器真实回归');
    }, assets.pid);
    ok('编辑保存 queue 重入策略并持久化', savedParams.reentry_policy === 'queue', savedParams);

    // 失败/阻断历史用真实 API 创建配置错误目标，再由 UI 执行与查看。
    const blocked = await page.evaluate(async ({ pid, env, suiteId }) => {
      const token = localStorage.getItem('at_token');
      const h = { 'Content-Type': 'application/json', Authorization: 'Bearer ' + token };
      const r = await fetch('/api/schedules', { method: 'POST', headers: h, body: JSON.stringify({
        project_id: pid, name: '浏览器阻断历史', target_type: 'api_suite', target_id: suiteId,
        cron: '0 9 * * *', params: { environment_id: env },
      }) });
      if (!r.ok) throw new Error(await r.text());
      return r.json();
    }, { pid: assets.pid, env: assets.env, suiteId: assets.failSuite });
    await page.evaluate(() => SchedPage.reload());
    const blockedRow = page.locator('tbody tr', { hasText: '浏览器阻断历史' });
    await blockedRow.waitFor();
    await blockedRow.locator('button:has-text("立即执行")').click();
    await waitDialog(/调度 #\d+：(失败|阻断)/);
    await blockedRow.locator('button:has-text("历史")').click();
    await page.waitForSelector('.sch-history-row');
    await page.waitForFunction(() => ['failed', 'blocked'].includes(document.querySelector('.sch-history-row')?.dataset.runStatus));
    const failureText = await page.locator('#sch-history-body').innerText();
    ok('真实断言失败在历史显示 failed/exit 1，不伪装成功',
      failureText.includes('failed') && failureText.includes('exit 1'), failureText);
    ok('历史尝试次数与原因可见', /1 \/ 200/.test(failureText) &&
      failureText.includes('assertion_failed') && failureText.includes('断言失败'), failureText);
    await page.screenshot({ path: `${shotDir}/03-failure-history.png`, fullPage: true });

    ok('无 JavaScript pageerror/console error/5xx', errors.length === 0, errors.join('\n'));
    console.log(`\nP1 SCHEDULER BROWSER VERIFY: ${checks.length} passed, 0 failed`);
  } finally {
    await browser.close();
  }
})().catch(e => { console.error(e.stack || e); process.exit(1); });
