// Launched by pytest against an isolated Flask app and temporary SQLite database.
const {chromium, expect} = require('@playwright/test');
const path = require('node:path');
const [, , base, output] = process.argv;

async function main() {
  const browser = await chromium.launch({channel:'chromium', executablePath:process.env.INCIDENT_CHROMIUM});
  try {
    const context = await browser.newContext({viewport:{width:1440,height:960}});
    const page = await context.newPage();
    const errors = [];
    page.on('pageerror', err => errors.push(err.message));
    const click = name => page.getByRole('button', {name, exact:true}).first().click({timeout:5000});
    const detail = page.locator('#detail');
    const timeline = detail.locator('ol');
    await page.goto(base + '/fixture-login');
    await expect(page.locator('#queue')).toContainText('PodCpuHigh');
    const original = page.url();
    await page.goto(base + '/incidents#unavailable');
    await page.reload();
    await expect(detail).toContainText('指定调查已不在可见列表中');
    await expect(detail.getByText('接手调查')).toHaveCount(0);
    await page.goto(original);
    await page.reload();
    await expect(detail).toContainText('等待接手');
    await page.getByLabel('筛选告警').fill('missing');
    await expect(page.locator('#count')).toHaveText('0');
    await page.getByLabel('筛选告警').fill('orders');
    await expect(page.locator('#count')).toHaveText('1');
    await click('接手调查');
    await expect(timeline).toContainText('本人接手');
    const live = page.locator('#live-observation');
    await expect(live).toBeEmpty();
    await click('检查指标来源');
    const sources = page.locator('#source-check');
    await expect(sources).toBeFocused();
    await expect(sources).toContainText('缺少 cluster、缺少 Pod UID');
    await expect(sources).toContainText('HTTP 计数 65 条');
    await expect(sources).toContainText('无法还原 P95');
    await expect(sources).toContainText('未发现 5xx 序列，错误率未知');
    await expect(sources).toContainText('GC 暂停时长不能替代 GC CPU 占比');
    await expect(sources).toContainText('标准规则 · 未查到序列');
    await expect(timeline).not.toContainText('指标来源检查');
    await sources.getByText('查看指标映射与接入条件').click();
    await expect(sources).toContainText('先统一目标标签、缺少 5xx 计数');
    await sources.getByText('预览 Prometheus 规则草案').click();
    const yaml = await sources.getByLabel('规则草案').inputValue();
    expect(yaml).toContain('aiops:requests_per_minute');
    expect(yaml).not.toContain('uid-a');
    const [download] = await Promise.all([
      page.waitForEvent('download'), sources.getByText('下载 YAML 草案').click()
    ]);
    expect(download.suggestedFilename()).toBe('aiops-pod.draft.yaml');
    expect(require('node:fs').readFileSync(await download.path(), 'utf8')).toBe(yaml);
    await page.setViewportSize({width:390,height:900});
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(390);
    await page.setViewportSize({width:1440,height:960});
    await click('查看 JVM 现场');
    await expect(live).toContainText('0.18 核');
    await expect(live).toContainText('100 MiB');
    await expect(live).toContainText('不参与恢复判定');
    await expect(live.locator('dd')).toHaveText(['0.18 核','100 MiB','288 ms','0','1,452','缺数据']);
    await click('刷新列表');
    await expect(live).toBeEmpty();
    await click('对比历史指标');
    await expect(detail.locator('.metric')).toHaveCount(8);
    await expect(detail.locator('.metric').first()).toContainText('增加 100%');
    await expect(detail.locator('.metric').filter({hasText:'GC 占比'})).toContainText('增加 39 个百分点');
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
    await click('核对当前 Pod 身份');
    await expect(page.locator('#identity-check')).toContainText('Pod UID 与告警一致 · uid-a');
    const guide = detail.locator('.change-guide').first();
    await guide.locator('summary').click();
    for (const text of ['UID uid-a','GC 占比 1% → 40%','保留原 JVM 参数','挤占堆外内存',
      '每窗至少 1000 次请求','P95 低于 300 ms','错误率低于 0.5%','评估恢复原 JVM 参数']) {
      await expect(guide.locator('dl')).toContainText(text);
    }
    await expect(timeline).not.toContainText('已处置');
    await click('采纳');
    await expect(timeline).toContainText('已采纳');
    await click('驳回');
    await expect(timeline).toContainText('已驳回');
    await page.getByLabel('变更单号').first().fill('invalid');
    await click('记录已处置');
    await expect(page.locator('#notice')).toContainText('请填写变更单号');
    await page.getByLabel('处置方式').first().selectOption('jvm');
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
    let second;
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
        await expect(service).not.toContainText('同版本历史案例');
        await expect(page.locator('#pod-watch')).toContainText('调整 JVM 参数');
        const original = page.locator('#pod-watch .change-guide');
        await original.locator('summary').click();
        await expect(original.locator('dl')).toContainText('核对同一 JVM 的 GC 暂停与分配速率');
        await expect(original.locator('dl')).toContainText('评估恢复原 JVM 参数');
      }
      if (!second) {
        const response = await page.request.post(base + '/fixture/second');
        expect(response.ok()).toBeTruthy();
        second = await page.context().newPage();
        await second.goto(base + '/incidents#' + await response.text());
        await second.getByText('接手调查', {exact:true}).click();
        await second.getByText('对比历史指标', {exact:true}).click();
        await expect(second.locator('#detail')).toContainText('同版本历史案例 · v2');
        await expect(second.locator('#detail')).toContainText('GC 压力 · OPS-51 · 调整 JVM 参数');
        await expect(second.locator('#detail')).toContainText('告警后 → 恢复末窗');
        const evidence = second.locator('.case-evidence');
        await evidence.locator('summary').click();
        await expect(evidence).toContainText('共同信号');
        await expect(evidence).toContainText('本次服务入口缺少完整窗口 · 最高 P95');
        await expect(evidence.getByRole('row', {name:/最高 P95/}).locator('td').first())
          .toHaveText('缺数据 → 缺数据');
        await expect(evidence).toContainText('本次先核对');
        await expect(evidence.getByRole('row', {name:/GC 占比/}).locator('td'))
          .toHaveText(['1% → 40%', '1% → 40%', '1%']);
        await expect(evidence.getByRole('region', {name:'服务入口指标对比'})).toContainText('最高 P95');
        await second.setViewportSize({width:390,height:900});
        expect(await second.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(390);
        const gaps = second.locator('#evidence-gaps');
        await expect(gaps).toContainText('阻塞线程（告警前、告警后）');
        await gaps.getByText('补查历史证据').click();
        await expect(second.locator('#notice')).toContainText('未补到新证据');
        expect((await second.request.post(base + '/fixture/backfill')).ok()).toBeTruthy();
        await gaps.getByText('补查历史证据').click();
        await expect(gaps).toContainText('本次补查发现 · 锁竞争');
        await expect(gaps).toContainText('已补齐');
        await expect(gaps).toBeFocused();
        await expect(second.locator('ol')).toContainText('补查历史证据并重新分析');
        await second.reload();
        await expect(gaps).toContainText('本次补查发现 · 锁竞争');
        await expect(second.locator('.case-evidence')).toContainText('历史Pod缺少完整窗口 · 阻塞线程');
        await expect(second.locator('.case-evidence')).not.toContainText('仅本次出现');
      } else {
        await second.reload();
        await expect(second.locator('#detail')).toContainText('已撤出参考的案例（1）');
        await expect(second.locator('#detail')).not.toContainText('服务曾恢复');
        await second.close();
      }
      const effect = page.locator('#pod-watch .assessment');
      await expect(effect).toContainText(outcome === '故障复发' ? '处置效果 · 故障复发' : '处置效果 · 已恢复');
      await expect(effect.getByRole('row', {name:/GC 占比/}).locator('td')).toHaveText(['1%', '40%', '1%', '1%', '1%']);
      await expect(page.locator('#service-watch .assessment')).toContainText('服务趋势');
      await expect(effect).toContainText('复测 3 · 截至');
      await expect(effect).toContainText(outcome === '故障复发' ? '业务越线 · 流量为基线的' : '业务达标 · 流量为基线的');
      await expect(page.locator('#service-watch .assessment')).toContainText('复测 3 · 截至');
      if (outcome === '故障复发') {
        const serviceEffect = page.locator('#service-watch .assessment');
        await expect(serviceEffect).toContainText('缺少 P95 数据');
        await expect(serviceEffect).toContainText('错误率未达标');
        await expect(serviceEffect).toContainText('业务越线');
      }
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
    await expect(page.locator('#evidence-gaps')).toContainText('HTTP 计数和最大值也不能推算 P95');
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
