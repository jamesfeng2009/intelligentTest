/* P0-07/P0-10 真实 Chromium 走查。由 verify_p0_browser.py 启动服务后调用。 */
const { chromium } = require('../ui_service/node_modules/playwright');
const fs = require('fs');

const base = process.env.P0_WEB_BASE;
const shotDir = process.env.P0_SHOT_DIR;
const specPath = process.env.P0_SPEC_PATH;
const projectName = '浏览器验收项目';
const checks = [];
const errors = [];
const dialogMessages = [];

function ok(name, cond, detail = '') {
  if (!cond) throw new Error(`${name}: ${detail}`);
  checks.push(name);
  console.log(`  ok - ${name}`);
}

let page = null;
(async () => {
  const browser = await chromium.launch({ headless: true });
  page = await browser.newPage({ viewport: { width: 1500, height: 1000 } });
  await page.addInitScript(demoBase => { window.__DEMO_BASE__ = demoBase; }, process.env.P0_DEMO_BASE);
  page.on('pageerror', e => errors.push('pageerror: ' + e.message));
  page.on('console', m => {
    // 负向提交的 409 已由页面 #tw-msg 明确断言；Chromium 仍会输出网络错误控制台消息。
    if (m.type() === 'error' && !(m.text().includes('409 (Conflict)') && m.location().url.includes('/api/tasks')))
      errors.push('console: ' + m.text());
  });
  page.on('response', r => {
    if (r.url().includes('/api/') && r.status() >= 500) errors.push(`HTTP ${r.status()} ${r.url()}`);
    // 4xx 校验响应会被浏览器记为 console error；由负向用例显式断言，不算未预期异常。
  });
  page.on('dialog', async d => {
    dialogMessages.push(d.message());
    if (d.message().includes('确认运行')) await d.accept();
    else if (d.message().includes('已保存草稿')) await d.accept();
    else await d.accept();
  });

  await page.goto(base, { waitUntil: 'networkidle' });
  await page.fill('#login-user', 'admin');
  await page.fill('#login-pass', '123456');
  await page.click('button[onclick="App.login()"]');
  await page.waitForSelector('#app-view', { state: 'visible' });
  ok('登录进入主界面', await page.locator('#app-view').isVisible());

  // 先通过真实 UI 创建项目（项目页）。
  await page.goto(base + '/#/projects');
  await page.waitForTimeout(700);
  const hasNew = await page.locator('button:has-text("新建项目")').count();
  if (hasNew) {
    await page.click('button:has-text("新建项目")');
    const inputs = page.locator('.modal input:visible, .mask input:visible');
    if (await inputs.count()) {
      await inputs.first().fill(projectName);
      const confirm = page.locator('button:has-text("确定"), button:has-text("保存"), button:has-text("创建")').last();
      await confirm.click();
      await page.waitForTimeout(600);
    }
  }
  // 若项目 UI 结构不同，使用页面已认证 fetch 调真实 API 创建，后续配置仍全部走 UI。
  const pid = await page.evaluate(async (name) => {
    const token = localStorage.getItem('at_token');
    let list = await (await fetch('/api/projects', { headers: { Authorization: 'Bearer ' + token } })).json();
    let p = list.find(x => x.name === name);
    if (!p) {
      const r = await fetch('/api/projects', { method: 'POST', headers: { 'Content-Type': 'application/json', Authorization: 'Bearer ' + token }, body: JSON.stringify({ name }) });
      if (!r.ok) throw new Error(await r.text());
      p = await r.json();
    }
    return p.id;
  }, projectName);
  ok('项目已创建/选择', pid > 0);

  // 环境通过真实 API 准备（页面没有独立新建表单），随后在 UI 中选择并验证。
  const env = await page.evaluate(async (pid) => {
    const token = localStorage.getItem('at_token');
    const h = { 'Content-Type': 'application/json', Authorization: 'Bearer ' + token };
    const list = await (await fetch('/api/api-environments?project_id=' + pid, { headers: h })).json();
    let e = list[0];
    if (!e) {
      const r = await fetch('/api/api-environments', { method: 'POST', headers: h, body: JSON.stringify({ project_id: pid, name: '本地 demo', base_url: window.__DEMO_BASE__, is_default: true }) });
      if (!r.ok) throw new Error(await r.text());
      e = await r.json();
    }
    return e;
  }, pid);

  await page.goto(base + '/#/api-cases');
  await page.waitForSelector('#ac-project');
  await page.fill('#ac-project', String(pid));
  await page.click('button:has-text("切换/刷新")');
  await page.waitForTimeout(700);
  ok('API 用例页按项目加载', await page.locator('#ac-project').inputValue() === String(pid));
  await page.screenshot({ path: `${shotDir}/01-cases.png`, fullPage: true });

  // AI 生成：上传真实 OpenAPI，选择登录接口，生成并入库。
  await page.click('button:has-text("AI 生成")');
  await page.setInputFiles('#ac-spec-file', specPath);
  await page.click('button:has-text("解析/保存规格")');
  await page.waitForFunction(() => document.querySelectorAll('.ac-ep-check').length > 0);
  const endpointChecks = page.locator('.ac-ep-check');
  for (let i = 0; i < await endpointChecks.count(); i++) await endpointChecks.nth(i).uncheck();
  const loginCheck = page.locator('.ac-ep-check[value="POST /api/v1/login"]');
  await loginCheck.check();
  await page.selectOption('#ac-gen-env', String(env.id));
  await page.check('#ac-gen-write');
  await page.click('button:has-text("生成候选（不执行）")');
  await page.waitForSelector('.ac-gen-check', { timeout: 90000 });
  const batchText = await page.locator('text=/model=MockLLM/').first().innerText();
  ok('生成请求绑定规格且明确 MockLLM', batchText.includes('spec=#') && batchText.includes('MockLLM'), batchText);
  ok('MockLLM 候选生成并展示（非真实模型质量）', await page.locator('.ac-gen-check').count() >= 1);
  await page.screenshot({ path: `${shotDir}/02-generated.png`, fullPage: true });
  await page.click('button:has-text("将选中项保存为草稿")');
  await page.waitForTimeout(1000);

  await page.click('button:has-text("用例与试跑")');
  await page.waitForTimeout(500);
  const row = page.locator('tbody tr', { hasText: '_normal' }).first();
  await row.click();
  await page.waitForSelector('#ac-steps');
  ok('候选已入库为 draft', await page.inputValue('#ac-status') === 'draft');
  // 确保请求体包含 demo 登录账号；Mock 转换可能仅生成断言而无 body。
  await page.evaluate(() => {
    const el = document.getElementById('ac-steps');
    const steps = JSON.parse(el.value);
    for (const s of steps) {
      if ((s.path || '').includes('/login')) {
        s.body = { username: 'admin', password: '123456' };
        s.extractors = [{ name: 'token', from: 'body', path: '$.token' }];
      }
    }
    el.value = JSON.stringify(steps, null, 2);
  });
  await page.click('button:has-text("保存")');
  await page.waitForFunction(() => document.querySelector('#ac-msg')?.textContent.includes('已保存'));
  const reviewer = await page.inputValue('#ac-reviewer');
  if (reviewer !== 'admin') throw new Error(`评审人应固定为当前登录账号 admin，实际=${reviewer}`);
  await page.selectOption('#ac-status', 'enabled');
  await page.click('button:has-text("保存")');
  await page.waitForTimeout(600);
  ok('人工评审后启用', await page.inputValue('#ac-status') === 'enabled');
  await page.click('button:has-text("保存并运行")');
  await page.waitForSelector('.card h3:has-text("执行结果")', { timeout: 60000 });
  const evidenceText = await page.locator('h3:has-text("执行结果")').locator('..').innerText();
  ok('真实 HTTP 试跑通过并显示证据', evidenceText.includes('passed') && /通过\s*1\/1/.test(evidenceText), evidenceText.slice(0, 500));
  ok('证据不回显提取 token 明文', !evidenceText.includes('used_default') && !/[a-f0-9]{32}/.test(evidenceText));
  await page.screenshot({ path: `${shotDir}/03-run.png`, fullPage: true });

  // 套件：选择已启用登录用例，创建并真实运行。
  await page.click('button:has-text("API 套件")');
  await page.waitForSelector('#ac-suite-cases');
  const option = page.locator('#ac-suite-cases option', { hasText: '_normal' }).first();
  const caseValue = await option.getAttribute('value');
  await page.selectOption('#ac-suite-cases', [caseValue]);
  await page.selectOption('#ac-suite-env', String(env.id));
  await page.click('button:has-text("创建套件")');
  await page.waitForSelector('tbody tr:has-text("回归套件")', { timeout: 30000 });
  const suiteRow = page.locator('tbody tr', { hasText: '回归套件' }).first();
  await suiteRow.locator('button:has-text("运行")').click();
  await page.waitForSelector('#ac-suite-result h3:has-text("执行结果")', { timeout: 60000 });
  const suiteText = await page.locator('#ac-suite-result').innerText();
  ok('套件经 UI 创建并运行通过', suiteText.includes('passed') && /通过\s*1\/1/.test(suiteText), suiteText.slice(0, 700));
  await page.screenshot({ path: `${shotDir}/04-suite.png`, fullPage: true });

  // 任务向导：项目/规格/环境/范围真实联动并提交。
  const otherPid = await page.evaluate(async () => {
    const token = localStorage.getItem('at_token');
    const h = { 'Content-Type': 'application/json', Authorization: 'Bearer ' + token };
    const r = await fetch('/api/projects', { method: 'POST', headers: h, body: JSON.stringify({ name: '浏览器空项目' }) });
    return (await r.json()).id;
  });
  await page.goto(base + '/#/tasks/new');
  await page.waitForSelector('#tw-proj');
  await page.selectOption('#tw-type', 'api');
  await page.waitForTimeout(300);
  await page.fill('#tw-base-url', 'http://should-be-cleared.invalid');
  await page.selectOption('#tw-proj', String(otherPid));
  await page.waitForTimeout(700);
  ok('切换项目清空旧规格/环境/BaseURL', await page.locator('#tw-spec option').count() === 1 &&
     await page.locator('#tw-env option').count() === 1 && await page.inputValue('#tw-base-url') === '' &&
     await page.locator('.tw-ep-check').count() === 0);
  await page.selectOption('#tw-proj', String(pid));
  await page.waitForTimeout(700);
  const specOptions = await page.locator('#tw-spec option').count();
  ok('任务向导加载该项目规格', specOptions >= 2);
  await page.selectOption('#tw-env', String(env.id));
  await page.selectOption('#tw-spec', { index: 1 });
  await page.waitForTimeout(500);
  const taskEndpointCount = await page.locator('.tw-ep-check:checked').count();
  ok('任务向导加载接口范围', taskEndpointCount >= 1);
  await page.fill('#tw-title', '浏览器提交 API 任务');
  await page.click('button:has-text("提交任务（异步执行）")');
  await page.waitForFunction(() => document.querySelector('#tw-msg')?.textContent.includes('确认'), { timeout: 30000 });
  ok('写范围未确认时拒绝且保留输入', (await page.locator('#tw-msg').innerText()).includes('confirm_write_scope') &&
     await page.inputValue('#tw-title') === '浏览器提交 API 任务' &&
     await page.locator('.tw-ep-check:checked').count() === taskEndpointCount);
  await page.check('#tw-confirm-write');
  await page.click('button:has-text("提交任务（异步执行）")');
  await page.waitForFunction(() => document.querySelector('#tw-msg')?.textContent.includes('任务 #'), { timeout: 30000 });
  const taskMsg = await page.locator('#tw-msg').innerText();
  const taskId = Number(taskMsg.match(/任务 #(\d+)/)?.[1] || 0);
  ok('确认写范围后任务向导提交成功', taskId > 0, taskMsg);

  await page.goto(base + `/#/task/${taskId}`);
  await page.waitForTimeout(1200);
  ok('任务详情可打开且无前端异常', await page.locator('#content').innerText().then(t => t.length > 100));
  await page.screenshot({ path: `${shotDir}/05-task.png`, fullPage: true });

  // 调度：真实选择 API 套件，保存并立即通过 HTTP 回调执行。
  await page.goto(base + '/#/schedules');
  await page.waitForSelector('button:has-text("新建定时任务")');
  await page.click('button:has-text("新建定时任务")');
  await page.selectOption('#sc-proj', String(pid));
  await page.selectOption('#sc-tt', 'api_suite');
  await page.waitForFunction(() => document.querySelectorAll('#sc-tid option').length > 1);
  const suiteValue = await page.locator('#sc-tid option', { hasText: '回归套件' }).first().getAttribute('value');
  await page.selectOption('#sc-tid', suiteValue);
  await page.fill('#sc-name', '浏览器夜间回归');
  await page.fill('#sc-cron', '0 9 * * *');
  await page.fill('#sc-params', '{"timeout_seconds":30}');
  await page.click('button:has-text("保存")');
  await page.waitForSelector('tr:has-text("浏览器夜间回归")');
  const schedRow = page.locator('tr', { hasText: '浏览器夜间回归' }).first();
  await schedRow.locator('button:has-text("立即执行")').click();
  await page.waitForFunction(() => document.querySelector('tr a[href^="#/runs/"]')?.textContent.includes('run #'), { timeout: 60000 });
  await page.waitForSelector('tr:has-text("浏览器夜间回归") a[href^="#/runs/"]');
  const schedText = await page.locator('tr', { hasText: '浏览器夜间回归' }).first().innerText();
  ok('页面配置并立即运行 API 套件，保存 run/gate', schedText.includes('run #') && schedText.includes('passed'), schedText);
  await page.screenshot({ path: `${shotDir}/06-schedule.png`, fullPage: true });

  ok('无 JavaScript console/page error', errors.length === 0, errors.join('\n'));
  fs.writeFileSync(`${shotDir}/checks.json`, JSON.stringify({ checks, errors, pid, taskId }, null, 2));
  await browser.close();
})().catch(async e => {
  console.error('BROWSER VERIFY FAILED:', e.stack);
  console.error('Browser errors:', errors);
  try { if (page) await page.screenshot({ path: `${shotDir}/failure.png`, fullPage: true }); } catch (_) {}
  process.exit(1);
});
