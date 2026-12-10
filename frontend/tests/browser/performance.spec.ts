import { test, expect, type Page } from '@playwright/test'

let cookies: Awaited<ReturnType<ReturnType<Page['context']>['cookies']>> | undefined
async function login(page: Page) {
  expect((await page.request.get('/api/v1/bootstrap')).headers()['x-platform-mock']).toBe('true')
  if (cookies) return page.context().addCookies(cookies)
  const response = await page.request.post('/api/v1/auth/login', {
    data: { login: 'admin', password: 'PlatformDemo2026!' },
  })
  expect(response.ok()).toBeTruthy()
  cookies = await page.context().cookies()
}
async function get(page: Page, path: string) {
  const response = await page.request.get('/api/v1' + path)
  expect(response.ok(), path).toBeTruthy()
  return response.json()
}
function watch(page: Page) {
  const calls: string[] = []
  page.on('request', (request) => {
    const url = new URL(request.url())
    if (url.pathname.startsWith('/api/v1')) calls.push(url.pathname + url.search)
  })
  return calls
}

test('login loads no authenticated page chunks or catalog data', async ({ page }) => {
  const assets: string[] = []
  page.on('request', (request) => {
    if (new URL(request.url()).pathname.endsWith('.js')) assets.push(request.url())
  })
  const calls = watch(page)
  await page.goto('/login')
  await expect(page.getByRole('button', { name: 'Войти', exact: true })).toBeVisible()
  expect(calls.filter((path) => path !== '/api/v1/bootstrap')).toHaveLength(0)
  expect(
    assets.filter((path) =>
      /\/(?:Data|Service|Projects|Workspace|Shell|Secrets|Documentation|Access|PostgreSQL)-/.test(
        path,
      ),
    ),
  ).toHaveLength(0)
})

test('resource browser reads one entity and rejects a resource from a different cluster', async ({
  page,
}) => {
  await login(page)
  const resources = await get(page, '/data-resources')
  const resource = resources.find(
    (row: any) => row.kind === 'postgresql-database' && row.status !== 'archived',
  )
  const other = resources.find((row: any) => row.clusterId !== resource.clusterId)
  const calls = watch(page)
  await page.goto(`/data/${resource.clusterId}/resources/${resource.id}`)
  await expect(page.locator('.postgres-table-list')).toBeVisible()
  expect(calls.filter((path) => path === '/api/v1/data-resources/' + resource.id)).toHaveLength(1)
  expect(calls.filter((path) => /\/data-clusters\/[^/]+\/resources$/.test(path))).toHaveLength(0)
  let introspections = 0
  page.on('request', (request) => {
    if (request.method() === 'POST' && request.url().includes('/introspections')) introspections++
  })
  await page.goto(`/data/${other.clusterId}/resources/${resource.id}`)
  await expect(page.getByText('Ресурс недоступен.', { exact: true })).toBeVisible()
  expect(introspections).toBe(0)
})

test('service definition skips deployment data and overview uses one compact read', async ({
  page,
}) => {
  await login(page)
  const apps = await get(page, '/projects/lectify/applications')
  const app = apps.find((row: any) => row.name === 'Lectify') ?? apps[0]
  const services = await get(page, `/applications/${app.id}/services`)
  const service = services[0]
  const root = `/applications/${app.id}/services/${service.id}`
  const calls = watch(page)
  await page.goto(root + '/definition')
  await expect(page.getByRole('heading', { name: 'Источник', exact: true })).toBeVisible()
  expect(
    calls.filter(
      (path) => /\/(delivery|environments)$/.test(path) || path.startsWith('/api/v1/deployments'),
    ),
  ).toHaveLength(0)
  calls.length = 0
  await page.goto(root)
  await expect(page.locator('.service-section-nav')).toBeVisible()
  await expect
    .poll(
      () => calls.filter((path) => path.startsWith('/api/v1/deployments?applicationId=')).length,
    )
    .toBe(1)
  expect(
    calls.filter((path) => /\/applications\/[^/]+\/(delivery|environments)$/.test(path)),
  ).toHaveLength(0)
})

test('VPS overview uses host-filtered inventory without application or cluster cascades', async ({
  page,
}) => {
  await login(page)
  const body = await get(page, '/vps?limit=1')
  const host = Object.values(body.entities.vps)[0] as any
  const calls = watch(page)
  await page.goto('/vps/' + host.id)
  await expect(page.getByRole('heading', { name: host.name, exact: true })).toBeVisible()
  await expect
    .poll(() => calls.filter((path) => path === '/api/v1/deployments?vpsId=' + host.id).length)
    .toBe(1)
  await expect
    .poll(() => calls.filter((path) => path === '/api/v1/data-nodes?vpsId=' + host.id).length)
    .toBe(1)
  expect(
    calls.filter((path) =>
      /\/projects\/[^/]+\/applications|\/applications\/[^/]+\/delivery|\/data-clusters\/[^/]+\/nodes/.test(
        path,
      ),
    ),
  ).toHaveLength(0)
})

