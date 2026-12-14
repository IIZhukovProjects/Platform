import { test, expect, type Page } from '@playwright/test'
async function login(page: Page) {
  expect((await page.request.get('/api/v1/bootstrap')).headers()['x-platform-mock']).toBe('true')
  expect(
    (
      await page.request.post('/api/v1/auth/login', {
        data: { login: 'admin', password: 'PlatformDemo2026!' },
      })
    ).ok(),
  ).toBeTruthy()
}
test('VPS live filters, usage fallback, compact toolbar and metadata editing', async ({ page }) => {
  await login(page)
  const errors: string[] = []
  page.on('pageerror', (error) => errors.push(error.message))
  // Supply an agent observation while retaining the actual mock server list/filter contract.
  await page.route('**/api/v1/vps?*', async (route) => {
    const response = await route.fetch(),
      body = await response.json()
    for (const host of Object.values(body.entities?.vps ?? {}) as any[]) {
      host.usage = { cpuRatio: 0.25, memoryUsedBytes: 1073741824, diskUsedBytes: 2147483648 }
      host.capacity = { cpuCores: 4, memoryBytes: 4294967296, diskBytes: 8589934592 }
    }
    await route.fulfill({ response, json: body })
  })
  await page.goto('/vps')
  await expect(page.getByRole('button', { name: 'Найти', exact: true })).toHaveCount(0)
  await expect(page.getByRole('columnheader', { name: 'Наблюдение', exact: true })).toHaveCount(0)
  await expect(page.getByRole('columnheader').last()).toHaveText('Статус')
  await expect(page.getByText('1 / 4 vCPU', { exact: true }).first()).toBeVisible()
  await expect(page.getByText('1 GiB / 4 GiB', { exact: true }).first()).toBeVisible()
  const table = page.locator('.vps-list-table table'),
    statusIcon = page
      .locator('.vps-list-table tbody tr')
      .first()
      .locator('td:last-child [role="img"]')
  const tableBox = (await table.boundingBox())!,
    iconBox = (await statusIcon.boundingBox())!
  expect(tableBox.x + tableBox.width - iconBox.x - iconBox.width).toBeLessThanOrEqual(24)
  expect(
    await page
      .locator('.vps-usage strong')
      .first()
      .evaluate((element) => Number(getComputedStyle(element).fontWeight)),
  ).toBeGreaterThanOrEqual(600)
  const search = page.getByRole('searchbox', { name: 'Поиск серверов', exact: true })
  const filtered = page.waitForResponse(
    (response) =>
      new URL(response.url()).pathname === '/api/v1/vps' &&
      new URL(response.url()).searchParams.get('q') === 'lectify',
  )
  await search.fill('lectify')
  await filtered
  const statusRequest = page.waitForResponse(
    (response) =>
      new URL(response.url()).pathname === '/api/v1/vps' &&
      new URL(response.url()).searchParams.get('preparationState') === 'failed',
  )
  await page.getByRole('combobox', { name: 'Состояние подготовки', exact: true }).click()
  await page.getByRole('option', { name: 'Ошибка', exact: true }).click()
  await statusRequest
  const root = '/vps/vps_lectify'
  await page.goto(root)
  await expect(page.locator('.vps-connection')).toBeVisible()
  for (const item of await page.locator('.vps-connection dd').all())
    expect((await item.boundingBox())!.width).toBeGreaterThan(150)
  await expect(
    page.getByRole('heading', { name: 'Кластеры данных на сервере', exact: true }),
  ).toBeVisible()
  const toolbar = page.getByRole('navigation', { name: 'Разделы сервера', exact: true })
  expect((await toolbar.textContent())?.trim()).toBe('')
  await expect(
    page.locator('.page-heading').getByRole('button', { name: 'Настройки сервера', exact: true }),
  ).toBeVisible()
  await page.screenshot({ path: test.info().outputPath('vps-overview.png'), fullPage: true })
  await page.goto(root + '/settings')
  const edit = page.getByRole('button', { name: 'Редактировать параметры', exact: true })
  await expect(edit).toBeVisible()
  await expect(page.getByRole('textbox', { name: 'Метки (JSON)', exact: true })).toHaveCount(0)
  await edit.click()
  const labels = page.getByRole('textbox', { name: 'Метки (JSON)', exact: true })
  const original = await labels.inputValue()
  await labels.fill('{bad')
  await expect(labels).toHaveAttribute('aria-invalid', 'true')
  await page.getByRole('button', { name: 'Отменить изменения', exact: true }).click()
  await edit.click()
  await labels.fill(JSON.stringify({ ui: 'review', ...JSON.parse(original) }, null, 2))
  expect(
    await labels.evaluate((element) => element.scrollHeight <= element.clientHeight + 1),
  ).toBeTruthy()
  await page.screenshot({ path: test.info().outputPath('vps-json-editor.png'), fullPage: true })
  const request = page.waitForRequest(
    (request) => request.method() === 'PATCH' && request.url().endsWith(root),
  )
  await page.getByRole('button', { name: 'Сохранить параметры', exact: true }).click()
  expect((await request).headers()['if-match']).toBeTruthy()
  await expect(edit).toBeVisible()
  await expect(page.getByText('ui: review', { exact: true })).toBeVisible()
  await edit.click()
  await labels.fill(original)
  await page.getByRole('button', { name: 'Сохранить параметры', exact: true }).click()
  await expect(edit).toBeVisible()
  await page.screenshot({ path: test.info().outputPath('vps-settings.png'), fullPage: true })
  await page.setViewportSize({ width: 390, height: 844 })
  await expect
    .poll(() => page.evaluate(() => document.documentElement.scrollWidth <= innerWidth))
    .toBeTruthy()
  await page.goto(root + '/configuration')
  await expect(page.getByRole('button', { name: 'Редактировать', exact: true })).toBeVisible()
  expect(
    (await page.getByRole('button', { name: 'Редактировать', exact: true }).textContent())?.trim(),
  ).toBe('')
  await page.screenshot({ path: test.info().outputPath('vps-configuration.png'), fullPage: true })
  expect(errors).toEqual([])
})

