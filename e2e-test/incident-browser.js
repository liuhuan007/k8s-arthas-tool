// Launched by pytest against an isolated Flask app and temporary SQLite database.
const {chromium, expect} = require('@playwright/test');
const path = require('node:path');
const [, , base, output] = process.argv;

async function main() {
  const browser = await chromium.launch({channel:'chromium', executablePath:process.env.INCIDENT_CHROMIUM});
  try {
    const page = await browser.newPage({viewport:{width:1440,height:960}});
    const errors = [];
    page.on('pageerror', err => errors.push(err.message));
    const click = name => page.getByRole('button', {name, exact:true}).first().click({timeout:5000});
    const detail = page.locator('#detail');
    const timeline = detail.locator('ol');
    await page.goto(base + '/fixture-login');
    await expect(page.locator('#queue')).toContainText('PodCpuHigh');
    await page.getByLabel('筛选告警').fill('missing');
    await expect(page.locator('#count')).toHaveText('0');
    await page.getByLabel('筛选告警').fill('orders');
    await expect(page.locator('#count')).toHaveText('1');
    await click('接手调查');
    await expect(timeline).toContainText('本人接手');
    const live = page.locator('#live-observation');
    await expect(live).toBeEmpty();
    await click('查看 JVM 现场');
    await expect(live).toContainText('0.18 核');
    await expect(live).toContainText('100 MiB');
    await expect(live).toContainText('不参与恢复判定');
    await expect(live.locator('dd')).toHaveText(['0.18 核','100 MiB','288 ms','0','1,452','缺数据']);
    await click('刷新列表');
    await expect(live).toBeEmpty();
    await click('对比历史指标');
    await expect(detail.locator('.metric')).toHaveCount(8);
    await expect(detail).toContainText('两窗完整指标 5/8');
    await expect(detail.locator('.metric').first().locator('i').first()).toHaveAttribute('style','width:50%');
    await expect(detail.locator('.line').filter({hasText:'GC 压力'}).first()).toContainText('1% → 40%');
    await expect(detail).toContainText('证据不足');
    const service = page.locator('#service-comparison');
    await expect(service).toContainText('checkout');
    await expect(service).toContainText('api-2 · v1');
    await expect(service).toContainText('目标 40%，对照 api-2 1%');
    await expect(service).toContainText('目标版本 v2');
    await expect(detail).toContainText('发布版本差异');
    await click('采纳');
    await expect(timeline).toContainText('已采纳');
    await click('驳回');
    await expect(timeline).toContainText('已驳回');
    await page.getByLabel('变更单号').first().fill('invalid');
    await click('记录已处置');
    await expect(page.locator('#notice')).toContainText('请填写变更单号');
    await page.getByLabel('变更单号').first().fill('OPS-51');
    await click('记录已处置');
    await expect(timeline).toContainText('已处置 · GC 压力 OPS-51');
    await expect(page.locator('#service-watch')).toContainText('等待服务自动复测');
    await click('复测恢复情况');
    await expect(page.locator('#notice')).toContainText('观测窗口尚未结束');
    await page.getByLabel('变更单号').first().fill('ops-51');
    await click('记录已处置');
    await expect(page.locator('#notice')).toContainText('保留原观察时间');
    await expect(timeline.locator('li').filter({hasText:'已处置 · GC 压力'})).toHaveCount(1);
    expect((await page.request.post(base + '/fixture/advance')).ok()).toBeTruthy();
    await click('刷新列表');
    await expect(page.locator('#service-watch h2')).toContainText('服务指标已恢复');
    await click('复测恢复情况');
    await expect(detail.locator('article').first()).toHaveAttribute('id', 'pod-watch');
    await expect(page.locator('#pod-watch h2.warn')).toContainText('部分恢复 · GC 压力仍在');
    await expect(page.locator('#pod-watch')).toContainText('业务达标 3/3 · 原信号消失 0/3');
    await expect(page.locator('#pod-watch')).toContainText('核对同一 JVM 的 GC 暂停与分配速率');
    await expect(page.locator('#service-watch')).toContainText('暂缓确认根因');
    await expect(page.locator('[data-action="confirm_cause"]')).toHaveCount(0);
    await page.reload();
    await expect(timeline).toContainText('部分恢复 · GC 压力仍在');
    for (const outcome of ['Pod 指标已恢复','故障复发']) {
      expect((await page.request.post(base + '/fixture/advance')).ok()).toBeTruthy();
      await click('刷新列表');
      await expect(page.locator('#service-watch h2')).toContainText(outcome === '故障复发' ? '服务复发' : '服务指标已恢复');
      await click('复测恢复情况');
      await expect(page.locator('#pod-watch h2')).toContainText(outcome);
      if (outcome !== '故障复发') {
        await click('人工确认根因 · GC 压力');
        await expect(timeline).toContainText('人工确认 · GC 压力');
        await click('重新对比');
        await expect(service).toContainText('本人曾确认 · GC 压力 · OPS-51');
      }
      const effect = page.locator('#pod-watch .assessment');
      await expect(effect).toContainText(outcome === '故障复发' ? '处置效果 · 故障复发' : '处置效果 · 已恢复');
      await expect(effect.getByRole('row', {name:/GC 占比/}).locator('td')).toHaveText(['1%', '40%', '1%', '1%', '1%']);
      await expect(page.locator('#service-watch .assessment')).toContainText('服务趋势');
    }
    await page.reload();
    await expect(timeline).toContainText('故障复发');
    await expect(timeline).toContainText('Pod 指标已恢复');
    await expect(page.locator('#pod-watch h2')).toContainText('故障复发 · OPS-51');
    await expect(page.locator('#service-watch h2')).toContainText('服务复发');
    await click('查看 JVM 现场');
    await expect(live).toContainText('五分钟');
    for (const width of [1440,390]) {
      await page.setViewportSize({width,height:900});
      expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width);
      await page.screenshot({path:path.join(output, 'incident-' + width + '.png')});
    }
    expect((await page.request.post(base + '/fixture/no-metrics')).ok()).toBeTruthy();
    await click('重新对比');
    await expect(detail).toContainText('没有可用的完整指标窗口');
    await expect(detail).toContainText('暂不能判断恢复');
    await expect(page.locator('#pod-watch h2')).toContainText('故障复发 · OPS-51');
    expect((await page.request.post(base + '/fixture/revoke')).ok()).toBeTruthy();
    await click('重新对比');
    await expect(page.locator('#notice')).toContainText('无权访问');
    await expect(detail).toBeEmpty();
    await expect(page.locator('#count')).toHaveText('0');
    expect(errors).toEqual([]);
  } finally {
    await browser.close();
  }
}
main().catch(error => { console.error(error); process.exitCode = 1; });
