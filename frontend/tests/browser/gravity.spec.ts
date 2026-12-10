import { test, expect, type Page, type APIRequestContext } from '@playwright/test'

const password = 'PlatformDemo2026!'
async function mockOnly(request: APIRequestContext) {
  const response = await request.get('/api/v1/bootstrap')
  expect(response.headers()['x-platform-mock'], 'Browser tests must never mutate a real API').toBe(
    'true',
  )
}
const sessions = new Map<string, Awaited<ReturnType<APIRequestContext['storageState']>>>()
async function login(page: Page, name = 'admin') {
  const request = page.request
  await mockOnly(request)
  const saved = sessions.get(name)
  if (saved) {
    await page.context().addCookies(saved.cookies)
    return
  }
  const response = await request.post('/api/v1/auth/login', { data: { login: name, password } })
  expect(response.ok()).toBeTruthy()
  sessions.set(name, await request.storageState())
}
async function get(request: APIRequestContext, path: string) {
  const response = await request.get('/api/v1' + path)
  expect(response.ok(), path).toBeTruthy()
  return response.json()
}
function records(body: any, kind: string): any[] {
  return Array.isArray(body)
    ? body
    : (body.data ?? []).map((ref: any) => body.entities[kind][ref.id])
}
async function choose(page: Page, name: string, value: string) {
  await page.getByRole('combobox', { name, exact: true }).click()
  await page.getByRole('option', { name: value, exact: true }).click()
}

test('all supported routes render in Gravity shell without a header on desktop and mobile', async ({
  page,
}, testInfo) => {
  await login(page)
  const projects = await get(page.request, '/projects'),
    apps = await get(page.request, '/projects/lectify/applications')
  const app = apps.find((a: any) => a.name === 'Lectify'),
    environments = await get(page.request, `/applications/${app.id}/environments`)
  const clusters = await get(page.request, '/data-clusters'),
    sources = await get(page.request, '/documentation/sources'),
    zones = await get(page.request, '/observability/zones')
  const pools = await get(page.request, '/traffic/pools'),
    configs = await get(page.request, '/configurations'),
    secrets = await get(page.request, '/secrets')
  const users = await get(page.request, '/users'),
    operations = records(await get(page.request, '/operations?limit=1'), 'operations')
  const routes = new Set<string>([
    '/',
    '/projects',
    '/users',
    '/roles',
    '/invitations',
    '/memberships',
    '/oidc-clients',
    '/vps',
    '/vps/new',
    '/data',
    '/data/new',
    '/data/targets',
    '/secrets',
    '/secrets/new',
    '/configurations',
    '/observability',
    '/observability/zones',
    '/operations',
    '/traffic',
    '/documentation',
    '/deployments',
    '/profile',
    '/profile/sessions',
    '/profile/password',
    '/profile/telegram',
  ])
  for (const p of projects)
    for (const suffix of ['', '/settings', '/repositories', '/deployments'])
      routes.add(`/projects/${p.id}${suffix}`)
  for (const suffix of [
    '',
    '/services',
    '/settings',
    '/repository',
    '/environments',
    '/delivery',
    '/observability',
  ])
    routes.add(`/applications/${app.id}${suffix}`)
  for (const suffix of [
    '',
    '/ssh',
    '/configuration',
    '/configuration-history',
    '/agent',
    '/metrics',
    '/operations',
    '/projects',
    '/compose',
    '/databases',
    '/terminal',
    '/settings',
    '/detach',
  ])
    routes.add('/vps/vps_lectify' + suffix)
  for (const c of clusters) {
    for (const suffix of ['', '/backups', '/settings', '/metrics'])
      routes.add(`/data/${c.id}${suffix}`)
    for (const resource of await get(page.request, `/data-clusters/${c.id}/resources`))
      routes.add(`/data/${c.id}/resources/${resource.id}`)
  }
  for (const env of environments)
    for (const suffix of ['', '/builds', '/history', '/settings'])
      routes.add(`/projects/lectify/deployments/${app.id}/${env.id}${suffix}`)
  for (const z of zones)
    for (const suffix of ['', '/collectors', '/backups'])
      routes.add(`/observability/${z.id}${suffix}`)
  for (const suffix of ['', '/metrics', '/logs', '/traces', '/alerts', '/zone'])
    routes.add('/projects/lectify/observability' + suffix)
  for (const source of sources)
    for (const suffix of ['', '/history', '/settings', '/workflow'])
      routes.add(`/documentation/${source.id}${suffix}`)
  for (const pool of pools)
    for (const suffix of ['', '/edit', '/metrics']) routes.add(`/traffic/${pool.id}${suffix}`)
  for (const config of configs)
    for (const suffix of ['', '/history', '/edit'])
      routes.add(`/configurations/${config.id}${suffix}`)
  for (const secret of secrets.slice(0, 2))
    for (const suffix of ['', '/versions', '/audit']) routes.add(`/secrets/${secret.id}${suffix}`)
  for (const user of users.slice(0, 2)) routes.add('/users/' + user.id)
  for (const operation of operations) routes.add('/operations/' + operation.id)
  const errors: string[] = []
  page.on('pageerror', (e) => errors.push(e.message))
  const top = new Set([
    '/',
    '/projects',
    '/users',
    '/vps',
    '/data',
    '/secrets',
    '/observability',
    '/traffic',
    '/documentation',
    '/deployments',
  ])
  for (const route of routes) {
    await page.goto(route)
    await expect(page).not.toHaveURL(/\/login/)
    if (/^\/projects\/[^/]+\/deployments\/[^/]+\/[^/]+$/.test(route))
      await expect(page.getByRole('navigation', { name: 'Разделы окружения' })).toBeVisible()
    else await expect(page.locator('main h1').first(), route).toBeVisible()
    await expect(
      page.getByText('Не удалось отобразить страницу', { exact: true }),
      route,
    ).toHaveCount(0)
    await expect(page.locator('header.topbar,header.orange-topbar')).toHaveCount(0)
    if (top.has(route)) {
      await page.waitForTimeout(150)
      await page.screenshot({
        path: testInfo.outputPath((route.slice(1) || 'overview') + '-desktop.png'),
        fullPage: true,
        animations: 'disabled',
      })
    }
    await page.setViewportSize({ width: 390, height: 844 })
    await expect(page.getByRole('button', { name: 'Открыть меню', exact: true })).toBeVisible()
    await expect
      .poll(() => page.locator('main').evaluate((el) => el.getBoundingClientRect().width), {
        message: route + ' mobile content',
      })
      .toBeGreaterThan(340)
    await expect
      .poll(() => page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), {
        message: route + ' mobile overflow',
      })
      .toBeTruthy()
    if (top.has(route))
      await page.screenshot({
        path: testInfo.outputPath((route.slice(1) || 'overview') + '-mobile.png'),
        fullPage: true,
        animations: 'disabled',
      })
    await page.setViewportSize({ width: 1440, height: 1000 })
    console.log('Checked ' + route)
  }
  expect(errors).toEqual([])
  await testInfo.attach('route-coverage', {
    body: JSON.stringify([...routes], null, 2),
    contentType: 'application/json',
  })
})

