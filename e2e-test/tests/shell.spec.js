// @ts-check
const { test, expect, login, expectNoRuntimeProblems } = require('./helpers');
const { readFileSync } = require('node:fs');
const { resolve } = require('node:path');

test('shell stylesheet has no remote font dependency', () => {
  const html = readFileSync(resolve(__dirname, '../../static/index.html'), 'utf8');
  const css = readFileSync(resolve(__dirname, '../../static/css/app.css'), 'utf8');
  expect(html).not.toMatch(/fonts\.(?:googleapis|gstatic)\.com/i);
  expect(css).not.toMatch(/fonts\.(?:googleapis|gstatic)\.com/i);
  expect(css).toMatch(/--mono:[^;]*,\s*monospace\s*;/);
  expect(css).toMatch(/--sans:[^;]*,\s*sans-serif\s*;/);
});

test.describe('authentication', () => {
  test('login reaches the main shell', async ({ page }) => {
    await login(page);
    await expect(page).toHaveURL(/index\.html$/);
  });

  test('protected API rejects an anonymous session without a 5xx', async ({ request }) => {
    const response = await request.get('/api/mcp/tokens');
    expect(response.status()).toBe(401);
  });
});

test.describe('shell after login', () => {
  test('loads without console errors, page errors, or failed requests', async ({ page }) => {
    await login(page);
    // let deferred shell requests settle before judging
    await page.waitForLoadState('networkidle');
    await expectNoRuntimeProblems(page);
  });

  test('MCP token list returns 200 for the logged-in user', async ({ page }) => {
    await login(page);
    const response = await page.request.get('/api/mcp/tokens');
    expect(response.status()).toBe(200);
    const body = await response.json();
    expect(Array.isArray(body.tokens)).toBe(true);
  });
});
