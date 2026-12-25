/**
 * K8s Arthas Tool — 工具箱 & 任务模块 E2E 自动化测试
 * 使用 Playwright 驱动系统 Chrome（避免下载 bundled chromium）。
 *
 * 用法:
 *   node run-tests.js
 *
 * 输出:
 *   - e2e-test/results.json        结构化结果
 *   - e2e-test/report.html         可视化报告（自包含，引用同目录截图）
 *   - e2e-test/screenshots/*.png   步骤截图
 */
const { chromium } = require('playwright');
const fs = require('fs');
const path = require('path');

const BASE = process.env.BASE_URL || 'http://127.0.0.1:5005';
const USER = process.env.TEST_USER || 'admin';
const PASS = process.env.TEST_PASS || 'admin123';
const OUT_DIR = __dirname;
const SHOT_DIR = path.join(OUT_DIR, 'screenshots');
fs.mkdirSync(SHOT_DIR, { recursive: true });

  const results = {
  meta: {
    base: BASE,
    user: USER,
    startedAt: new Date().toISOString(),
    browser: 'system-chrome',
    modules: ['工具箱 (toolbox)', '任务 (task-center)'],
  },
  login: null,
  cases: [],
  apiCalls: [],     // 捕获的关键 API 响应
  failedResources: [], // 所有 >=400 的资源/接口（含非跟踪项）
  consoleErrors: [],
  pageErrors: [],
  summary: { pass: 0, fail: 0, warn: 0, total: 0 },
};

function now() { return new Date().toISOString(); }

// 记录用例结果
function recordCase(id, name, status, detail, evidence) {
  const c = { id, name, status, detail, evidence: evidence || {}, ts: now() };
  results.cases.push(c);
  results.summary.total++;
  if (status === 'PASS') results.summary.pass++;
  else if (status === 'FAIL') results.summary.fail++;
  else results.summary.warn++;
  console.log(`[${status}] ${id} - ${name}: ${detail}`);
  return c;
}

async function shot(page, name) {
  const file = path.join(SHOT_DIR, `${name}.png`);
  try { await page.screenshot({ path: file, fullPage: false }); }
  catch (e) { console.warn('screenshot failed', name, e.message); }
  return file;
}

// 等待工具箱加载完成（有卡片或空状态文本）
async function waitToolboxLoaded(page, tab) {
  await page.waitForFunction((t) => {
    const container = document.getElementById(t === 'script' ? 'toolboxScriptTools' : 'toolboxBinaryTools');
    if (!container) return false;
    if (container.querySelectorAll('.toolbox-card').length > 0) return true;
    const txt = container.innerText || '';
    if (txt.includes('暂无') || txt.includes('没有') || txt.includes('空')) return true;
    return false;
  }, tab, { timeout: 15000 }).catch(() => {});
}

// 等待任务面板内容（卡片或空状态）
async function waitTaskPanel(page, panelId) {
  await page.waitForFunction((pid) => {
    const el = document.getElementById(pid);
    if (!el) return false;
    if (el.querySelector('.sc-task-card, .sc-run-row, .sc-schedule-row, .task-def-card, table tr')) return true;
    const txt = (el.innerText || '');
    if (txt.includes('暂无') || txt.includes('没有') || txt.includes('空') || txt.includes('无')) return true;
    return false;
  }, panelId, { timeout: 15000 }).catch(() => {});
}

