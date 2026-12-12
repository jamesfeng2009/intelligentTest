// UI 编排步骤执行器（Playwright 主引擎 + Selenium 第二引擎 + 模拟降级）
//
// 证据统一约定（与 web/routers/evidence.py 的 steps 字段对齐）：
//   {
//     status: 'success' | 'failed' | 'error' | 'degraded' | 'selenium_unavailable',
//     steps: [{ seq, name, status: 'passed'|'failed', logs:[], screenshot:<abs path>,
//               video:<abs path|null>, trace:<abs path|null>, duration_ms, error, extracted?:{var:value} }],
//     logs: [], screenshots: [<abs paths>], video: <abs path|null>, trace: <abs path|null>,
//     engine: 'playwright'|'selenium'|'simulated', duration_ms, simulated?: bool
//   }
//
// 三级超时：导航超时(30s) / 动作定位超时(15s) / 步骤总超时(step.timeout_ms，默认10s)。

const fs = require('fs');
const path = require('path');
const os = require('os');
const { execFileSync } = require('child_process');

const EVIDENCE_ROOT = path.join(__dirname, '.evidence');

// ------------------------------------------------------------------ 工具

function ensureDir(p) { fs.mkdirSync(p, { recursive: true }); }

function esc(s) { return String(s == null ? '' : s); }

// 三级超时决策（与 web/uiengine.decide_timeouts 对齐）
function decideTimeouts(step) {
  const nav = 30000;
  const action = 15000;
  let stepCap = parseInt((step && step.timeout_ms) || 10000, 10) || 10000;
  stepCap = Math.max(500, stepCap);
  if (stepCap < action) stepCap = action;
  return { navigation: nav, action, step: stepCap };
}

// Playwright 定位器（与 web/uiengine.locator_to_pw 对齐）
function pwLocator(page, target) {
  const lt = (target && target.locator_type) || 'css';
  const lv = (target && target.locator_value) || '';
  const params = (target && target.params) || {};
  switch (lt) {
    case 'id': return page.locator('#' + lv);
    case 'css': return page.locator(lv || 'body');
    case 'xpath': return page.locator('xpath=' + lv);
    case 'text': return page.getByText(lv, { exact: false });
    case 'role': return params.name ? page.getByRole(lv, { name: params.name }) : page.getByRole(lv);
    case 'label': return page.getByLabel(lv);
    case 'placeholder': return page.getByPlaceholder(lv);
    case 'testid': return page.getByTestId(lv);
    case 'aria': return page.locator(`[aria-label="${lv}"]`);
    case 'title': return page.locator(`[title="${lv}"]`);
    case 'regex': return page.locator(new RegExp(lv));
    default: return page.locator(lv || 'body');
  }
}

// 点击自愈 + Element Plus 下拉降级：
//   1) 正常点击；2) 失败则滚动进视口重试一次；3) 仍失败则按 Esc/点 body 收起浮层，再按坐标点击
async function clickRobust(page, loc, actionTimeout) {
  try {
    await loc.click({ timeout: actionTimeout });
    return;
  } catch (e1) {
    try { await loc.scrollIntoViewIfNeeded({ timeout: 2000 }); } catch (_) {}
    try { await loc.click({ timeout: actionTimeout }); return; } catch (_) {}
    // Element Plus 下拉浮层遮挡：先按 Esc / 点空白收起
    try { await page.keyboard.press('Escape'); } catch (_) {}
    try { await page.mouse.click(6, 6); } catch (_) {}
    const box = await loc.boundingBox({ timeout: 3000 });
    if (box) {
      await page.mouse.click(box.x + box.width / 2, box.y + box.height / 2);
      return;
    }
    throw e1;
  }
}

