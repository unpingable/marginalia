import { defineConfig } from '@playwright/test';

export default defineConfig({
  testDir: '.', testMatch: 'research.spec.ts', workers: 1, retries: 0, timeout: 150_000,
  use: {baseURL: 'http://127.0.0.1:18768', trace: 'retain-on-failure'},
});
