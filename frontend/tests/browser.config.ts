import { defineConfig } from '@playwright/test'
import { fileURLToPath } from 'node:url'
import { dirname, resolve } from 'node:path'
const directory = dirname(fileURLToPath(import.meta.url))
const external = process.env.UI_BASE_URL
const port = process.env.UI_PORT ?? '5199',
  apiPort = process.env.UI_MOCK_PORT ?? '8019'
const baseURL = external ?? `http://127.0.0.1:${port}`
export default defineConfig({
  testDir: './browser',
  timeout: 420_000,
  expect: { timeout: 15_000 },
  workers: 1,
  reporter: 'list',
  outputDir: process.env.UI_TEST_OUTPUT ?? `../test-results/run-${process.pid}`,
  use: {
    baseURL,
    channel: 'chrome',
    headless: true,
    viewport: { width: 1440, height: 1000 },
    trace: 'retain-on-failure',
  },
  webServer: external
    ? undefined
    : [
        {
          command: `${process.env.UI_PYTHON ?? 'python3'} -m uvicorn mock.app:app --host 127.0.0.1 --port ${apiPort} --no-access-log`,
          cwd: process.env.UI_MOCK_ROOT ?? resolve(directory, '../..'),
          env: { PLATFORM_MOCK_PUBLIC_URL: baseURL, PYTHONDONTWRITEBYTECODE: '1' },
          url: `http://127.0.0.1:${apiPort}/api/v1/bootstrap`,
          timeout: 60_000,
          reuseExistingServer: false,
        },
        {
          command: `npm run dev -- --port ${port} --strictPort`,
          cwd: resolve(directory, '..'),
          env: { VITE_API_PROXY_TARGET: `http://127.0.0.1:${apiPort}` },
          url: baseURL,
          timeout: 60_000,
          reuseExistingServer: false,
        },
      ],
})
