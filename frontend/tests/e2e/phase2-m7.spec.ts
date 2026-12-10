import { expect, test } from '@playwright/test';

/**
 * Phase-2 M7 acceptance E2E — real frontend + real backend.
 *
 * Every test drives the actual application (real vite dev server + real FastAPI
 * backend seeded with the M7 menus). Nothing is stubbed: navigation goes through
 * the backend-driven dynamic router, buttons trigger the real API calls, and the
 * assertions look for the real rendered result.
 *
 * Pages whose deeper flows require seeded domain data (a knowledge base, a
 * datasource, an uploaded document, ...) are exercised up to their stable,
 * data-independent core path (page renders + primary entry control); the create
 * paths that are self-contained (workflow / cost-alert / department) perform a
 * real write against the backend.
 *
 *   pnpm exec playwright test --project=phase2
 */

/** Wait for a heading/label to render, with a boot-friendly timeout. */
async function expectVisible(
  scope: import('@playwright/test').Locator | import('@playwright/test').Page,
  text: string,
  opts: { exact?: boolean } = {},
) {
  await expect(
    scope.getByText(text, { exact: opts.exact ?? false }).first(),
  ).toBeVisible({ timeout: 30_000 });
}

test.describe('M7 市场（三类真实 Tab + 对应创建入口）', () => {
  test('市场展示对话/工作流/智能体三个 Tab，切换后创建入口随之变化', async ({
    page,
  }) => {
    await page.goto('/market');
    await expect(page.getByRole('heading', { name: /LangNexa 应用市场/ })).toBeVisible({
      timeout: 30_000,
    });

    for (const label of ['对话应用', '工作流应用', '智能体应用']) {
      await expectVisible(page, label, { exact: true });
    }

    await page.getByText('工作流应用', { exact: true }).first().click();
    await expectVisible(page, '创建工作流应用');

    await page.getByText('智能体应用', { exact: true }).first().click();
    await expectVisible(page, '创建智能体应用');
  });
});

test.describe('M7 工作流编排（拖拽画布 + 表单配置）', () => {
  test('可新建工作流，编辑器渲染画布与节点工具栏，选中节点后展示配置表单', async ({
    page,
  }) => {
    await page.goto('/workflows');
    await expectVisible(page, '工作流编排', { exact: true });

    // 真实写入：通过弹窗创建一个工作流，后端返回后自动选中进入编辑器。
    await page.getByRole('button', { name: /新建工作流/ }).click();
    const modal = page.locator('.n-modal').filter({ hasText: '新建工作流' });
    await expect(modal).toBeVisible({ timeout: 15_000 });
    const wfName = `E2E 工作流 ${Date.now()}`;
    await modal.locator('input').first().fill(wfName);
    await modal.getByRole('button', { name: '创建', exact: true }).click();

    // 新建后自动选中，SVG 连线画布与节点类型工具栏出现。
    await expect(page.locator('svg.pointer-events-none')).toBeVisible({
      timeout: 30_000,
    });
    for (const label of ['模型', '知识检索', '工具', '条件分支']) {
      await expectVisible(page, label, { exact: true });
    }

    // 画布上默认的“结束”节点真实渲染；点击其标题栏选中该节点。
    const endNode = page
      .locator('div.select-none.rounded-lg')
      .filter({ hasText: '结束' });
    await expect(endNode.first()).toBeVisible({ timeout: 15_000 });
    await endNode.first().locator('.cursor-move').click();

    // 右侧配置面板展示结束节点的“输入绑定”表单。
    await expectVisible(page, '输入绑定', { exact: true });
  });
});

test.describe('M7 记忆管理', () => {
  test('记忆管理页展示设置卡片与记忆列表工具条', async ({ page }) => {
    await page.goto('/memory');
    await expectVisible(page, '记忆管理', { exact: true });
    await expectVisible(page, '刷新');
  });
});

