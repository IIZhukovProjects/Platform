import { test, expect, type Page } from '@playwright/test'
import { parse } from 'yaml'
test.setTimeout(45000)
let cookies: Awaited<ReturnType<ReturnType<Page['context']>['storageState']>> | undefined
async function login(page: Page) {
  expect((await page.request.get('/api/v1/bootstrap')).headers()['x-platform-mock']).toBe('true')
  if (cookies) return page.context().addCookies(cookies.cookies)
  expect(
    (
      await page.request.post('/api/v1/auth/login', {
        data: { login: 'admin', password: 'PlatformDemo2026!' },
      })
    ).ok(),
  ).toBeTruthy()
  cookies = await page.context().storageState()
}
async function select(page: Page, name: string, option: string) {
  await page.getByRole('combobox', { name, exact: true }).click()
  await page.getByRole('option', { name: option, exact: true }).click()
}

test('zone settings use CAS, retain drafts on conflict and distinguish desired from installed recovery', async ({
  page,
}) => {
  await login(page)
  let zone = {
    id: 'ha-zone',
    name: 'HA zone',
    revision: 7,
    ingestionMode: 'two-receipt',
    primary: { vpsId: 'vps_hub', failureDomain: 'dc-a' },
    recovery: null as null | { vpsId: string; failureDomain: string },
    status: 'deployed',
    createdAt: new Date().toISOString(),
  }
  const writes: any[] = []
  await page.route('**/api/v1/observability/zones', (r) => r.fulfill({ json: [zone] }))
  await page.route('**/api/v1/observability/zones/ha-zone/deployments', (r) =>
    r.fulfill({
      json: [
        {
          site: 'recovery',
          vpsId: 'unrelated-old-vps',
          status: 'succeeded',
          operationId: 'old-recovery',
        },
      ],
    }),
  )
  await page.route('**/api/v1/observability/zones/ha-zone/collectors', (r) =>
    r.fulfill({ json: [] }),
  )
  await page.route('**/api/v1/observability/zones/ha-zone/journal-backup-schedule', (r) =>
    r.fulfill({ json: null }),
  )
  await page.route('**/api/v1/observability/zones/ha-zone', async (r) => {
    expect(r.request().method()).toBe('PUT')
    const body = r.request().postDataJSON()
    writes.push(body)
    if (writes.length === 1) {
      zone = { ...zone, revision: 8 }
      await r.fulfill({
        status: 412,
        json: { error: { code: 'revision_mismatch', message: 'Observability zone changed' } },
      })
    } else {
      zone = { ...zone, revision: 9, recovery: body.recovery, ingestionMode: body.ingestionMode }
      await r.fulfill({ json: zone })
    }
  })
  await page.goto('/observability/ha-zone')
  await page.getByRole('button', { name: 'Настроить площадки' }).click()
  const dialog = page.getByRole('dialog', { name: 'Настройки площадок' })
  await select(page, 'VPS', 'lectify-apps')
  await dialog.getByLabel('Домен отказа').fill('dc-b')
  await select(page, 'Режим приёма данных', 'Одна доступная площадка')
  await page.setViewportSize({ width: 390, height: 844 })
  await expect.poll(() => dialog.evaluate((el) => el.scrollWidth <= el.clientWidth)).toBeTruthy()
  await dialog.getByRole('button', { name: 'Сохранить', exact: true }).click()
  await expect(dialog.getByText('Настройки изменились на сервере', { exact: true })).toBeVisible()
  expect(writes).toEqual([
    {
      expectedRevision: 7,
      recovery: { vpsId: 'vps_lectify', failureDomain: 'dc-b' },
      ingestionMode: 'available-site',
    },
  ])
  await expect(dialog.getByLabel('Домен отказа')).toHaveValue('dc-b')
  await expect(dialog.getByRole('button', { name: 'Сохранить', exact: true })).toBeDisabled()
  await dialog.getByRole('button', { name: 'Загрузить актуальные настройки' }).click()
  await select(page, 'VPS', 'lectify-apps')
  await dialog.getByLabel('Домен отказа').fill('dc-b')
  await select(page, 'Режим приёма данных', 'Одна доступная площадка')
  await dialog.getByRole('button', { name: 'Сохранить', exact: true }).click()
  await expect(dialog).toBeHidden()
  expect(writes[1].expectedRevision).toBe(8)
  await expect(page.locator('.obs-zone-site')).toHaveCount(2)
  await expect(page.locator('a[href="/operations/old-recovery"]')).toHaveCount(0)
  await expect(page.getByText('Одна доступная площадка', { exact: true })).toBeVisible()
  await expect(page.locator('.obs-zone-site-row').first()).toHaveCSS('display', 'flex')
  await page.screenshot({ path: test.info().outputPath('zone-ha-mobile.png') })
})

