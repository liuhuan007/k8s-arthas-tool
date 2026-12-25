// @ts-check
const { test: base, expect } = require('@playwright/test');

/**
 * Collects every console error, uncaught page error and failed (>=400 or
 * network-level) request seen during a test so the final assertion can fail
 * the build instead of merely logging a WARN.
 */
const test = base.extend({
  page: async ({ page }, use) => {
    const problems = { console: [], page: [], failed: [] };
    page.on('console', (msg) => {
      if (msg.type() !== 'error') return;
      const text = msg.text();
      if (/favicon/i.test(text)) return;
      if (/Download the React DevTools/i.test(text)) return;
      problems.console.push(text);
    });
    page.on('pageerror', (err) => problems.page.push(err.message));
    page.on('response', (resp) => {
      if (resp.status() >= 400) problems.failed.push(`${resp.status()} ${resp.url()}`);
    });
    page.on('requestfailed', (req) =>
      problems.failed.push(`NET ${req.url()} ${req.failure()?.errorText || ''}`),
    );
    page.problems = problems;
    await use(page);
  },
});

export { test, expect };

export async function login(page) {
  const user = process.env.TEST_USER;
  const pass = process.env.TEST_PASS;
  if (!user || !pass) {
    throw new Error('TEST_USER and TEST_PASS must be set; no default credentials are allowed');
  }
  await page.goto('/login.html');
  await page.fill('#username', user);
  await page.fill('#password', pass);
  await Promise.all([
    page.waitForURL((u) => u.pathname.endsWith('/index.html')),
    page.click('#loginBtn'),
  ]);
  await expect(page.locator('.side-nav')).toBeVisible();
}

export async function expectNoRuntimeProblems(page) {
  const { console, page: pageErrors, failed } = page.problems;
  expect(pageErrors, 'uncaught page errors').toEqual([]);
  expect(console, 'console errors').toEqual([]);
  expect(failed, 'failed or >=400 requests').toEqual([]);
}