test.describe('M7 工作空间', () => {
  test('工作空间页展示工作空间列表与文件面板', async ({ page }) => {
    await page.goto('/workspace');
    await expectVisible(page, '工作空间', { exact: true });
    await expectVisible(page, '刷新');
  });
});

test.describe('M7 知识处理', () => {
  test('知识处理页展示索引进度面板与提交入口', async ({ page }) => {
    await page.goto('/knowledge/processing');
    await expectVisible(page, '知识处理', { exact: true });
    await expectVisible(page, '提交索引');
  });
});

test.describe('M7 语义模型', () => {
  test('语义模型页展示数据源选择与新建入口', async ({ page }) => {
    await page.goto('/analysis/semantic-models');
    await expectVisible(page, '语义模型', { exact: true });
    await expectVisible(page, '新建语义模型');
  });
});

test.describe('M7 查询审核', () => {
  test('查询审核页展示状态筛选与审核表格', async ({ page }) => {
    await page.goto('/analysis/query-reviews');
    await expectVisible(page, '查询审核', { exact: true });
    await expectVisible(page, '刷新');
  });
});

test.describe('M7 连接器 / 自定义工具 / A2A', () => {
  test('连接器页展示三个 Tab，并打开新建连接器弹窗', async ({ page }) => {
    await page.goto('/connectors');
    for (const tab of ['OpenAPI 连接器', '自定义工具', 'A2A 对等代理']) {
      await expectVisible(page, tab);
    }

    await page.getByRole('button', { name: /新建连接器/ }).first().click();
    const modal = page.locator('.n-modal').filter({ hasText: 'OpenAPI 规范（JSON）' });
    await expect(modal).toBeVisible({ timeout: 15_000 });
    await modal.getByRole('button', { name: '取消', exact: true }).click();
  });
});

test.describe('M7 治理（成本告警 / 内容复核 / 安全事件）', () => {
  test('成本告警页可真实新建一条告警', async ({ page }) => {
    await page.goto('/governance/cost-alerts');
    await expectVisible(page, '成本告警', { exact: true });

    await page.getByRole('button', { name: /新建告警/ }).click();
    const modal = page.locator('.n-modal').filter({ hasText: '新建告警' });
    await expect(modal).toBeVisible({ timeout: 15_000 });
    await expectVisible(modal, '阈值');

    const name = `E2E 告警 ${Date.now()}`;
    await modal.locator('input').first().fill(name);
    await modal.getByRole('button', { name: '保存', exact: true }).click();

    // 真实写入后列表重新加载，新建的记录出现在表格中。
    await expectVisible(page, name);
  });

  test('内容复核页展示待复核列表与状态筛选', async ({ page }) => {
    await page.goto('/governance/content-reviews');
    await expectVisible(page, '内容复核', { exact: true });
    await expectVisible(page, '待复核');
  });

  test('安全事件页展示审计事件表格', async ({ page }) => {
    await page.goto('/governance/security-events');
    await expectVisible(page, '安全事件', { exact: true });
    await expectVisible(page, '请求 ID');
  });
});

test.describe('M7 视频生成', () => {
  test('视频生成页展示模型选择与参数表单', async ({ page }) => {
    await page.goto('/studio/video');
    await expectVisible(page, '视频生成', { exact: true });
    await expectVisible(page, '生成视频');
    await expectVisible(page, '反向提示词');
  });
});

test.describe('M7 组织架构', () => {
  test('组织架构页可真实新建一个部门', async ({ page }) => {
    await page.goto('/permissions/departments');
    await expectVisible(page, '组织架构', { exact: true });

    await page.getByRole('button', { name: /新建部门/ }).click();
    const modal = page.locator('.n-modal').filter({ hasText: '新建部门' });
    await expect(modal).toBeVisible({ timeout: 15_000 });
    await expectVisible(modal, '部门名称');

    const name = `E2E 部门 ${Date.now()}`;
    await modal.locator('input').first().fill(name);
    await modal.getByRole('button', { name: '保存', exact: true }).click();

    await expectVisible(page, name);
  });
});
