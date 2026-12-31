const {chromium, expect} = require('@playwright/test');

async function main() {
  const browser = await chromium.launch({executablePath:process.env.INCIDENT_CHROMIUM});
  try {
    const page = await browser.newPage();
    const errors = [], posts = [];
    page.on('pageerror', error => errors.push(error.message));
    page.on('request', r => { if (r.method() === 'POST') posts.push(r.postDataJSON()); });
    await page.goto(process.argv[2] + '/fixture-login');
    await expect(page.locator('#identity')).toContainText('uid-a');
    await page.getByText('生成部署配置草案').click();
    await page.locator('#url').fill('https://invalid.example/?token=secret');
    await page.locator('#service').fill('monitor/prom:9090');
    await page.getByText('生成环境变量').click();
    await expect(page.locator('#hint')).toContainText('HTTPS');
    await page.locator('#url').fill('https://example.com');
    await page.getByText('生成环境变量').click();
    await expect(page.locator('#env')).toHaveValue(/AIOPS_MICROMETER_CLUSTER=prod/);
    await page.locator('#url').fill('');
    await page.getByText('生成环境变量').click();
    await expect(page.locator('#env')).toHaveValue('AIOPS_MICROMETER_CLUSTER=prod\nAIOPS_MICROMETER_SERVICE=monitor/prom:9090');
    await page.locator('#service').fill('');
    await page.locator('#url').fill('https://example.com');
    await page.getByText('生成环境变量').click();
    await expect(page.locator('#env')).toHaveValue('AIOPS_PROMETHEUS_URL=https://example.com');
    expect(posts).toEqual([]);
    await page.locator('#check').click();
    const results = page.locator('#results');
    await expect(results).toContainText('业务窗口有缺口');
    await expect(results.locator('.windows div')).toHaveCount(8);
    await expect(results.locator('.windows div').filter({hasText:'每分钟请求'})).toContainText('4 / 4');
    await expect(results).toContainText('缺少 Pod UID');
    expect(posts).toEqual([{cluster:'prod',namespace:'orders',pod:'api-1',uid:'uid-a'}]);
    await results.getByText('预览 Prometheus 规则草案').click();
    await page.setViewportSize({width:390,height:900});
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(390);
    await page.locator('#pod').selectOption('api-2');
    await expect(results).toBeEmpty();
    await page.locator('#check').click();
    await expect(page.locator('#notice')).toContainText('Pod 已更换');
    await expect(results).toBeEmpty();
    expect(errors).toEqual([]);
  } finally {
    await browser.close();
  }
}
main().catch(error => {console.error(error);process.exitCode=1;});
