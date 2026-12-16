import { test, expect } from '@playwright/test'
test('pipeline graph shows live, waiting, failed and completed stages with honest progress', async ({
  page,
}) => {
  expect((await page.request.get('/api/v1/bootstrap')).headers()['x-platform-mock']).toBe('true')
  expect(
    (
      await page.request.post('/api/v1/auth/login', {
        data: { login: 'admin', password: 'PlatformDemo2026!' },
      })
    ).ok(),
  ).toBeTruthy()
  const apps = await (await page.request.get('/api/v1/projects/lectify/applications')).json(),
    app = apps.find((a: any) => a.name === 'Lectify')
  const now = Date.now() / 1000
  let status = 'running'
  let steps = [
    ['checkout', 'succeeded'],
    ['toolchain', 'succeeded'],
    ['validate', 'succeeded'],
    ['generate', 'running'],
    ['tests', 'queued'],
    ['build/api', 'queued'],
    ['publish/api', 'queued'],
    ['manifest', 'queued'],
    ['release', 'queued'],
  ].map(([name, status], i) => ({
    name,
    status,
    startedAt: status === 'queued' ? 0 : now - 80 + i * 6,
    finishedAt: status === 'succeeded' ? now - 74 + i * 6 : null,
  }))
  await page.route(
    '**/api/v1/applications/' + app.id + '/delivery/operations/graph-review',
    (route) =>
      route.fulfill({
        json: {
          id: 'graph-review',
          applicationId: app.id,
          environmentId: null,
          kind: 'build',
          status,
          createdAt: now - 90,
          startedAt: now - 80,
          finishedAt: status === 'running' ? null : now,
          steps,
          result: null,
          error: null,
        },
      }),
  )
  const root = '/deployments/' + app.id + '/operations/graph-review'
  await page.goto(root)
  await expect(
    page.getByRole('progressbar', { name: 'Прогресс записанных шагов' }),
  ).toHaveAttribute('aria-valuenow', '3')
  await expect(page.locator('.pipeline-node')).toHaveCount(4)
  await expect(page.locator('.pipeline-node[data-status="running"]')).toHaveCount(1)
  await expect(page.locator('.pipeline-node[data-status="queued"]')).toHaveCount(2)
  await expect(page.getByText('Оставшееся время пока неизвестно', { exact: true })).toBeVisible()
  await page.screenshot({ path: test.info().outputPath('pipeline-desktop.png'), fullPage: true })
  await page.locator('.pipeline-node').filter({ hasText: 'Образы' }).click()
  await expect(page.locator('.pipeline-inspector h3')).toHaveText('Образы')
  await expect(page.locator('.pipeline-inspector .delivery-step-row')).toHaveCount(2)
  await page.setViewportSize({ width: 390, height: 844 })
  await expect
    .poll(() => page.locator('main').evaluate((el) => el.getBoundingClientRect().width))
    .toBeGreaterThan(340)
  await expect
    .poll(() => page.evaluate(() => document.documentElement.scrollWidth <= innerWidth))
    .toBeTruthy()
  await page.screenshot({ path: test.info().outputPath('pipeline-mobile.png'), fullPage: true })
  status = 'failed'
  steps = steps.map((s) =>
    s.name === 'generate' ? { ...s, status: 'failed', finishedAt: now } : s,
  )
  await page.reload()
  await expect(page.locator('.pipeline-node[data-status="failed"]')).toHaveCount(1)
  status = 'succeeded'
  steps = steps.map((s) => ({ ...s, status: 'succeeded', startedAt: now - 80, finishedAt: now }))
  await page.reload()
  await expect(page.getByRole('progressbar')).toHaveAttribute('aria-valuenow', '9')
  await expect(page.locator('.pipeline-node[data-status="succeeded"]')).toHaveCount(4)
  await expect(page.locator('.pipeline-live-note')).toHaveCount(0)
  status = 'queued'
  steps = []
  await page.reload()
  await expect(page.getByText('Ожидание первого шага', { exact: true })).toBeVisible()
  await expect(page.getByRole('progressbar')).toHaveCount(0)
  const iconHref = await page.locator('link[rel="icon"]').getAttribute('href')
  const icon = iconHref!.startsWith('data:image/svg+xml,')
    ? decodeURIComponent(iconHref!.slice('data:image/svg+xml,'.length))
    : await (await page.request.get(iconHref!)).text()
  expect(icon).toContain('M4 3h7v8H3')
  expect(icon).not.toContain('<text')
})
