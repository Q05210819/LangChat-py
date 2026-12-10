import path from 'node:path';

import { defineConfig } from '@playwright/test';

/**
 * Phase-1 acceptance E2E.
 *
 * Run from `frontend/` with the real backend and the controlled
 * OpenAI-compatible upstream already running:
 *
 *   LANGNEXA_BOOTSTRAP_ADMIN_PASSWORD=... pnpm exec playwright test
 *
 * Tokens/screenshots are written outside the repository (`.local/` is ignored).
 */
const acceptDir = path.resolve(process.cwd(), '../.local/accept');

export default defineConfig({
  testDir: './tests/e2e',
  outputDir: path.join(acceptDir, 'playwright-results'),
  fullyParallel: false,
  workers: 1,
  timeout: 120_000,
  expect: { timeout: 20_000 },
  reporter: [
    ['list'],
    ['html', { open: 'never', outputFolder: path.join(acceptDir, 'playwright-report') }],
  ],
  use: {
    baseURL: 'http://127.0.0.1:5888',
    viewport: { width: 1440, height: 1000 },
    locale: 'zh-CN',
    screenshot: 'only-on-failure',
    trace: 'retain-on-failure',
    video: 'off',
  },
  projects: [
    {
      name: 'setup',
      testMatch: /auth\.setup\.ts/,
    },
    {
      name: 'phase1',
      testMatch: /phase1\.spec\.ts/,
      dependencies: ['setup'],
      use: {
        storageState: path.join(acceptDir, 'playwright-admin.json'),
      },
    },
    {
      name: 'phase2',
      testMatch: /phase2-m7\.spec\.ts$/,
      dependencies: ['setup'],
      use: {
        storageState: path.join(acceptDir, 'playwright-admin.json'),
      },
    },
    {
      name: 'phase2-permissions',
      testMatch: /phase2-m7-permissions\.spec\.ts$/,
    },
  ],
  webServer: {
    command:
      'pnpm -F @vben/web-naive exec vite --mode development --port 5888 --strictPort',
    url: 'http://127.0.0.1:5888',
    reuseExistingServer: true,
    timeout: 180_000,
  },
});
