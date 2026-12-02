import { mkdir } from 'node:fs/promises';
import path from 'node:path';

import { expect, test as setup } from '@playwright/test';

const acceptDir = path.resolve(process.cwd(), '../.local/accept');
const authFile = path.join(acceptDir, 'playwright-admin.json');
const username = process.env.LANGCHAT_BOOTSTRAP_ADMIN_USERNAME || 'admin';
const password = process.env.LANGCHAT_BOOTSTRAP_ADMIN_PASSWORD;

setup('authenticate as the bootstrap admin through the real login form', async ({
  page,
}) => {
  expect(
    password,
    'LANGCHAT_BOOTSTRAP_ADMIN_PASSWORD must be provided by the caller (never committed)',
  ).toBeTruthy();
  await mkdir(acceptDir, { recursive: true });

  await page.goto('/auth/login');
  await page
    .getByPlaceholder(/请输入管理员账号|Enter the administrator account/)
    .fill(username);

  const passwordInput = page.locator('input[type="password"]');
  await passwordInput.fill(password!);

  // Original slider captcha: drag its handle to the right edge of the track.
  const handle = page.locator('[name="captcha-action"]');
  await expect(handle).toBeVisible();
  const box = await handle.boundingBox();
  const track = await handle.locator('..').boundingBox();
  expect(box, 'slider handle must render').toBeTruthy();
  expect(track, 'slider track must render').toBeTruthy();
  await page.mouse.move(box!.x + box!.width / 2, box!.y + box!.height / 2);
  await page.mouse.down();
  await page.mouse.move(track!.x + track!.width, box!.y + box!.height / 2, {
    steps: 25,
  });
  await page.mouse.up();

  await page.getByRole('button', { name: 'login', exact: true }).click();
  await page.waitForURL('**/explore', { timeout: 60_000 });
  await page.getByText('LangChat 管理员').first().waitFor();

  await page.context().storageState({ path: authFile });
});
