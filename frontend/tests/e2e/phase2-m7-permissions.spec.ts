import { expect, test } from '@playwright/test';

/**
 * Phase-2 M7 — permission gating E2E (frontend-only claim).
 *
 * Logs in as a *limited* (non-admin) account and verifies the frontend gating:
 *   1. the real, authenticated `GET /api/v1/auth/access-routes` response that the
 *      app itself receives does not include the admin-only M7 menu paths;
 *   2. navigating directly to an admin-only path does not render that page.
 *
 * NOTE: this milestone does NOT add `require_permission` to the new domain routes
 * on the backend. These tests therefore only assert the *frontend* menu/route
 * gating. They do NOT claim the backend rejected any request.
 *
 * Requires LANGNEXA_LIMITED_USERNAME / LANGNEXA_LIMITED_PASSWORD; skipped
 * (honestly) when they are absent.
 */

const USERNAME = process.env.LANGNEXA_LIMITED_USERNAME ?? '';
const PASSWORD = process.env.LANGNEXA_LIMITED_PASSWORD ?? '';

/** Menu paths the limited role does NOT hold (per backend seed role_user). */
const ADMIN_ONLY_PATHS = [
  'cost-alerts',
  'content-reviews',
  'security-events',
  'semantic-models',
  'query-reviews',
  'connectors',
  'departments',
];

/** Pages that represent the admin-only gating via direct navigation. */
const ADMIN_ONLY_PAGES = [
  { path: '/governance/cost-alerts', title: '成本告警' },
  { path: '/governance/content-reviews', title: '内容复核' },
  { path: '/governance/security-events', title: '安全事件' },
];

test.describe('M7 权限（前端菜单/路由门控，非后端拒绝）', () => {
  test.skip(
    !USERNAME || !PASSWORD,
    '缺少 LANGNEXA_LIMITED_USERNAME / LANGNEXA_LIMITED_PASSWORD，跳过权限 E2E（如实 SKIP）。',
  );

  test('受限用户登录后 access-routes 不含管理页，且直达管理路由不可达', async ({
    page,
  }) => {
    // 捕获应用自身发出的、带 Authorization 头的真实 access-routes 响应。
    const accessRoutes = page.waitForResponse(
      (r) =>
        r.url().includes('/api/v1/auth/access-routes') && r.status() === 200,
      { timeout: 30_000 },
    );

    await page.goto('/auth/login');
    await page
      .getByPlaceholder(/请输入管理员账号|Enter the administrator account/)
      .fill(USERNAME);
    await page.locator('input[type="password"]').fill(PASSWORD);
    // 拖动滑块验证码到轨道最右端（与 auth.setup.ts 相同的真实交互）。
    const handle = page.locator('[name="captcha-action"]');
    await expect(handle).toBeVisible();
    const box = await handle.boundingBox();
    const track = await handle.locator('..').boundingBox();
    expect(box).toBeTruthy();
    expect(track).toBeTruthy();
    await page.mouse.move(box!.x + box!.width / 2, box!.y + box!.height / 2);
    await page.mouse.down();
    await page.mouse.move(track!.x + track!.width, box!.y + box!.height / 2, {
      steps: 25,
    });
    await page.mouse.up();

    await page.getByRole('button', { name: 'login', exact: true }).click();

    const response = await accessRoutes;
    const body = await response.json();
    expect(body.code).toBe('SUCCESS');

    const serialized = JSON.stringify(body.data ?? []);
    for (const segment of ADMIN_ONLY_PATHS) {
      expect(serialized, `access-routes 不应包含 ${segment}`).not.toContain(
        segment,
      );
    }

    // 抵达登录后的落地页，确认会话已建立。
    await page.waitForURL('**/explore', { timeout: 30_000 });

    // 直接访问管理路由：该页面不应被渲染（前端门控生效）。
    for (const { path, title } of ADMIN_ONLY_PAGES) {
      await page.goto(path, { waitUntil: 'domcontentloaded' });
      await page
        .waitForLoadState('networkidle', { timeout: 15_000 })
        .catch(() => {});
      await expect(
        page.getByText(title, { exact: true }),
        `${path} 不应为受限用户渲染（前端路由门控）`,
      ).toHaveCount(0, { timeout: 5000 });
    }
  });
});