test('observability and the open notification feed share a single batch subscription', async ({
  page,
}) => {
  await login(page)
  const calls = watch(page)
  await page.goto('/observability')
  await expect(page.getByRole('heading', { name: 'Наблюдаемость', exact: true })).toBeVisible()
  await expect
    .poll(() => calls.filter((path) => path === '/api/v1/observability/projects').length)
    .toBe(1)
  await page.getByRole('button', { name: 'Уведомления', exact: true }).click()
  await expect(page.getByRole('dialog', { name: 'Уведомления', exact: true })).toBeVisible()
  await page.waitForLoadState('networkidle')
  expect(calls.filter((path) => path === '/api/v1/observability/projects')).toHaveLength(1)
  expect(
    calls.filter((path) =>
      /\/projects\/[^/]+\/(observability-zone|observability\/alerts)$/.test(path),
    ),
  ).toHaveLength(0)
})

test('updated bootstrap permissions hide a revoked project while batch data is cached', async ({
  page,
}) => {
  await login(page)
  const initial = await get(page, '/bootstrap')
  const projects = (await get(page, '/observability/projects')).slice(0, 2)
  expect(projects).toHaveLength(2)
  let revoked = false
  const bootstrap = () => ({
    ...initial,
    user: { ...initial.user, platformRole: 'member' },
    session: { ...initial.session, permissions: ['project.read'] },
    scopedPermissions: projects.slice(revoked ? 1 : 0).map((project: any) => ({
      scope: 'project',
      projectId: project.projectId,
      permissions: ['observability.read'],
    })),
  })
  let batchCalls = 0
  await page.route('**/api/v1/bootstrap', (route) => route.fulfill({ json: bootstrap() }))
  await page.route('**/api/v1/observability/projects', (route) => {
    batchCalls++
    return route.fulfill({ json: projects })
  })
  await page.goto('/observability')
  const rows = page.locator('.obs-project-list li')
  await expect(rows).toHaveCount(2)
  revoked = true
  await page.evaluate(() => window.dispatchEvent(new Event('focus')))
  await expect(rows).toHaveCount(1)
  await expect(rows.first()).toContainText(projects[1].projectName)
  expect(batchCalls).toBe(1)
})

test('terminal deployment refreshes final environment state before stopping polls', async ({
  page,
}) => {
  await login(page)
  const apps = await get(page, '/projects/lectify/applications')
  const app = apps.find((row: any) => row.name === 'Lectify') ?? apps[0]
  const environments = await get(page, `/applications/${app.id}/environments`)
  const environment = environments[0]
  const original = await get(page, `/applications/${app.id}/delivery`)
  const id = 'perf-final-transition'
  const operation = {
    id,
    applicationId: app.id,
    environmentId: environment.id,
    kind: 'deploy',
    status: 'running',
    createdAt: Date.now() / 1000,
    steps: [],
    result: null,
    error: null,
  }
  let finish = false,
    deliveredTerminal = false,
    reads = 0
  let release!: () => void
  const oldDeliveryRead = new Promise<void>((resolve) => {
    release = resolve
  })
  await page.route(`**/api/v1/applications/${app.id}/delivery/operations/${id}`, async (route) => {
    if (finish) {
      await oldDeliveryRead
      deliveredTerminal = true
    }
    await route.fulfill({ json: { ...operation, status: finish ? 'needs_attention' : 'running' } })
  })
  await page.route(`**/api/v1/applications/${app.id}/delivery`, async (route) => {
    reads++
    const needsAttention = deliveredTerminal
    if (finish && !deliveredTerminal) release()
    await route.fulfill({
      json: {
        ...original,
        canDeploy: true,
        environments: original.environments.map((state: any) =>
          state.id === environment.id ? { ...state, needsAttention, operationId: id } : state,
        ),
      },
    })
  })
  await page.clock.install()
  await page.goto(`/deployments/${app.id}/operations/${id}`)
  await expect.poll(() => reads).toBe(1)
  await expect(
    page.getByRole('button', { name: 'Восстановить окружение', exact: true }),
  ).toHaveCount(0)
  finish = true
  await page.clock.runFor(10000)
  await expect(
    page.getByRole('button', { name: 'Восстановить окружение', exact: true }),
  ).toBeVisible()
  expect(reads).toBeGreaterThanOrEqual(3)
})