// 单步动作执行（Playwright）
async function execPwAction(page, step, rec, logs) {
  const action = step.action;
  const target = step.target || {};
  const params = step.params || {};
  const T = decideTimeouts(step);
  const loc = pwLocator(page, target);

  switch (action) {
    case 'goto': {
      const url = params.url || target.locator_value || '';
      await page.goto(url, { waitUntil: 'domcontentloaded', timeout: T.navigation });
      // 执行前等待网络空闲（兜底 5s，不阻塞）
      await page.waitForLoadState('networkidle', { timeout: Math.min(T.navigation, 8000) }).catch(() => {});
      logs.push(`打开 ${url}`);
      return;
    }
    case 'click': logs.push('点击: ' + (target.locator_value || target.locator_type)); await clickRobust(page, loc, T.action); return;
    case 'input': logs.push('输入: ' + (target.locator_value || '')); await loc.first().fill(esc(params.value), { timeout: T.action }); return;
    case 'clear': await loc.first().fill('', { timeout: T.action }); return;
    case 'select': await loc.first().selectOption(esc(params.value), { timeout: T.action }); return;
    case 'check': await loc.first().check({ timeout: T.action }); return;
    case 'uncheck': await loc.first().uncheck({ timeout: T.action }); return;
    case 'hover': await loc.first().hover({ timeout: T.action }); return;
    case 'scroll': await page.mouse.wheel(0, parseInt(params.delta_y || params.deltaY || 600, 10)); return;
    case 'keypress': await page.keyboard.press(esc(params.key || 'Enter')); return;
    case 'dragdrop': {
      const t2 = params.target2 || {};
      await loc.first().dragTo(pwLocator(page, t2).first(), { timeout: T.action });
      return;
    }
    case 'wait': await page.waitForTimeout(parseInt(params.ms || params.timeout || 1000, 10)); return;
    default: throw new Error('不支持的动作: ' + action);
  }
}

// 断言执行（Playwright）
async function execPwAssert(page, step, logs) {
  const ass = step.assert;
  if (!ass) return;
  const T = decideTimeouts(step);
  const loc = pwLocator(page, step.target || {});
  // 期望值可能含密码/token；只记录断言类型，不把原值写入日志。
  logs.push('断言: ' + ass.type);
  switch (ass.type) {
    case 'text_visible':
      await page.getByText(esc(ass.expected), { exact: false }).first()
        .waitFor({ state: 'visible', timeout: T.action });
      return;
    case 'text_contains': {
      const t = await page.locator('body').innerText();
      if (!t.includes(esc(ass.expected))) throw new Error('页面不包含文本: ' + ass.expected);
      return;
    }
    case 'element_exists':
      if ((await loc.count()) === 0) throw new Error('元素不存在');
      return;
    case 'element_visible':
      if (!(await loc.first().isVisible().catch(() => false))) throw new Error('元素不可见');
      return;
    case 'value_equals': {
      const v = await loc.first().inputValue();
      if (v !== esc(ass.expected)) throw new Error(`值不匹配: 期望 "${ass.expected}" 实际 "${v}"`);
      return;
    }
    case 'url_contains':
      if (!page.url().includes(esc(ass.expected))) throw new Error('URL 不包含: ' + ass.expected + '（当前 ' + page.url() + '）');
      return;
    default: throw new Error('不支持的断言: ' + ass.type);
  }
}

// 变量提取（Playwright）
async function execPwExtract(page, step) {
  const ext = step.extract;
  if (!ext || !ext.var) return null;
  try {
    const loc = pwLocator(page, step.target || {}).first();
    const v = ext.source === 'value' ? await loc.inputValue() : await loc.innerText();
    return { [ext.var]: String(v || '').trim() };
  } catch (_) { return null; }
}

// ------------------------------------------------------------------ Playwright 引擎

const PLAYWRIGHT_BROWSERS = new Set(['chromium', 'firefox', 'webkit']);
const TRACE_MODES = new Set(['retain-on-failure', 'on', 'off']);

