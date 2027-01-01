const { test, expect } = require('@playwright/test');

test('Pod file and sampled artifact entry points remain independent', async ({page}) => {
  await page.goto('/demo/pod-files-preview.html');
  await expect(page.getByText('交互预览 · 模拟数据（不连接真实 Kubernetes）')).toBeVisible();
  const pod = page.locator('#podFiles');
  const artifacts=page.locator('#artifacts');
  await expect(pod).toContainText('application.log');
  await expect(pod.getByText('archive',{exact:false})).toBeVisible();
  await pod.locator('.fb-item').filter({hasText:'archive'}).getByText('打开').click();
  await expect(pod).toContainText('application-2026-12-31.log');
  await pod.getByText('返回上级').click();
  await pod.locator('.fb-item').filter({hasText:'application.log'}).getByText('文本预览').click();
  await expect(pod.locator('pre')).toContainText('OrdersApplication');
  const downloaded=page.waitForEvent('download');
  await pod.locator('.fb-item').filter({hasText:'application.log'}).getByText('下载').click();
  expect((await downloaded).suggestedFilename()).toBe('application.log');
  await page.locator('#artifactTab').click();
  await expect(artifacts).toContainText('cpu-demo.collapsed');
  await expect(artifacts).not.toContainText('application.log');
  await expect(pod).toBeHidden();
  await page.locator('#podTab').click();
  await expect(pod).toContainText('application.log');
  await expect(pod).not.toContainText('cpu-demo.collapsed');
});