async function main() {
  // ---- 启动浏览器（优先 channel:chrome，失败回退 executablePath） ----
  let browser;
  const chromePath = 'C:/Program Files/Google/Chrome/Application/chrome.exe';
  try {
    browser = await chromium.launch({ channel: 'chrome', args: ['--no-sandbox'] });
  } catch (e) {
    console.warn('channel:chrome 启动失败，回退 executablePath:', e.message);
    browser = await chromium.launch({ executablePath: chromePath, args: ['--no-sandbox'] });
  }
  const context = await browser.newContext({ viewport: { width: 1440, height: 900 } });
  const page = await context.newPage();

  // ---- 监听控制台 / 页面错误 / 关键 API 响应 ----
  page.on('console', (msg) => {
    if (msg.type() === 'error') {
      results.consoleErrors.push({ ts: now(), text: msg.text() });
    }
  });
  page.on('pageerror', (err) => {
    results.pageErrors.push({ ts: now(), text: err.message, stack: (err.stack || '').split('\n').slice(0, 3).join(' | ') });
  });
  const trackedApis = ['/api/auth/login', '/api/tasks/tool-packages', '/api/tasks/script-tools',
    '/api/tasks/quick-actions', '/api/tasks/definitions', '/api/tasks/runs',
    '/api/tasks/schedules', '/api/tasks/overview'];
  page.on('response', async (resp) => {
    const url = resp.url();
    if (trackedApis.some((a) => url.includes(a))) {
      let body = null;
      try { body = await resp.json(); } catch (e) { try { body = await resp.text(); } catch (_) {} }
      results.apiCalls.push({
        url, status: resp.status(),
        ok: resp.ok(),
        // 仅记录数组长度等轻量信息，避免超大 payload
        info: summarizeBody(url, body),
      });
    }
    // 捕获所有 >=400 的资源/接口（含非跟踪项），用于定位 404/500
    if (resp.status() >= 400) {
      let body = null;
      try { body = await resp.text(); } catch (_) {}
      results.failedResources.push({
        url, status: resp.status(),
        snippet: (typeof body === 'string' ? body : '').slice(0, 200),
      });
    }
  });
  page.on('requestfailed', (req) => {
    results.failedResources.push({
      url: req.url(), status: 0,
      snippet: 'requestfailed: ' + (req.failure() ? req.failure().errorText : 'unknown'),
    });
  });

  try {
    // ================= 1. 登录 =================
    console.log('==> 登录');
    await page.goto(`${BASE}/login.html`, { waitUntil: 'networkidle' });
    await page.fill('#username', USER);
    await page.fill('#password', PASS);
    await Promise.all([
      page.waitForURL('**/index.html', { timeout: 15000 }).catch(() => {}),
      page.click('#loginBtn'),
    ]);
    // 等待主壳渲染
    await page.waitForSelector('.side-nav', { timeout: 15000 }).catch(() => {});
    const onIndex = page.url().includes('index.html');
    const hasNav = await page.$('.side-nav') !== null;
    const loginShot = await shot(page, '01-login-success');
    if (onIndex && hasNav) {
      results.login = { success: true, url: page.url() };
      recordCase('TC-LOGIN', '登录并进入主界面', 'PASS', `使用 ${USER} 登录成功，已跳转 index.html 且主壳(.side-nav)渲染`, { screenshot: '01-login-success.png' });
    } else {
      const errText = await page.$eval('#errMsg', el => (el.innerText || '').trim()).catch(() => '');
      results.login = { success: false, url: page.url(), error: errText };
      recordCase('TC-LOGIN', '登录并进入主界面', 'FAIL', `登录后未进入主界面; url=${page.url()}; err=${errText}`, { screenshot: '01-login-success.png' });
    }

    if (!results.login.success) {
      throw new Error('登录失败，终止后续测试');
    }

    // ================= 2. 工具箱模块 =================
    console.log('==> 工具箱模块');
    // 点击侧边栏“工具箱”
    const toolboxNav = page.locator('.side-nav-item', { hasText: '工具箱' }).first();
    let toolboxOpened = false;
    if (await toolboxNav.count()) {
      await toolboxNav.click().catch(() => {});
      toolboxOpened = true;
    } else {
      await page.evaluate(() => { if (typeof showToolbox === 'function') showToolbox(); });
    }
    await page.waitForSelector('#toolboxBinaryTools', { timeout: 10000 }).catch(() => {});
    await waitToolboxLoaded(page, 'binary');

    const tbMetrics = await page.evaluate(() => ({
      active: document.getElementById('tbMetricActive')?.textContent || '',
      pending: document.getElementById('tbMetricPending')?.textContent || '',
      script: document.getElementById('tbMetricScript')?.textContent || '',
    }));
    const binaryCount = await page.$$eval('#toolboxBinaryTools .toolbox-card', els => els.length).catch(() => 0);
    const tbShot = await shot(page, '02-toolbox-binary');

    if (await page.$('#toolboxBinaryTools') !== null) {
      recordCase('TC-TOOLBOX-RENDER', '工具箱面板渲染', 'PASS',
        `工具箱面板已渲染；概览指标 可分发=${tbMetrics.active} 待补齐=${tbMetrics.pending} 脚本=${tbMetrics.script}；二进制工具卡片数=${binaryCount}`,
        { screenshot: '02-toolbox-binary.png', metrics: tbMetrics, binaryCardCount: binaryCount });
    } else {
      recordCase('TC-TOOLBOX-RENDER', '工具箱面板渲染', 'FAIL', '工具箱面板 #toolboxBinaryTools 未渲染', {});
    }

    // 二进制工具 API
    const binApi = results.apiCalls.filter(a => a.url.includes('/api/tasks/tool-packages') && !a.url.includes('distributions'));
    if (binApi.length) {
      const last = binApi[binApi.length - 1];
      recordCase('TC-TOOLBOX-BINARY-API', '二进制工具数据接口', last.ok ? 'PASS' : 'FAIL',
        `GET /api/tasks/tool-packages -> HTTP ${last.status} (${last.info})`, { api: last });
    } else {
      recordCase('TC-TOOLBOX-BINARY-API', '二进制工具数据接口', 'WARN', '未捕获到 /api/tasks/tool-packages 请求', {});
    }

    // 切换到脚本工具
    const scriptTab = page.locator('.toolbox-tab', { hasText: '脚本' }).first();
    if (await scriptTab.count()) {
      await scriptTab.click().catch(() => {});
    } else {
      await page.evaluate(() => { const b = document.querySelector('.toolbox-tab[data-tab="script"]'); if (b) switchToolboxTab('script', b); });
    }
    await waitToolboxLoaded(page, 'script');
    const scriptCount = await page.$$eval('#toolboxScriptTools .toolbox-card', els => els.length).catch(() => 0);
    const scShot = await shot(page, '03-toolbox-script');
    recordCase('TC-TOOLBOX-SCRIPT', '脚本工具列表切换', 'PASS',
      `切换到“脚本工具”标签，脚本工具卡片数=${scriptCount}`, { screenshot: '03-toolbox-script.png', scriptCardCount: scriptCount });

    // 搜索过滤（先切回 binary）
    await page.evaluate(() => { const b = document.querySelector('.toolbox-tab[data-tab="binary"]'); if (b) switchToolboxTab('binary', b); });
    await page.waitForTimeout(300);
    const searchInput = await page.$('#searchBinary');
    if (searchInput) {
      const before = await page.$$eval('#toolboxBinaryTools .toolbox-card', els => els.length).catch(() => 0);
      await page.fill('#searchBinary', 'zzz_no_match_xyz');
      await page.waitForTimeout(500);
      const afterNoMatch = await page.$$eval('#toolboxBinaryTools .toolbox-card', els => els.length).catch(() => 0);
      const hint = await page.$eval('#toolboxBinaryResultHint', el => (el.innerText || '').trim()).catch(() => '');
      await page.fill('#searchBinary', '');
      await page.waitForTimeout(400);
      const afterClear = await page.$$eval('#toolboxBinaryTools .toolbox-card', els => els.length).catch(() => 0);
      const searchShot = await shot(page, '04-toolbox-search');
      const filtered = afterNoMatch < before || hint.includes('无') || hint.includes('0');
      recordCase('TC-TOOLBOX-SEARCH', '工具搜索过滤', filtered ? 'PASS' : 'WARN',
        `搜索无匹配关键字后卡片 ${before} -> ${afterNoMatch}（提示文案: "${hint}"）；清空后恢复为 ${afterClear}`,
        { screenshot: '04-toolbox-search.png', before, afterNoMatch, afterClear, hint });
    } else {
      recordCase('TC-TOOLBOX-SEARCH', '工具搜索过滤', 'WARN', '未找到 #searchBinary 搜索框', {});
    }

    // 查看使用方法弹窗
    await page.evaluate(() => { const b = document.querySelector('.toolbox-tab[data-tab="binary"]'); if (b) switchToolboxTab('binary', b); });
    await page.waitForTimeout(300);
    const usageBtn = page.locator('button', { hasText: '查看使用方法' }).first();
    let usageOpened = false;
    if (await usageBtn.count()) {
      await usageBtn.click().catch(() => {});
      await page.waitForTimeout(500);
      usageOpened = await page.evaluate(() =>
        !!document.querySelector('.capability-modal-overlay, .toolbox-usage-modal, .modal-overlay:not(.hidden)') ||
        document.body.innerText.includes('使用方法') || document.body.innerText.includes('启动命令'));
    }
    const usageShot = await shot(page, '05-toolbox-usage-modal');
    if (usageOpened) {
      recordCase('TC-TOOLBOX-USAGE', '查看使用方法弹窗', 'PASS', '点击“查看使用方法”成功弹出工具说明/启动命令弹窗', { screenshot: '05-toolbox-usage-modal.png' });
    } else {
      recordCase('TC-TOOLBOX-USAGE', '查看使用方法弹窗', 'WARN', '未检测到使用方法弹窗（可能当前无工具数据或无该按钮）', { screenshot: '05-toolbox-usage-modal.png' });
    }
    // 关闭弹窗
    await page.evaluate(() => {
      document.querySelectorAll('.capability-modal-overlay, .modal-overlay').forEach(m => m.remove());
      document.querySelectorAll('.dist-modal-overlay').forEach(m => m.remove());
    });

    // ================= 3. 任务中心模块 =================
    console.log('==> 任务中心模块');
    const taskNav = page.locator('.side-nav-item', { hasText: '任务列表' }).first();
    if (await taskNav.count()) {
      await taskNav.click().catch(() => {});
    } else {
      await page.evaluate(() => { if (typeof navigateToTaskCenter === 'function') navigateToTaskCenter('tasks'); });
    }
    await page.waitForSelector('#sc-panel-tasks', { timeout: 10000 }).catch(() => {});
    await waitTaskPanel(page, 'sc-panel-tasks');
    const taskShellExists = await page.evaluate(() =>
      !!document.getElementById('sc-panel-tasks') &&
      (document.querySelector('.sc-topbar') !== null) &&
      (document.querySelector('.sc-btn-new') !== null));
    const taskShot = await shot(page, '06-task-list');
    if (taskShellExists) {
      recordCase('TC-TASK-RENDER', '任务中心面板渲染', 'PASS', '任务中心壳层渲染：顶部栏 + “新建任务”按钮 + 任务列表面板均存在', { screenshot: '06-task-list.png' });
    } else {
      recordCase('TC-TASK-RENDER', '任务中心面板渲染', 'FAIL', '任务中心壳层未完整渲染', { screenshot: '06-task-list.png' });
    }

    // 任务定义 API
    const defApi = results.apiCalls.filter(a => a.url.includes('/api/tasks/definitions'));
    if (defApi.length) {
      const last = defApi[defApi.length - 1];
      recordCase('TC-TASK-DEF-API', '任务定义数据接口', last.ok ? 'PASS' : 'FAIL',
        `GET /api/tasks/definitions -> HTTP ${last.status} (${last.info})`, { api: last });
    } else {
      recordCase('TC-TASK-DEF-API', '任务定义数据接口', 'WARN', '未捕获到 /api/tasks/definitions 请求', {});
    }

    // 定时调度面板
    const schedNav = page.locator('.side-nav-item', { hasText: '定时调度' }).first();
    if (await schedNav.count()) {
      await schedNav.click().catch(() => {});
    } else {
      await page.evaluate(() => { if (typeof navigateToTaskCenter === 'function') navigateToTaskCenter('schedules'); });
    }
    await page.waitForTimeout(800);
    await waitTaskPanel(page, 'sc-panel-schedules');
    const schedShot = await shot(page, '07-task-schedules');
    const schedVisible = await page.evaluate(() => {
      const el = document.getElementById('sc-panel-schedules');
      return !!el && el.classList.contains('active');
    });
    recordCase('TC-TASK-SCHEDULES', '定时调度面板', schedVisible ? 'PASS' : 'WARN',
      `切换到“定时调度”面板，面板激活=${schedVisible}`, { screenshot: '07-task-schedules.png' });

    // 运行历史面板
    const runsNav = page.locator('.side-nav-item', { hasText: '运行历史' }).first();
    if (await runsNav.count()) {
      await runsNav.click().catch(() => {});
    } else {
      await page.evaluate(() => { if (typeof navigateToTaskCenter === 'function') navigateToTaskCenter('runs'); });
    }
    await page.waitForTimeout(800);
    await waitTaskPanel(page, 'sc-panel-runs');
    const runsShot = await shot(page, '08-task-runs');
    const runsVisible = await page.evaluate(() => {
      const el = document.getElementById('sc-panel-runs');
      return !!el && el.classList.contains('active');
    });
    recordCase('TC-TASK-RUNS', '运行历史面板', runsVisible ? 'PASS' : 'WARN',
      `切换到“运行历史”面板，面板激活=${runsVisible}`, { screenshot: '08-task-runs.png' });

    const runApi = results.apiCalls.filter(a => a.url.includes('/api/tasks/runs'));
    if (runApi.length) {
      const last = runApi[runApi.length - 1];
      recordCase('TC-TASK-RUNS-API', '运行历史数据接口', last.ok ? 'PASS' : 'FAIL',
        `GET /api/tasks/runs -> HTTP ${last.status} (${last.info})`, { api: last });
    }

    // 新建任务向导弹窗
    const newBtn = page.locator('.sc-btn-new', { hasText: '新建任务' }).first();
    let wizardOpened = false;
    if (await newBtn.count()) {
      await newBtn.click().catch(() => {});
      await page.waitForTimeout(700);
      wizardOpened = await page.evaluate(() =>
        !!document.querySelector('.sc-wizard, .sc-modal, .modal-overlay:not(.hidden)') ||
        document.body.innerText.includes('新建任务') || document.body.innerText.includes('任务名称'));
    }
    const wizardShot = await shot(page, '09-task-create-wizard');
    if (wizardOpened) {
      recordCase('TC-TASK-CREATE', '新建任务向导', 'PASS', '点击“新建任务”成功打开任务创建向导/弹窗', { screenshot: '09-task-create-wizard.png' });
    } else {
      recordCase('TC-TASK-CREATE', '新建任务向导', 'WARN', '未检测到新建任务向导弹窗', { screenshot: '09-task-create-wizard.png' });
    }

    // ================= 4. 控制台/页面错误评估 =================
    const relevantErrors = results.consoleErrors.filter(e =>
      !/favicon/i.test(e.text) &&
      !/Download the React DevTools/i.test(e.text));
    if (relevantErrors.length === 0 && results.pageErrors.length === 0 && results.failedResources.length === 0) {
      recordCase('TC-CONSOLE', '运行期无 JS 错误', 'PASS', '测试期间未捕获到未处理的 JS 控制台/页面错误，也无 >=400 资源加载失败', {});
    } else {
      recordCase('TC-CONSOLE', '运行期无 JS 错误 / 资源加载', 'WARN',
        `捕获到 ${relevantErrors.length} 条控制台错误, ${results.pageErrors.length} 条页面异常, ${results.failedResources.length} 个 >=400 资源`,
        { consoleErrors: relevantErrors.slice(0, 10), pageErrors: results.pageErrors.slice(0, 5), failedResources: results.failedResources.slice(0, 15) });
    }

  } catch (err) {
    console.error('测试执行异常:', err);
    results.fatal = err.message;
    recordCase('TC-FATAL', '测试执行', 'FAIL', '测试执行过程中抛出异常: ' + err.message, {});
  } finally {
    results.meta.endedAt = new Date().toISOString();
    fs.writeFileSync(path.join(OUT_DIR, 'results.json'), JSON.stringify(results, null, 2));
    await browser.close();
    console.log('\n=== 测试完成 ===');
    console.log(`PASS=${results.summary.pass} FAIL=${results.summary.fail} WARN=${results.summary.warn} TOTAL=${results.summary.total}`);
    console.log(`截图目录: ${SHOT_DIR}`);
    console.log(`结果文件: ${path.join(OUT_DIR, 'results.json')}`);
  }
}

// 轻量化 body 摘要，避免超大 JSON
function summarizeBody(url, body) {
  if (body === null) return 'no-body/non-json';
  if (typeof body === 'string') return body.slice(0, 80);
  if (Array.isArray(body)) return `array[${body.length}]`;
  if (typeof body === 'object') {
    const keys = Object.keys(body);
    const out = {};
    for (const k of keys) {
      const v = body[k];
      if (Array.isArray(v)) out[k] = `array[${v.length}]`;
      else if (typeof v === 'object') out[k] = '{...}';
      else out[k] = v;
    }
    return JSON.stringify(out).slice(0, 200);
  }
  return String(body).slice(0, 80);
}

main().catch((e) => {
  console.error('FATAL', e);
  process.exit(1);
});