async function runPlaywright(opts) {
  const playwright = require('playwright');
  const requestedBrowser = opts.browser == null ? '' : String(opts.browser).trim().toLowerCase();
  const browserName = requestedBrowser || 'chromium';
  if (!PLAYWRIGHT_BROWSERS.has(browserName)) {
    throw new Error('不支持的 browser；可选 chromium/firefox/webkit');
  }
  const browserType = playwright[browserName];
  if (!browserType || typeof browserType.launch !== 'function') {
    throw new Error(`Playwright ${browserName} 不可用`);
  }
  const requestedTrace = opts.trace == null ? '' : String(opts.trace).trim().toLowerCase();
  const traceMode = requestedTrace || 'retain-on-failure';
  if (!TRACE_MODES.has(traceMode)) {
    throw new Error('不支持的 trace；可选 retain-on-failure/on/off');
  }

  const steps = opts.steps || [];
  const runDir = path.join(EVIDENCE_ROOT, `${opts.task_id || 'run'}-${Date.now()}`);
  ensureDir(runDir);
  const videoDir = path.join(runDir, 'video');
  ensureDir(videoDir);

  const browser = await browserType.launch({ headless: true });
  const contextOptions = {
    viewport: { width: 1440, height: 900 },
    recordVideo: { dir: videoDir, size: { width: 1440, height: 900 } },
  };
  if (opts.base_url) contextOptions.baseURL = String(opts.base_url);
  const context = await browser.newContext(contextOptions);
  let tracingStarted = false;
  if (traceMode !== 'off') {
    await context.tracing.start({ screenshots: true, snapshots: true, sources: true });
    tracingStarted = true;
  }
  const page = await context.newPage();
  const allLogs = [];
  const shotPaths = [];
  const results = [];
  let aborted = false;
  let videoPath = null;
  let tracePath = null;

  try {
    for (let i = 0; i < steps.length; i++) {
      const step = steps[i] || {};
      const t0 = Date.now();
      const rec = {
        seq: step.seq || (i + 1),
        name: `${step.action || 'step'}: ${(step.target && step.target.locator_value) || (step.params && step.params.url) || ''}`.trim(),
        status: 'passed', logs: [], screenshot: null, video: null, trace: null,
        duration_ms: 0, error: '', extracted: null,
      };
      try {
        if (aborted) { rec.status = 'failed'; rec.error = '前置步骤失败，已按 on_fail=abort 中止'; }
        else {
          await execPwAction(page, step, rec, rec.logs);
          await execPwAssert(page, step, rec.logs);
          rec.extracted = await execPwExtract(page, step) || null;
        }
      } catch (e) {
        rec.status = 'failed';
        rec.error = String((e && e.message) || e).slice(0, 500);
        rec.logs.push('✗ ' + rec.error);
        if (step.on_fail === 'abort') aborted = true;
      } finally {
        rec.duration_ms = Date.now() - t0;
        try {
          const shotPath = path.join(runDir, `step_${String(i + 1).padStart(3, '0')}.png`);
          await page.screenshot({ path: shotPath, fullPage: false });
          rec.screenshot = shotPath;
          shotPaths.push(shotPath);
        } catch (_) {}
        results.push(rec);
      }
    }
    const failed = results.filter(r => r.status === 'failed').length;
    const result = {
      status: failed > 0 ? 'failed' : 'success',
      steps: results, logs: allLogs, screenshots: shotPaths, video: videoPath, trace: null,
      engine: 'playwright', run_dir: runDir,
    };
    // trace 必须在 context.close() 前停止；成功且仅失败保留时不传 path，直接丢弃。
    if (tracingStarted) {
      if (traceMode === 'on' || failed > 0) {
        tracePath = path.resolve(runDir, 'trace.zip');
        await context.tracing.stop({ path: tracePath });
      } else {
        await context.tracing.stop();
      }
      tracingStarted = false;
      if (tracePath) {
        result.trace = tracePath;
        results.forEach(r => { r.trace = tracePath; });
      }
    }
    // context.close() 后再回填视频路径（webm 在 close 时落盘）
    try {
      await context.close();
      const vids = fs.readdirSync(videoDir).filter(f => f.endsWith('.webm'));
      if (vids.length) {
        videoPath = path.join(videoDir, vids[0]);
        result.video = videoPath;
        results.forEach(r => { r.video = videoPath; });
      }
    } catch (_) {}
    await browser.close().catch(() => {});
    return result;
  } finally {
    await browser.close().catch(() => {});
  }
}

// ------------------------------------------------------------------ Selenium 引擎（可选）

function seleniumAvailable() {
  try { require.resolve('selenium-webdriver'); } catch (_) { return false; }
  return true;
}

