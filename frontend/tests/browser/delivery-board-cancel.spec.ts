import { expect, test } from '@playwright/test'

test('deployment groups stack and a cancelled failure stays in history', async ({ page }) => {
  expect((await page.request.get('/api/v1/bootstrap')).headers()['x-platform-mock']).toBe('true')
  await page.request.post('/api/v1/auth/login', {
    data: { login: 'admin', password: 'PlatformDemo2026!' },
  })
  const overview = await (await page.request.get('/api/v1/deployments')).json()
  const app = overview.applications[0]
  const operation = {
    id: 'failed-build-ui',
    applicationId: app.id,
    environmentId: null,
    kind: 'build',
    status: 'failed',
    canCancel: true,
    error: 'Ошибка подготовки тестового образа',
    createdAt: Date.now() / 1000,
    steps: [],
    result: null,
  }
  overview.deliveries[app.id].operations = [operation]
  const apiPath = '**/api/v1/applications/' + app.id + '/delivery/operations/' + operation.id
  await page.route('**/api/v1/deployments', (route) => route.fulfill({ json: overview }))
  await page.route(apiPath, (route) => route.fulfill({ json: operation }))
  await page.route(apiPath + '/cancel', (route) => {
    expect(route.request().method()).toBe('POST')
    operation.status = 'cancelled'
    operation.canCancel = false
    return route.fulfill({ json: { id: operation.id, status: operation.status } })
  })

  await page.goto('/deployments')
  const groups = page.locator('.delivery-board-project')
  await expect(groups.nth(1)).toBeVisible()
  expect(
    await groups.evaluateAll(([first, second]) => {
      const a = first.getBoundingClientRect()
      const b = second.getBoundingClientRect()
      return Math.abs(a.left - b.left) < 1 && b.top >= a.bottom - 1
    }),
  ).toBe(true)
  await page.setViewportSize({ width: 390, height: 900 })
  await expect.poll(() => page.evaluate(() => document.documentElement.scrollWidth)).toBe(390)

  const path = '/deployments/' + app.id + '/operations/' + operation.id
  const attention = page.locator('.delivery-board-attention')
  const link = page.locator('a[href="' + path + '"]')
  const row = attention.locator('li').filter({ has: link })
  await row.getByRole('button', { name: /Отменить операцию/ }).click()
  await page
    .getByRole('dialog')
    .getByRole('button', { name: /Подтвердить/ })
    .click()
  await expect(link).toHaveCount(0)

  await page.goto(path)
  await expect(page.locator('.panel-head').getByText('Отменено', { exact: true })).toBeVisible()
  await expect(page.getByText(operation.error, { exact: true })).toBeVisible()
  await expect(page.getByRole('button', { name: 'Отменить', exact: true })).toHaveCount(0)
})
