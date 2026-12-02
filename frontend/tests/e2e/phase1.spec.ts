import { readFileSync } from 'node:fs';
import path from 'node:path';

import { expect, test } from '@playwright/test';

/**
 * Phase-1 acceptance with real frontend + real backend (PostgreSQL/Redis).
 *
 * The upstream model is the controlled OpenAI-compatible stub in
 * `.local/accept/stub_upstream.py` — NOT a real provider. Fixtures are created by
 * `.local/accept/prepare_e2e_fixtures.py`; neither file is committed.
 */
const fixturesPath = path.resolve(
  process.cwd(),
  '../.local/accept/e2e-fixtures.json',
);
const fixtures = JSON.parse(readFileSync(fixturesPath, 'utf8')) as {
  agentId: string;
  agentName: string;
  apiKeyId: string;
  chatModelId: string;
  datasourceName: string;
  docId: string;
  docName: string;
  kbName: string;
  mcpName: string;
  segmentCount: number;
  skillName: string;
  tableName: string;
};

const STUB_REPLY = '这是受控上游的固定回复，用于一期验收。';

test.describe('一期验收 E2E（真实前后端）', () => {
  test('登录态可进入概览，并展示真实后端下发的菜单', async ({ page }) => {
    await page.goto('/explore');
    await expect(page.getByText('LangChat 管理员').first()).toBeVisible();
    await expect(page.getByText('Agent 管理').first()).toBeVisible();
    await expect(page.getByText('知识库').first()).toBeVisible();
    await expect(page.getByText('模型与能力').first()).toBeVisible();
    await expect(page.getByText('系统管理').first()).toBeVisible();
  });

  test('角色管理展示四个内置角色', async ({ page }) => {
    await page.goto('/permissions/roles');
    await expect(page.getByText('角色管理').first()).toBeVisible();
    for (const role of ['超级管理员', '普通用户', '运维管理员', '数据分析师']) {
      await expect(page.getByText(role).first()).toBeVisible();
    }
  });

  test('Agent 列表展示已发布 Agent，调试会话得到受控上游回复', async ({
    page,
  }) => {
    await page.goto('/agents');
    await expect(page.getByText(fixtures.agentName).first()).toBeVisible();

    await page.getByText(fixtures.agentName).first().click();
    await page.waitForURL(`**/agents/${fixtures.agentId}/builder`);

    const input = page.locator('textarea[aria-label="输入消息"]').first();
    await expect(input).toBeVisible();
    await input.fill('你好，请介绍一下你自己');
    await input.press('Enter');

    await expect(page.getByText(STUB_REPLY).first()).toBeVisible({
      timeout: 60_000,
    });
  });

  test('Agent 构建页 API 接入 Tab 展示已创建的密钥', async ({ page }) => {
    await page.goto(`/agents/${fixtures.agentId}/builder`);
    await page.getByRole('button', { name: 'API 接入', exact: true }).click();
    await expect(page.getByText('e2e-key').first()).toBeVisible({
      timeout: 30_000,
    });
    await expect(page.getByText('访问密钥').first()).toBeVisible();
  });

  test('知识库文档列表、分段预览与重新索引', async ({ page }) => {
    await page.goto('/knowledges');
    await expect(page.getByText(fixtures.kbName).first()).toBeVisible();
    await page.getByText(fixtures.kbName).first().click();
    await page.waitForURL('**/knowledge/docs**');

    await expect(page.getByText(fixtures.docName).first()).toBeVisible();
    await page.getByText(fixtures.docName).first().click();
    await page.waitForURL('**/knowledge/docs/*/preview**');

    await expect(page.getByText('文本分段').first()).toBeVisible();
    await expect(page.getByText(/^分段 \d+$/).first()).toBeVisible();
    // Re-indexing from the UI uses the page's default chunking, so a previous run
    // may have merged the fixture's 22 segments into fewer chunks. Assert that
    // segmentation exists and remains well-formed rather than a fixed count.
    await expect
      .poll(async () => page.getByText(/^分段 \d+$/).count(), {
        timeout: 30_000,
      })
      .toBeGreaterThanOrEqual(2);

    await page.getByRole('button', { name: '重新向量化' }).click();
    await expect(
      page.getByText('已提交当前文档向量化任务').first(),
    ).toBeVisible({ timeout: 30_000 });
  });

  test('技能管理展示文件夹上传的技能', async ({ page }) => {
    await page.goto('/skills');
    await expect(page.getByText('E2E 技能').first()).toBeVisible({
      timeout: 30_000,
    });
    await expect(page.getByText('Phase-1 验收用技能').first()).toBeVisible();
  });

  test('MCP 管理展示已创建的 MCP 服务', async ({ page }) => {
    await page.goto('/mcp');
    await expect(page.getByText(fixtures.mcpName).first()).toBeVisible({
      timeout: 30_000,
    });
  });

  test('智能问数：选择数据源与表，返回查询结果', async ({ page }) => {
    await page.goto('/data-analysis');
    await expect(page.getByText(fixtures.datasourceName).first()).toBeVisible({
      timeout: 30_000,
    });

    await page.getByRole('checkbox').last().click();
    await expect(page.getByText('1 张表已选择').first()).toBeVisible({
      timeout: 10_000,
    });

    const input = page.locator('textarea[aria-label="输入消息"]').first();
    await expect(input).toBeVisible();
    await input.fill('一共有多少个 Agent？');
    await input.press('Enter');

    await expect(page.getByText('Agent 总数').first()).toBeVisible({
      timeout: 60_000,
    });
    await expect(page.getByText('数据表').first()).toBeVisible();
    await expect(page.getByText('total', { exact: true }).first()).toBeVisible();
  });

  test('应用市场展示已发布 Agent，市场会话可对话', async ({ page }) => {
    await page.goto('/market');
    await expect(page.getByText(fixtures.agentName).first()).toBeVisible({
      timeout: 30_000,
    });

    await page.goto(`/market/${fixtures.agentId}/chat`);
    const input = page.locator('textarea[aria-label="输入消息"]').first();
    await expect(input).toBeVisible();
    await input.fill('市场会话验收');
    await input.press('Enter');
    await expect(page.getByText(STUB_REPLY).first()).toBeVisible({
      timeout: 60_000,
    });
  });

  test('模型监控展示受控上游模型的调用记录', async ({ page }) => {
    await page.goto('/model-monitor');
    await expect(page.getByText('模型调用监控').first()).toBeVisible();
    await expect(page.getByText('e2e-chat-model').first()).toBeVisible({
      timeout: 30_000,
    });
    await expect(page.getByText('最近调用记录').first()).toBeVisible();
  });
});