test('login, native field validation, user creation and project role assignment/edit/revoke', async ({
  page,
}) => {
  await mockOnly(page.request)
  await page.goto('/login')
  await page.getByLabel('Логин').fill('admin')
  await page.getByLabel('Пароль', { exact: true }).fill(password)
  await page.getByRole('button', { name: 'Войти', exact: true }).click()
  await expect(page).toHaveURL('/')
  await page.goto('/users')
  await page.getByRole('button', { name: 'Добавить пользователя', exact: true }).click()
  const dialog = page.getByRole('dialog', { name: 'Новый пользователь' })
  let creates = 0
  page.on('request', (req) => {
    if (req.method() === 'POST' && req.url().endsWith('/api/v1/users')) creates++
  })
  await dialog.getByRole('button', { name: 'Создать', exact: true }).click()
  expect(creates).toBe(0)
  await dialog.getByLabel('Имя', { exact: true }).fill('Gravity UI test')
  await dialog.getByLabel('Email', { exact: true }).fill(`gravity-${Date.now()}@example.test`)
  await dialog.getByRole('button', { name: 'Создать', exact: true }).click()
  await expect(page).toHaveURL(/\/users\/[^/]+$/)
  await expect(dialog).toHaveCount(0)
  expect(creates).toBe(1)
  const roles = await get(page.request, '/roles'),
    role = roles.find((r: any) => r.scopeTypes.includes('project'))
  await page.getByRole('button', { name: 'Назначить роль', exact: true }).click()
  await choose(page, 'Роль', role.name)
  await choose(page, 'Область', 'Проект')
  await choose(page, 'Проект', 'Lectify')
  await page
    .getByRole('dialog', { name: 'Назначить роль' })
    .getByRole('button', { name: 'Сохранить', exact: true })
    .click()
  await expect(page.getByRole('dialog')).toHaveCount(0)
  const assigned = page
    .getByRole('row')
    .filter({ hasText: role.name })
    .filter({ hasText: 'Lectify' })
  await expect(assigned).toBeVisible()
  await assigned.getByRole('button', { name: /Изменить/ }).click()
  await choose(page, 'Проект', 'Empty project')
  await page
    .getByRole('dialog', { name: 'Изменить назначение' })
    .getByRole('button', { name: 'Сохранить', exact: true })
    .click()
  const edited = page
    .getByRole('row')
    .filter({ hasText: role.name })
    .filter({ hasText: 'Empty project' })
  await expect(edited).toBeVisible()
  await edited.getByRole('button', { name: /Отозвать/ }).click()
  const confirm = page.getByRole('dialog', { name: 'Подтверждение' })
  await expect(confirm).toContainText('Отозвать назначение?')
  await confirm.getByRole('button', { name: 'Отмена', exact: true }).click()
  await expect(edited).toContainText('Активен')
  await edited.getByRole('button', { name: /Отозвать/ }).click()
  await confirm.getByRole('button', { name: 'Подтвердить', exact: true }).click()
  await expect(edited).toHaveCount(0)
})

