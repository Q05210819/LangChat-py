// Run by the backend's controlled-service harness; never stores tokens or credentials.
import assert from 'node:assert/strict';
import { mkdir } from 'node:fs/promises';
import { resolve } from 'node:path';
import { chromium } from 'playwright';

const password = process.env.LANGCHAT_BOOTSTRAP_ADMIN_PASSWORD;
assert(password, 'The controlled test must provide a bootstrap password');
const browser = await chromium.launch({ headless: true });
try {
  const page = await browser.newPage({ viewport: { width: 1440, height: 1000 } });
  const errors = [];
  const authResponses = [];
  page.on('pageerror', (error) => errors.push(error.message));
  page.on('response', (response) => {
    if (response.url().includes('/api/v1/auth/')) {
      authResponses.push({ path: new URL(response.url()).pathname, status: response.status() });
    }
  });
  await page.goto('http://127.0.0.1:5888/auth/login');
  await page.getByPlaceholder(/请输入管理员账号|Enter the administrator account/).fill('admin');
  const passwordInput = page.locator('input[type="password"]');
  assert.equal(await passwordInput.inputValue(), '', 'No demo password may be prefilled');
  await passwordInput.fill(password);
  const handle = page.locator('[name="captcha-action"]');
  const box = await handle.boundingBox();
  const track = await handle.locator('..').boundingBox();
  assert(box && track, 'The original slider captcha must render');
  await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2);
  await page.mouse.down();
  await page.mouse.move(track.x + track.width, box.y + box.height / 2, { steps: 25 });
  await page.mouse.up();
  await page.getByRole('button', { name: 'login', exact: true }).click();
  await page.waitForURL('**/explore', { timeout: 60_000 });
  await page.getByText('LangChat 管理员').first().waitFor({ timeout: 30_000 });
  const output = resolve('../.local/screenshots');
  await mkdir(output, { recursive: true });
  await page.screenshot({ path: resolve(output, 't2-home.png'), fullPage: true });
  await page.goto('http://127.0.0.1:5888/permissions/users');
  await page.getByText('LangChat 管理员').first().waitFor({ timeout: 30_000 });
  await page.screenshot({ path: resolve(output, 't2-users.png'), fullPage: true });
  assert(authResponses.some((r) => r.path.endsWith('/login') && r.status === 200));
  assert(authResponses.some((r) => r.path.endsWith('/access-routes') && r.status === 200));
  assert(authResponses.some((r) => r.path.endsWith('/users') && r.status === 200));
  assert(authResponses.every((r) => r.status === 200), 'Auth requests must succeed without mocks');
  assert.deepEqual(errors, [], 'No browser page errors');
  console.log('PASS: original login + slider -> real home -> user management; auth API requests all 200');
} finally {
  await browser.close();
}
