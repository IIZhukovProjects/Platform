import { test, expect, type Page } from '@playwright/test'
async function setup(page: Page, modern = true) {
  expect((await page.request.get('/api/v1/bootstrap')).headers()['x-platform-mock']).toBe('true')
  await page.request.post('/api/v1/auth/login', {
    data: { login: 'admin', password: 'PlatformDemo2026!' },
  })
  const envelope = await (await page.request.get('/api/v1/vps')).json()
  const hosts = Object.values(envelope.entities.vps) as any[]
  const source = hosts[0]
  const target = {
    ...source,
    id: 'target-fixture',
    name: 'Target fixture',
    preparationState: 'ready',
  }
  source.allowedActions = modern
    ? [...source.allowedActions, 'vps.migrate']
    : source.allowedActions.filter((a: string) => a !== 'vps.migrate')
  source.preparationState = 'ready'
  await page.route('**/api/v1/vps?*', (route) =>
    route.fulfill({
      json: {
        data: [source, target].map((h) => ({ type: 'vps', id: h.id })),
        entities: { vps: { [source.id]: source, [target.id]: target } },
      },
    }),
  )
  await page.route('**/api/v1/vps/' + source.id, (route) =>
    route.fulfill({
      json: { data: { type: 'vps', id: source.id }, entities: { vps: { [source.id]: source } } },
    }),
  )
  await page.route('**/api/v1/vps/' + source.id + '/migrations', (route) =>
    route.fulfill({ json: [] }),
  )
  return { source, target, root: '/vps/' + source.id }
}
test('blocked migration cannot execute or detach, and filters source out', async ({ page }) => {
  const m = await setup(page)
  let started = 0
  await page.route('**/api/v1' + m.root + '/migration-plans', (route) => {
    expect(route.request().postDataJSON()).toEqual({
      targetVpsId: m.target.id,
      pipeline: 'workloads',
    })
    return route.fulfill({
      json: {
        id: 'plan',
        sourceVpsId: m.source.id,
        targetVpsId: m.target.id,
        pipeline: 'workloads',
        expiresAt: Date.now() / 1000 + 300,
        items: [
          {
            id: 'db',
            kind: 'data',
            label: 'Database',
            method: 'backup and restore',
            blockers: ['Need verified backup'],
          },
        ],
        blockers: [],
        canExecute: false,
      },
    })
  })
  await page.route('**/api/v1' + m.root + '/migrations', (route) => {
    if (route.request().method() === 'GET') return route.fulfill({ json: [] })
    started++
    return route.fulfill({ json: {} })
  })
  await page.goto(m.root + '/migration')
  await page.getByLabel('Целевая VPS').click()
  await expect(page.getByRole('option', { name: m.source.name, exact: true })).toHaveCount(0)
  await page.getByRole('option', { name: 'Target fixture', exact: true }).click()
  await expect(
    page.getByLabel('Целевая VPS').locator('option[value="' + m.source.id + '"]'),
  ).toHaveCount(0)
  await page.getByRole('button', { name: 'Подготовить план' }).click()
  await expect(page.getByText('Need verified backup')).toBeVisible()
  await expect(page.getByRole('button', { name: 'Подтвердить перенос' })).toBeDisabled()
  expect(started).toBe(0)
})
test('operation persists in URL, reloads and retries same parent without detach success', async ({
  page,
}) => {
  const m = await setup(page)
  const op = {
    id: 'migration-fixture',
    planId: 'plan',
    status: 'failed',
    steps: [
      { id: 'data', label: 'Restore database', status: 'failed', message: 'Target unavailable' },
    ],
    remainingSourceConsumers: ['database-fixture'],
    canDetach: false,
  }
  let retries = 0
  await page.route('**/api/v1' + m.root + '/migrations/' + op.id, (route) =>
    route.fulfill({ json: op }),
  )
  await page.route('**/api/v1' + m.root + '/migrations/' + op.id + '/retry', (route) => {
    retries++
    expect(route.request().headers()['idempotency-key']).toBeTruthy()
    return route.fulfill({ status: 202, json: op })
  })
  await page.goto(m.root + '/migration?operation=' + op.id)
  await expect(page.getByText('Target unavailable')).toBeVisible()
  await page.reload()
  await expect(page.getByText('database-fixture')).toBeVisible()
  await page.getByRole('button', { name: 'Продолжить перенос' }).click()
  await expect.poll(() => retries).toBe(1)
  await expect(
    page.getByRole('link', { name: 'Проверить и отсоединить исходную VPS' }),
  ).toHaveCount(0)
})
test('old API does not expose migration controls', async ({ page }) => {
  const m = await setup(page, false)
  await page.goto(m.root + '/migration')
  await expect(page.getByText('Раздел недоступен или недостаточно прав.')).toBeVisible()
  await expect(page.getByRole('button', { name: 'Подготовить план' })).toHaveCount(0)
})

