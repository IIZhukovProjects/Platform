import { test, expect } from '@playwright/test'
test('bell remains fixed when unread events appear and clear, on desktop and phone', async ({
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
  await page.route('**/api/v1/configurations', (r) =>
    r.fulfill({
      status: 503,
      json: { error: { code: 'SOURCE_UNAVAILABLE', message: 'Test source unavailable' } },
    }),
  )
  for (const width of [1440, 390]) {
    await page.setViewportSize({ width, height: 900 })
    await page.goto('/profile')
    const bell = page.getByRole('button', { name: 'Уведомления', exact: true })
    await expect(bell).toBeVisible()
    const shape = () =>
      bell.evaluate((el) => {
        const b = el.getBoundingClientRect(),
          i = el.querySelector('.notification-icon')!.getBoundingClientRect()
        return [b.x, b.y, b.width, b.height, i.x - b.x, i.y - b.y, i.width, i.height]
      })
    const empty = await shape()
    await page.goto('/configurations')
    await expect(page.locator('.notification-count')).toHaveText('1')
    expect(await shape()).toEqual(empty)
    await bell.click()
    await page.getByRole('button', { name: 'Очистить', exact: true }).click()
    await page.keyboard.press('Escape')
    await expect(page.locator('.notification-count')).toBeHidden()
    expect(await shape()).toEqual(empty)
  }
})
test('direct server navigation has semantic status colors without application CSS', async ({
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
  await page.route('**/api/v1/vps?*', async (route) => {
    const response = await route.fetch(),
      body = await response.json()
    Object.values(body.entities.vps).forEach((host: any, index) => {
      host.preparationState = 'ready'
      host.maintenance = false
      host.availability = ['reachable', 'unreachable', 'unknown'][index % 3]
    })
    await route.fulfill({ response, json: body })
  })
  await page.goto('/vps')
  const icons = page.locator('.vps-list-table [role="img"]')
  await expect(icons).toHaveCount(3)
  const colors = await icons.evaluateAll((els) => els.map((el) => getComputedStyle(el).color))
  expect(new Set(colors).size).toBe(3)
  expect(colors[0]).toBe('rgb(36, 130, 79)')
  expect(colors[1]).toBe('rgb(197, 53, 53)')
  expect(colors[2]).toBe('rgb(178, 112, 0)')
})
test('overflow menu dots are centered beside the edit action', async ({ page }) => {
  expect((await page.request.get('/api/v1/bootstrap')).headers()['x-platform-mock']).toBe('true')
  expect(
    (
      await page.request.post('/api/v1/auth/login', {
        data: { login: 'admin', password: 'PlatformDemo2026!' },
      })
    ).ok(),
  ).toBeTruthy()
  await page.route('**/api/v1/traffic/pools/layout-review', (route) =>
    route.fulfill({
      json: {
        id: 'layout-review',
        revision: 1,
        spec: {
          name: 'Review pool',
          acmeEmail: 'admin@example.invalid',
          nodes: [],
          backends: [],
          routes: [],
        },
      },
    }),
  )
  await page.route('**/api/v1/traffic/pools/layout-review/deployments', (route) =>
    route.fulfill({ json: [] }),
  )
  await page.route('**/api/v1/traffic/pools/layout-review/certificates', (route) =>
    route.fulfill({ json: { domains: [], operationId: null, status: 'idle', error: null } }),
  )
  for (const width of [1440, 390]) {
    await page.setViewportSize({ width, height: 900 })
    await page.goto('/traffic/layout-review')
    const summary = page.locator('.proxy-menu > summary')
    await expect(summary).toBeVisible()
    const box = (await summary.boundingBox())!,
      icon = (await summary.locator('svg').boundingBox())!
    expect(Math.abs(box.x + box.width / 2 - icon.x - icon.width / 2)).toBeLessThan(1)
    expect(Math.abs(box.y + box.height / 2 - icon.y - icon.height / 2)).toBeLessThan(1)
    await summary.click()
    await expect(page.locator('.proxy-menu')).toHaveAttribute('open', '')
  }
})