test('VPS shows its own site, collectors and available measurements without duplicate reads', async ({
  page,
}) => {
  await login(page)
  const host = 'vps_lectify'
  const root = '/vps/' + host
  const api = '**/api/v1/observability/zones'
  const zone = {
    id: 'north',
    name: 'Север',
    ingestionMode: 'available-site',
    primary: { vpsId: 'vps_hub' },
    recovery: { vpsId: host },
  }
  let reads = 0
  await page.route('**/api/v1' + root + '/prometheus-metrics?latest=true', (route) => {
    reads++
    return route.fulfill({
      json: {
        data: [{ id: 'cpu' }, { id: 'ram' }],
        entities: {
          metricSeries: {
            cpu: { metric: 'cpu_usage_ratio', points: [[new Date().toISOString(), 0]] },
            ram: { metric: 'memory_used_bytes', points: [] },
          },
        },
      },
    })
  })
  await page.route(api, (route) => route.fulfill({ json: [zone] }))
  await page.route(api + '/north/deployments', (route) =>
    route.fulfill({
      json: [
        { site: 'recovery', vpsId: 'other-host', status: 'failed' },
        {
          site: 'recovery',
          vpsId: host,
          status: 'succeeded',
          grafanaUrl: 'https://example.test',
          otlpUrl: 'https://example.test',
        },
      ],
    }),
  )
  await page.route(api + '/north/monitoring', (route) =>
    route.fulfill({ json: { vpsId: host, enabled: true } }),
  )
  await page.route(api + '/north/collectors', (route) =>
    route.fulfill({
      json: [
        {
          vpsId: 'other-host',
          status: 'succeeded',
          enabled: true,
          collectionTransport: 'wireguard',
        },
        {
          vpsId: host,
          status: 'succeeded',
          enabled: true,
          collectionTransport: 'icmp',
          lastSampleAt: '2026-12-14T12:00:00Z',
        },
      ],
    }),
  )
  await page.goto(root)
  const card = page.locator('.vps-observability')
  await expect(card.getByText('Есть метрики · CPU', { exact: true })).toBeVisible()
  await expect(card.getByText('Резервная площадка')).toBeVisible()
  await expect(card.getByText('Установлена', { exact: true })).toBeVisible()
  await expect(card.getByText(/Grafana.*Tempo.*OTLP/)).toBeVisible()
  await expect(card.getByText(/Alertmanager/)).toBeVisible()
  await expect(card.getByText(/ICMP.*Последняя точка/)).toBeVisible()
  await expect(card.getByText(/Сборщик площадки|WireGuard/)).toHaveCount(0)
  await expect(card.getByRole('link', { name: 'Сборщики зоны' })).toHaveAttribute(
    'href',
    '/observability/north/collectors',
  )
  expect(reads).toBe(1)
  await card.screenshot({ path: test.info().outputPath('vps-zone.png') })
  await page.setViewportSize({ width: 390, height: 844 })
  await expect.poll(() => card.evaluate((el) => el.scrollWidth <= el.clientWidth)).toBeTruthy()
  await card.screenshot({ path: test.info().outputPath('vps-zone-mobile.png') })
})

