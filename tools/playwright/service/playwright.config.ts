import { defineConfig } from '@playwright/test';
export default defineConfig({
  testDir: '.', testMatch: 'persistence.spec.ts', workers: 1, retries: 0, timeout: 45_000,
  projects: [
    { name: 'chromium', use: { browserName: 'chromium' } },
    { name: 'firefox', use: { browserName: 'firefox' } },
  ],
  use: {baseURL: 'http://127.0.0.1:18767', trace: 'retain-on-failure'},
});