for (const [enabled, pending, error, status, action] of [
  [true, false, null, 'Telegram-уведомления включены.', 'Приостановить уведомления'],
  [false, false, null, 'Telegram-уведомления приостановлены.', 'Включить уведомления'],
  [false, true, null, 'Применяется приостановка уведомлений…', 'Приостановить уведомления'],
  [false, false, 'apply-failed', 'Не удалось применить изменение.', 'Приостановить уведомления'],
] as const)
  test(`Telegram channel state ${enabled}/${pending}/${error}`, async ({ page }) => {
    await login(page)
    await page.route('**/api/v1/observability/alert-channels/telegram', (route) =>
      route.fulfill({
        json: {
          mode: 'alertmanager',
          configured: true,
          revision: 3,
          enabled,
          pending,
          error,
          botUsername: null,
          usesProxy: false,
        },
      }),
    )
    await page.goto('/observability/zones')
    await expect(page.getByText(status, { exact: error === null })).toBeVisible()
    const panel = page.locator('.panel').filter({
      has: page.getByText('Сбор метрик и проверка правил продолжаются.', { exact: true }),
    })
    await expect(panel.getByRole('button', { name: action, exact: true })).toHaveCount(1)
    if (pending)
      await expect(panel.getByRole('button', { name: action, exact: true })).toBeDisabled()
    else await expect(panel.getByRole('button', { name: action, exact: true })).toBeEnabled()
    await expect(panel.locator('form')).toHaveCount(0)
    await expect(panel.locator('input[name="token"]')).toHaveCount(0)
  })

test('unconfigured legacy Telegram channel keeps setup form', async ({ page }) => {
  await login(page)
  await page.route('**/api/v1/observability/alert-channels/telegram', (route) =>
    route.fulfill({
      json: {
        mode: 'legacy',
        configured: false,
        revision: 0,
        enabled: false,
        pending: false,
        error: null,
        botUsername: null,
        usesProxy: false,
      },
    }),
  )
  await page.goto('/observability/zones')
  await expect(page.getByText('Telegram-уведомления не настроены.', { exact: true })).toBeVisible()
  await expect(page.locator('input[name="token"]')).toBeVisible()
  await expect(page.getByRole('button', { name: 'Подключить бота', exact: true })).toBeVisible()
  await expect(page.getByRole('button', { name: 'Включить уведомления', exact: true })).toHaveCount(
    0,
  )
})