test('VPS distinguishes unconfirmed collectors from a successful empty response', async ({
  page,
}) => {
  await login(page)
  const api = '**/api/v1/observability/zones'
  const zone = { id: 'south', name: 'Юг', primary: { vpsId: 'vps_hub' } }
  await page.route(api, (route) => route.fulfill({ json: [zone] }))
  await page.route(api + '/south/monitoring', (route) =>
    route.fulfill({ body: 'null', contentType: 'application/json' }),
  )
  let attempt = 0
  await page.route(api + '/south/collectors', (route) =>
    ++attempt === 1
      ? route.fulfill({ status: 502, json: { error: { message: 'unavailable' } } })
      : route.fulfill({ json: [] }),
  )
  await page.goto('/vps/vps_lectify')
  const card = page.locator('.vps-observability')
  const retry = card.getByRole('button', { name: 'Повторить' })
  await expect(retry).toBeVisible()
  await expect(card.getByText(/нет назначений/)).toHaveCount(0)
  await retry.click()
  await expect(card.getByText(/нет назначений/)).toBeVisible()
  await expect(retry).toHaveCount(0)
})

test('VPS shows a built-in collector without assuming that metrics or another host’s services are available', async ({
  page,
}) => {
  await login(page)
  const api = '**/api/v1/observability/zones'
  const host = 'vps_lectify'
  await page.route(api, (route) =>
    route.fulfill({ json: [{ id: 'home', name: 'Основная зона', primary: { vpsId: host } }] }),
  )
  await page.route(api + '/home/monitoring', (route) =>
    route.fulfill({ json: { vpsId: 'another', enabled: true } }),
  )
  await page.route(api + '/home/collectors', (route) => route.fulfill({ json: [] }))
  await page.route(api + '/home/deployments', (route) =>
    route.fulfill({
      json: [
        {
          site: 'primary',
          vpsId: host,
          status: 'succeeded',
          grafanaUrl: 'https://example.test',
          otlpUrl: 'https://example.test',
        },
      ],
    }),
  )
  await page.route('**/api/v1/vps/' + host + '/prometheus-metrics?latest=true', (route) =>
    route.fulfill({ json: { data: [], entities: { metricSeries: {} } } }),
  )
  await page.goto('/vps/' + host)
  const card = page.locator('.vps-observability')
  await expect(card.getByText('В составе площадки')).toBeVisible()
  await expect(card.getByText('Нет измерений')).toBeVisible()
  await expect(card.getByText('Мониторинг платформы')).toHaveCount(0)
  await expect(card.getByText('Сборщик площадки')).toBeVisible()
  await expect(card.getByText('Самостоятельный сборщик VPS')).toHaveCount(0)
})

test('VPS does not request zone configuration without global zone read permission', async ({
  page,
}) => {
  await login(page)
  await page.route('**/api/v1/bootstrap', async (route) => {
    const response = await route.fetch()
    const body = await response.json()
    body.session.permissions = ['vps.read']
    body.user.platformRole = 'member'
    body.scopedPermissions = []
    await route.fulfill({ response, json: body })
  })
  let requests = 0
  page.on('request', (req) => {
    if (req.url().includes('/api/v1/observability/zones')) requests++
  })
  await page.goto('/vps/vps_lectify')
  await expect(page.locator('.vps-connection')).toBeVisible()
  await expect(page.locator('.vps-observability')).toHaveCount(0)
  expect(requests).toBe(0)
})