function whichChromedriver() {
  try {
    const p = process.env.CHROMEDRIVER_PATH || 'chromedriver';
    // PATH 探测
    if (process.env.CHROMEDRIVER_PATH && fs.existsSync(process.env.CHROMEDRIVER_PATH)) return p;
    try { execFileSync('which', ['chromedriver'], { stdio: 'pipe' }); return 'chromedriver'; } catch (_) { return null; }
  } catch (_) { return null; }
}

async function runSelenium(opts) {
  const steps = opts.steps || [];
  const runDir = path.join(EVIDENCE_ROOT, `${opts.task_id || 'sel'}-${Date.now()}`);
  ensureDir(runDir);

  if (!seleniumAvailable()) {
    return { status: 'selenium_unavailable', steps: [], logs: [], screenshots: [],
             video: null, trace: null, engine: 'selenium',
             error: 'selenium 不可用：未安装 selenium-webdriver（npm i selenium-webdriver）' };
  }
  const cd = whichChromedriver();
  if (!cd) {
    return { status: 'selenium_unavailable', steps: [], logs: [], screenshots: [],
             video: null, trace: null, engine: 'selenium',
             error: 'selenium 不可用：未找到 chromedriver（安装后设 CHROMEDRIVER_PATH 或加入 PATH）' };
  }

  const { Builder, By, until } = require('selenium-webdriver');
  const chrome = require('selenium-webdriver/chrome');
  const options = new chrome.Options();
  options.headless();
  options.addArguments('--window-size=1440,900');
  const driver = await new Builder().forBrowser('chrome').setChromeOptions(options).build();

  const allLogs = [];
  const shotPaths = [];
  const results = [];
  let aborted = false;

  try {
    for (let i = 0; i < steps.length; i++) {
      const step = steps[i] || {};
      const t0 = Date.now();
      const rec = { seq: step.seq || (i + 1),
        name: `${step.action || 'step'}: ${(step.target && step.target.locator_value) || ''}`.trim(),
        status: 'passed', logs: [], screenshot: null, video: null, trace: null,
        duration_ms: 0, error: '', extracted: null };
      try {
        if (aborted) { rec.status = 'failed'; rec.error = '前置步骤失败，已 abort'; }
        else { await execSeAction(driver, By, until, step, rec, runDir, i); }
      } catch (e) {
        rec.status = 'failed';
        rec.error = String((e && e.message) || e).slice(0, 500);
      } finally {
        rec.duration_ms = Date.now() - t0;
        try {
          const shotPath = path.join(runDir, `step_${String(i + 1).padStart(3, '0')}.png`);
          const b64 = await driver.takeScreenshot();
          fs.writeFileSync(shotPath, Buffer.from(b64, 'base64'));
          rec.screenshot = shotPath;
          shotPaths.push(shotPath);
        } catch (_) {}
        results.push(rec);
        if (rec.status === 'failed' && step.on_fail === 'abort') aborted = true;
      }
    }
    // GIF 合成：有 ffmpeg 则合成，无则返回分步截图数组并如实标注
    let gif = null;
    try {
      const listFile = path.join(runDir, 'list.txt');
      fs.writeFileSync(listFile, shotPaths.map(p => `file '${p}'`).join('\n'));
      gif = path.join(runDir, 'run.gif');
      execFileSync('ffmpeg', ['-y', '-framerate', '1', '-i', path.join(runDir, 'step_%03d.png'),
                              '-vf', 'scale=800:-1', gif], { stdio: 'pipe', timeout: 30000 });
    } catch (_) { gif = null; }

    const failed = results.filter(r => r.status === 'failed').length;
    return {
      status: failed > 0 ? 'failed' : 'success',
      steps: results, logs: allLogs, screenshots: shotPaths, video: gif, trace: null,
      engine: 'selenium', gif_note: gif ? null : '未检测到 ffmpeg，未合成 GIF，已返回分步截图',
      run_dir: runDir,
    };
  } finally {
    await driver.quit().catch(() => {});
  }
}