test('confirmed migration uses idempotency key and shows DNS wait without new start', async ({
  page,
}) => {
  const m = await setup(page)
  const op = {
    id: 'migration-new',
    planId: 'plan',
    status: 'running',
    steps: [
      {
        id: 'ingress',
        label: 'Ingress',
        status: 'running',
        message: 'Update DNS A record to target',
      },
    ],
    canDetach: false,
  }
  let starts = 0
  await page.route('**/api/v1' + m.root + '/migration-plans', (route) =>
    route.fulfill({
      json: {
        id: 'plan',
        sourceVpsId: m.source.id,
        targetVpsId: m.target.id,
        pipeline: 'workloads',
        expiresAt: Date.now() / 1000 + 300,
        items: [
          {
            id: 'app',
            kind: 'application',
            label: 'App',
            method: 'rolling-with-gateway',
            blockers: [],
          },
        ],
        blockers: [],
        canExecute: true,
      },
    }),
  )
  await page.route('**/api/v1' + m.root + '/migrations', (route) => {
    if (route.request().method() === 'GET') return route.fulfill({ json: [] })
    starts++
    expect(route.request().postDataJSON()).toEqual({ planId: 'plan' })
    expect(route.request().headers()['idempotency-key']).toBeTruthy()
    return route.fulfill({ status: 202, json: op })
  })
  await page.route('**/api/v1' + m.root + '/migrations/' + op.id, (route) =>
    route.fulfill({ json: op }),
  )
  await page.goto(m.root + '/migration')
  await page.getByLabel('Целевая VPS').click()
  await page.getByRole('option', { name: 'Target fixture', exact: true }).click()
  await page.getByRole('button', { name: 'Подготовить план' }).click()
  await expect(page.getByText('Перенос реплик и внутреннего шлюза')).toBeVisible()
  await page.getByRole('button', { name: 'Подтвердить перенос' }).click()
  await expect(page).toHaveURL(new RegExp('operation=' + op.id))
  await expect(page.getByText('Update DNS A record to target')).toBeVisible()
  await expect(page.getByRole('button', { name: 'Подтвердить перенос' })).toBeDisabled()
  expect(starts).toBe(1)
})

test('history reopens failed migration after fresh navigation', async ({ page }) => {
  const m = await setup(page)
  const op = {
    id: 'migration-history',
    planId: 'plan',
    status: 'failed',
    steps: [],
    error: 'Needs recovery',
    canDetach: false,
  }
  await page.route('**/api/v1' + m.root + '/migrations', (route) => route.fulfill({ json: [op] }))
  await page.route('**/api/v1' + m.root + '/migrations/' + op.id, (route) =>
    route.fulfill({ json: op }),
  )
  await page.goto(m.root + '/migration')
  await expect(page).toHaveURL(new RegExp('operation=' + op.id))
  await expect(page.getByText('Needs recovery')).toBeVisible()
  await expect(page.getByRole('heading', { name: 'История переносов' })).toBeVisible()
})

test('member cannot enter migration even with stale VPS capability', async ({ page }) => {
  const m = await setup(page)
  await page.route('**/api/v1/bootstrap', async (route) => {
    const response = await route.fetch()
    const body = await response.json()
    body.user.platformRole = 'member'
    body.session.permissions = []
    body.scopedPermissions = []
    await route.fulfill({ json: body })
  })
  let requests = 0
  await page.route('**/api/v1' + m.root + '/migrations', (route) => {
    requests++
    return route.fulfill({ json: [] })
  })
  await page.goto(m.root + '/migration')
  await expect(page.getByText('Раздел недоступен или недостаточно прав.')).toBeVisible()
  await expect(page.getByRole('button', { name: 'Подготовить план' })).toHaveCount(0)
  expect(requests).toBe(0)
})