test('traffic YAML keeps backup replicas and all advanced fields during unrelated edits', async ({
  page,
}) => {
  await login(page)
  const pool = {
    id: 'ha-pool',
    revision: 4,
    spec: {
      name: 'HA pool',
      acmeEmail: 'admin@example.invalid',
      nodes: [{ vpsId: 'v1', bindAddress: '203.0.113.1' }],
      backends: [
        {
          id: 'b',
          projectId: 'p',
          applicationId: 'a',
          environmentId: 'e',
          serviceId: 's',
          algorithm: 'round_robin',
          replicas: [
            { id: 'r1', vpsId: 'v1', port: 8080, weight: 1, state: 'ready', backup: false },
            { id: 'r2', vpsId: 'v2', port: 8080, weight: 1, state: 'ready', backup: true },
          ],
        },
      ],
      routes: [
        {
          id: 'r',
          hostname: 'example.test',
          pathPrefix: '/api/',
          backendPoolId: 'b',
          tls: 'automatic',
          stripPrefix: true,
          retryNonIdempotent: true,
          allowedMethods: ['GET', 'POST'],
          maxBodyBytes: 12345,
          upstreamTimeoutSeconds: 71,
        },
      ],
    },
  }
  let submitted: any
  await page.route('**/api/v1/traffic/pools/ha-pool', (r) => r.fulfill({ json: pool }))
  await page.route('**/api/v1/traffic/pools/ha-pool/import', async (r) => {
    submitted = r.request().postDataJSON()
    await r.fulfill({
      status: 503,
      json: { error: { code: 'SOURCE_UNAVAILABLE', message: 'Simulated failure' } },
    })
  })
  await page.goto('/traffic/ha-pool/edit')
  const field = page.getByRole('textbox', { name: 'YAML конфигурации' })
  const text = await field.inputValue()
  await field.fill(text.replace('HA pool', 'Renamed pool'))
  await page.getByRole('button', { name: 'Сохранить и применить', exact: true }).click()
  await expect.poll(() => submitted).toBeTruthy()
  const spec = parse(submitted.content)
  expect(submitted.revision).toBe(4)
  expect(spec.backends).toEqual(pool.spec.backends)
  expect(spec.routes).toEqual(pool.spec.routes)
  expect(spec.name).toBe('Renamed pool')
  await expect(field).toHaveValue(text.replace('HA pool', 'Renamed pool'))
})

test('traffic creation exposes backup roles and advanced routing with neutral defaults', async ({
  page,
}) => {
  await login(page)
  await page.goto('/traffic')
  await page.getByRole('button', { name: 'Создать пул', exact: true }).click()
  const dialog = page.getByRole('dialog', { name: 'Новый публичный прокси' })
  await dialog.getByRole('button', { name: 'Добавить сервис', exact: true }).click()
  await dialog.getByRole('button', { name: 'Добавить реплику', exact: true }).click()
  await select(page, 'Роль реплики', 'Резервная')
  await expect(
    dialog.getByText('Для резервных реплик нужна хотя бы одна готовая основная реплика.', {
      exact: true,
    }),
  ).toBeVisible()
  await select(page, 'Роль реплики', 'Основная')
  await dialog.getByRole('button', { name: 'Добавить маршрут', exact: true }).click()
  await dialog.getByText('Дополнительные параметры', { exact: true }).click()
  await expect(
    dialog.getByRole('checkbox', { name: 'Убирать префикс пути перед отправкой сервису' }),
  ).not.toBeChecked()
  await dialog.getByLabel('Префикс пути', { exact: true }).fill('/api')
  await dialog
    .getByRole('checkbox', { name: 'Убирать префикс пути перед отправкой сервису' })
    .check()
  await expect(
    dialog.getByText('Префикс должен заканчиваться на /.', { exact: true }),
  ).toBeVisible()
  await dialog.getByLabel('Префикс пути', { exact: true }).fill('/api/')
  await dialog.getByRole('checkbox', { name: 'Ограничить HTTP-методы' }).check()
  await expect(dialog.getByRole('checkbox', { name: 'GET', exact: true })).toBeChecked()
  await dialog.getByLabel('Таймаут сервиса, с', { exact: true }).fill('71')
  await page.setViewportSize({ width: 320, height: 844 })
  await expect.poll(() => dialog.evaluate((el) => el.scrollWidth <= el.clientWidth)).toBeTruthy()
  await dialog.getByLabel('Таймаут сервиса, с', { exact: true }).scrollIntoViewIfNeeded()
  await page.screenshot({ path: test.info().outputPath('traffic-route-options-mobile.png') })
})