test('viewer keeps read-only project access and mobile navigation works', async ({ page }) => {
  await login(page, 'viewer')
  await page.goto('/projects/lectify')
  await expect(page.getByRole('heading', { name: 'Lectify', level: 1, exact: true })).toBeVisible()
  await expect(page.getByRole('button', { name: /Редактировать|Добавить приложение/ })).toHaveCount(
    0,
  )
  await page.setViewportSize({ width: 390, height: 844 })
  await page.getByRole('button', { name: 'Открыть меню', exact: true }).click()
  const menu = page.getByRole('dialog', { name: 'PLATFORM' })
  await expect(menu.getByRole('link', { name: 'Проекты', exact: true })).toBeVisible()
  await expect(menu.getByRole('link', { name: 'Пользователи', exact: true })).toHaveCount(0)
  await menu.getByRole('link', { name: 'Серверы', exact: true }).click()
  await expect(menu).toHaveCount(0)
  await expect(page.getByRole('heading', { name: 'Серверы', exact: true })).toBeVisible()
  await expect(page.getByRole('link', { name: 'Добавить сервер', exact: true })).toHaveCount(0)
})

test('data viewers retain row dialogs, KV form values and direct links; secrets clear on navigation', async ({
  page,
}, testInfo) => {
  await login(page)
  const resources = await get(page.request, '/data-resources')
  const pg = resources.find((r: any) => r.kind === 'postgresql-database' && r.status !== 'archived')
  const kv = resources.find((r: any) => r.kind === 'kv-namespace' && r.status !== 'archived')
  expect(pg).toBeTruthy()
  expect(kv).toBeTruthy()
  await page.goto(`/data/${pg.clusterId}/resources/${pg.id}`)
  await page.locator('.postgres-table-list a').first().click()
  await page.locator('.postgres-grid tbody tr').first().click()
  const record = page.getByRole('dialog', { name: 'Запись 1', exact: true })
  await expect(record).toBeVisible()
  await page.screenshot({
    path: testInfo.outputPath('postgres-record.png'),
    fullPage: true,
    animations: 'disabled',
  })
  await page.keyboard.press('Escape')
  await expect(record).toHaveCount(0)
  await page.goto(`/data/${kv.clusterId}/resources/${kv.id}`)
  await page.getByRole('button', { name: 'Добавить ключ', exact: true }).click()
  const key = 'gravity:ui:' + Date.now()
  await page.getByLabel('Ключ', { exact: true }).fill(key)
  await choose(page, 'Тип', 'string')
  await page
    .getByLabel('Значение (JSON)', { exact: true })
    .fill(JSON.stringify('gravity-ui-verified'))
  await page
    .locator('form')
    .filter({ has: page.getByLabel('Значение (JSON)', { exact: true }) })
    .getByRole('button', { name: 'Добавить ключ', exact: true })
    .click()
  await page.getByRole('button', { name: key, exact: true }).click()
  await expect(page.getByText('"gravity-ui-verified"', { exact: true })).toBeVisible()
  const direct = page.url()
  expect(new URL(direct).searchParams.get('key')).toBe(key)
  await page.reload()
  await expect(page.getByText('"gravity-ui-verified"', { exact: true })).toBeVisible()
  const secrets = await get(page.request, '/secrets'),
    secret = secrets.find((s: any) => s.name === 'Example API token')
  expect(secret).toBeTruthy()
  await page.goto('/secrets/' + secret.id)
  await page.getByRole('button', { name: 'Раскрыть значение', exact: true }).click()
  const revealed = page.getByLabel('Раскрытое значение', { exact: true })
  await expect(revealed).toBeVisible()
  const plaintext = await revealed.textContent()
  expect(plaintext).toBeTruthy()
  const persisted = await page.evaluate(() => JSON.stringify([localStorage, sessionStorage]))
  expect(persisted).not.toContain(plaintext!)
  await page.goto('/projects')
  await page.goto('/secrets/' + secret.id)
  await expect(page.getByLabel('Значение скрыто', { exact: true })).toBeVisible()
  await expect(revealed).toHaveCount(0)
  await page.getByRole('button', { name: 'Изменить значение', exact: true }).click()
  const edit = page.getByRole('dialog', { name: 'Изменить общее значение' })
  await expect(edit).toContainText('Lectify')
  await expect(edit).toContainText('Empty project')
  await page.keyboard.press('Escape')
  await expect(edit).toHaveCount(0)
})