async function execSeAction(driver, By, until, step, rec, runDir, idx) {
  const action = step.action;
  const target = step.target || {};
  const params = step.params || {};
  const loc = seBy(By, target);

  if (action === 'goto') {
    await driver.get(params.url || target.locator_value || '');
    await driver.sleep(800);
    return;
  }
  if (action === 'wait') { await driver.sleep(parseInt(params.ms || 1000, 10)); return; }
  if (action === 'scroll') { await driver.executeScript('window.scrollBy(0,' + (params.delta_y || 600) + ')'); return; }
  if (action === 'keypress') { await driver.actions().sendKeys(params.key || 'Enter').perform(); return; }

  const el = loc ? await driver.wait(until.elementLocated(loc), 15000, '元素定位超时') : null;
  if (!el) throw new Error('该动作需要定位元素');
  switch (action) {
    case 'click': await el.click(); break;
    case 'input': await el.clear(); await el.sendKeys(esc(params.value)); break;
    case 'clear': await el.clear(); break;
    case 'select': {
      const Select = require('selenium-webdriver').Select;
      await new Select(el).selectByVisibleText(esc(params.value));
      break;
    }
    case 'check': { const v = await el.getAttribute('checked'); if (!v) await el.click(); break; }
    case 'uncheck': { const v = await el.getAttribute('checked'); if (v) await el.click(); break; }
    case 'hover': await driver.actions().move({ origin: el }).perform(); break;
    case 'dragdrop': {
      const t2 = seBy(By, params.target2 || {});
      const el2 = await driver.wait(until.elementLocated(t2), 15000);
      await driver.actions().dragAndDrop(el, el2).perform();
      break;
    }
    default: throw new Error('Selenium 暂不支持: ' + action);
  }
}

function seBy(By, target) {
  const lt = (target && target.locator_type) || 'css';
  const lv = (target && target.locator_value) || '';
  switch (lt) {
    case 'id': return By.id(lv);
    case 'css': return By.css(lv);
    case 'xpath': return By.xpath(lv);
    case 'text': return By.xpath(`//*[contains(normalize-space(.),"${lv}")]`);
    case 'placeholder': return By.css(`[placeholder="${lv}"]`);
    case 'testid': return By.css(`[data-testid="${lv}"]`);
    case 'aria': return By.css(`[aria-label="${lv}"]`);
    case 'title': return By.css(`[title="${lv}"]`);
    case 'label': return By.xpath(`//label[contains(normalize-space(.),"${lv}")]/following::input[1]`);
    case 'role': return By.css(lv || 'button');
    default: return By.css(lv || 'body');
  }
}

// ------------------------------------------------------------------ 模拟降级

function runSimulated(opts) {
  const steps = opts.steps || [];
  const results = steps.map((s, i) => ({
    seq: s.seq || (i + 1),
    name: `${s.action || 'step'}: ${(s.target && s.target.locator_value) || (s.params && s.params.url) || ''}`.trim(),
    status: 'passed', logs: ['[simulated] 模拟执行（未启动真实浏览器）'],
    screenshot: null, video: null, trace: null, duration_ms: 5, error: '', extracted: null,
  }));
  return {
    status: 'success', steps: results, logs: ['模拟模式：未安装/未启动浏览器'],
    screenshots: [], video: null, trace: null, engine: 'simulated', simulated: true,
  };
}

// ------------------------------------------------------------------ 入口

module.exports = { runSteps };

async function runSteps(opts) {
  const t0 = Date.now();
  const forceSim = process.env.AI_TEST_UI_FORCE_SIMULATED === 'true';
  const engine = (opts.engine || 'playwright').toLowerCase();
  let result;
  try {
    if (engine === 'selenium') {
      result = await runSelenium(opts);
    } else if (forceSim || !requirePlaywright()) {
      result = runSimulated(opts);
    } else {
      result = await runPlaywright(opts);
    }
  } catch (e) {
    result = { status: 'error', steps: [], logs: [], screenshots: [], video: null, trace: null,
               engine, error: '执行异常: ' + String((e && e.message) || e).slice(0, 500) };
  }
  result.duration_ms = Date.now() - t0;
  return result;
}

function requirePlaywright() {
  try { require.resolve('playwright'); return true; } catch (_) { return false; }
}