test('new zone sends the selected ingestion mode without changing the existing placement contract', async ({
  page,
}) => {
  await login(page)
  let body: any
  const zone = {
    id: 'new-ha-zone',
    name: 'New HA zone',
    revision: 1,
    ingestionMode: 'available-site',
    primary: { vpsId: 'vps_hub', failureDomain: 'dc-a' },
    recovery: null,
    status: 'pending',
    createdAt: new Date().toISOString(),
  }
  await page.route('**/api/v1/observability/zones', async (route) => {
    if (route.request().method() === 'POST') {
      body = route.request().postDataJSON()
      await route.fulfill({ status: 201, json: zone })
    } else await route.fulfill({ json: body ? [zone] : [] })
  })
  await page.route('**/api/v1/observability/zones/new-ha-zone/deployments', (route) =>
    route.fulfill({ json: [] }),
  )
  await page.goto('/observability/zones')
  await page.getByRole('button', { name: 'Создать зону', exact: true }).click()
  const dialog = page.getByRole('dialog', { name: 'Новая зона', exact: true })
  await dialog.getByLabel('Название', { exact: true }).fill(zone.name)
  await select(page, 'VPS', 'platform-hub')
  await dialog.getByLabel('Домен отказа').fill('dc-a')
  await select(page, 'Режим приёма данных', 'Одна доступная площадка')
  await dialog.getByRole('button', { name: 'Создать и установить', exact: true }).click()
  await expect(page).toHaveURL(/observability\/new-ha-zone$/)
  expect(body).toEqual({
    name: zone.name,
    primary: zone.primary,
    recovery: null,
    ingestionMode: 'available-site',
  })
})

test('collector operations stay mounted across updates and refresh the list on completion', async ({
  page,
}) => {
  await login(page)
  const errors: string[] = []
  page.on('pageerror', (error) => errors.push(error.message))
  page.on('console', (message) => {
    if (/maximum update depth|React error #185/i.test(message.text())) errors.push(message.text())
  })
  const zone = {
    id: 'ops-zone',
    name: 'Зона',
    status: 'deployed',
    primary: { vpsId: 'vps_hub', failureDomain: 'dc-a' },
  }
  const api = '**/api/v1/observability/zones'
  await page.route(api, (route) => route.fulfill({ json: [zone] }))
  await page.route(api + '/ops-zone/deployments', (route) => route.fulfill({ json: [] }))
  let lists = 0,
    finishedReads = 0,
    activeReads = 0
  let complete = false
  await page.route(api + '/ops-zone/collectors', (route) => {
    lists++
    return route.fulfill({
      json: [
        { vpsId: 'vps_lectify', enabled: true, status: 'succeeded', operationId: 'collector-done' },
        {
          vpsId: 'other-host',
          enabled: true,
          status: complete ? 'succeeded' : 'running',
          operationId: 'collector-active',
        },
      ],
    })
  })
  await page.route('**/api/v1/operations/collector-*', (route) => {
    const id = route.request().url().split('/').pop()!
    if (id === 'collector-done') finishedReads++
    else activeReads++
    const status = id === 'collector-done' || complete ? 'succeeded' : 'running'
    return route.fulfill({
      json: { data: { id }, entities: { operations: { [id]: { id, status } } } },
    })
  })
  await page.goto('/observability/ops-zone/collectors')
  const done = page.locator('tr').filter({ hasText: 'collector-done' })
  const active = page.locator('tr').filter({ hasText: 'collector-active' })
  await expect(done.getByText('Завершено', { exact: true })).toHaveCount(2, { timeout: 5000 })
  await expect(active.getByText('Выполняется', { exact: true })).toHaveCount(2)
  expect(errors).toEqual([])
  await expect.poll(() => lists).toBe(2)
  const start = lists
  complete = true
  await expect(active.getByText('Завершено', { exact: true })).toHaveCount(2, { timeout: 5000 })
  expect(lists).toBe(start + 1)
  expect(activeReads).toBeGreaterThan(1)
  expect(finishedReads).toBeLessThanOrEqual(3)
  expect(errors).toEqual([])
})