test('observability zone, collectors and backup settings use Gravity controls', async ({
  page,
}, testInfo) => {
  await login(page)
  const bootstrap = await get(page.request, '/bootstrap')
  const created = await page.request.post('/api/v1/observability/zones', {
    headers: { 'X-CSRF-Token': bootstrap.session.csrfToken },
    data: {
      name: 'Gravity zone ' + Date.now(),
      primary: { vpsId: 'vps_hub', failureDomain: 'dc-a' },
    },
  })
  expect(created.status()).toBe(201)
  const zone = await created.json()
  for (const suffix of ['', '/collectors', '/backups']) {
    await page.goto('/observability/' + zone.id + suffix)
    await expect(page.locator('main h1').first()).toBeVisible()
    await expect(page.getByText('Не удалось отобразить страницу', { exact: true })).toHaveCount(0)
    await page.screenshot({
      path: testInfo.outputPath('zone' + (suffix.replace('/', '-') || '-overview') + '.png'),
      fullPage: true,
      animations: 'disabled',
    })
    await page.setViewportSize({ width: 390, height: 844 })
    await expect
      .poll(() => page.locator('main').evaluate((el) => el.getBoundingClientRect().width))
      .toBeGreaterThan(340)
    expect(
      await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth),
    ).toBeTruthy()
    await page.setViewportSize({ width: 1440, height: 1000 })
  }
})

test('configuration JSON validation and YAML import retain real editor controls', async ({
  page,
}, testInfo) => {
  await login(page)
  const configs = await get(page.request, '/configurations')
  expect(configs.length).toBeGreaterThan(0)
  await page.goto('/configurations/' + configs[0].id + '/edit')
  const input = page.getByRole('textbox', { name: 'Конфигурация JSON', exact: true })
  await expect(input).toBeVisible()
  const original = await input.inputValue()
  await input.fill('{')
  await page.getByRole('button', { name: 'Предпросмотр', exact: true }).click()
  await expect(input).toHaveAttribute('aria-invalid', 'true')
  await input.fill(original)
  await page.screenshot({
    path: testInfo.outputPath('configuration-json.png'),
    fullPage: true,
    animations: 'disabled',
  })
  let pools = await get(page.request, '/traffic/pools')
  if (!pools.length) {
    const bootstrap = await get(page.request, '/bootstrap')
    const created = await page.request.post('/api/v1/traffic/pools', {
      headers: { 'X-CSRF-Token': bootstrap.session.csrfToken },
      data: {
        name: 'Gravity proxy ' + Date.now(),
        acmeEmail: 'admin@example.test',
        nodes: [{ vpsId: 'vps_hub', bindAddress: '192.0.2.10' }],
        backends: [],
        routes: [],
      },
    })
    expect(created.status()).toBe(201)
    pools = [await created.json()]
  }
  expect(pools.length).toBeGreaterThan(0)
  await page.goto('/traffic/' + pools[0].id + '/edit')
  const editor = page.locator('.proxy-yaml-field textarea')
  await expect(editor).toBeVisible()
  await expect(
    page.getByRole('button', { name: 'Загрузить YAML / JSON', exact: true }),
  ).toBeVisible()
  await page.screenshot({
    path: testInfo.outputPath('proxy-yaml.png'),
    fullPage: true,
    animations: 'disabled',
  })
})

test('deployment board and documentation avoid per-application and history waterfalls', async ({
  page,
}) => {
  await login(page)
  const calls: string[] = []
  page.on('request', (request) => {
    const url = new URL(request.url())
    if (url.pathname.startsWith('/api/v1')) calls.push(url.pathname)
  })
  await page.goto('/deployments')
  await expect(page.locator('.delivery-board-project').first()).toBeVisible()
  await expect(page.locator('.delivery-board-application').first()).toBeVisible()
  expect(calls.filter((path) => path === '/api/v1/deployments')).toHaveLength(1)
  expect(
    calls.filter((path) => /\/applications\/[^/]+\/(delivery|environments)$/.test(path)),
  ).toHaveLength(0)
  const sources = await get(page.request, '/documentation/sources')
  calls.length = 0
  await page.goto('/documentation/' + sources[0].id)
  await expect(page.locator('article.documentation-content')).toBeVisible()
  expect(calls.filter((path) => path.endsWith('/reader'))).toHaveLength(1)
  expect(calls.filter((path) => /\/(navigation|builds|pages\/[^/]+)$/.test(path))).toHaveLength(0)
  await page.locator('.documentation-pagination a').last().click()
  await expect(page.locator('article.documentation-content')).toContainText('Авторизация')
  expect(calls.filter((path) => path.endsWith('/reader'))).toHaveLength(2)
})
