import { test, expect, type Page } from '@playwright/test'

async function setup(page: Page, suspended = false, modern = true) {
  expect((await page.request.get('/api/v1/bootstrap')).headers()['x-platform-mock']).toBe('true')
  await page.request.post('/api/v1/auth/login', {
    data: { login: 'admin', password: 'PlatformDemo2026!' },
  })
  const app = (await (await page.request.get('/api/v1/projects/lectify/applications')).json())[0]
  const root = '/applications/' + app.id
  const env = (await (await page.request.get('/api/v1' + root + '/environments')).json())[0]
  const original = await (await page.request.get('/api/v1' + root + '/delivery')).json()
  const clusters = [
    {
      id: 'dedicated',
      name: 'Dedicated PostgreSQL',
      kind: 'postgres',
      stop: true,
      reason: 'Используется только этим приложением',
    },
    {
      id: 'shared',
      name: 'Shared KV',
      kind: 'kv',
      stop: false,
      reason: 'Используется другими приложениями',
    },
  ]
  const state = {
    id: env.id,
    revision: 3,
    configurationRevision: 1,
    configuration: null,
    active: suspended
      ? null
      : {
          releaseId: 'release',
          deploymentId: 'deploy',
          instances: [],
          gateway: { vpsId: 'vps', ip: '10.77.0.4', port: 1234 },
        },
    operationId: null,
    needsAttention: false,
    ...(suspended
      ? {
          suspended: {
            id: 'suspension',
            releaseId: 'release',
            commitSha: 'a'.repeat(40),
            createdAt: 1,
            phase: 'suspended',
            data: { clusters },
          },
        }
      : {}),
  }
  await page.route('**/api/v1' + root + '/delivery', (route) =>
    route.fulfill({
      json: {
        ...original,
        canDeploy: true,
        canConfigure: true,
        canUndeploy: true,
        ...(modern ? { canSuspend: true } : {}),
        operations: [],
        releases: [],
        environments: [state],
      },
    }),
  )
  const url = '/projects/' + app.projectId + '/deployments/' + app.id + '/' + env.id
  return { app, env, root, url, clusters, state, original }
}

test('suspension previews shared cluster policy before any destructive request', async ({
  page,
}) => {
  const m = await setup(page)
  let applied = 0
  await page.route(
    '**/api/v1' + m.root + '/environments/' + m.env.id + '/suspension-plans',
    (route) => {
      expect(route.request().postDataJSON()).toEqual({ expectedRevision: 3 })
      return route.fulfill({
        json: {
          id: 'plan',
          baseRevision: 3,
          releaseId: 'release',
          commitSha: 'a'.repeat(40),
          clusters: m.clusters,
          warnings: ['Тома остаются на VPS'],
        },
      })
    },
  )
  await page.route('**/api/v1' + m.root + '/environments/' + m.env.id + '/suspensions', (route) => {
    applied++
    expect(route.request().postDataJSON()).toEqual({ planId: 'plan' })
    expect(route.request().headers()['idempotency-key']).toBeTruthy()
    return route.fulfill({
      status: 409,
      json: {
        error: {
          code: 'conflict',
          message: 'Fixture stale plan',
          retryable: false,
          fieldErrors: [],
        },
      },
    })
  })
  await page.goto(m.url)
  await page.getByRole('button', { name: 'Приостановить приложение', exact: true }).click()
  await expect(page.getByText('Shared KV', { exact: false })).toBeVisible()
  await expect(page.getByText('Используется другими приложениями', { exact: false })).toBeVisible()
  expect(applied).toBe(0)
  await page.getByRole('button', { name: 'Подтвердить приостановку', exact: true }).click()
  await page
    .getByRole('dialog')
    .getByRole('button', { name: /Подтвердить/ })
    .click()
  await expect.poll(() => applied).toBe(1)
})

test('suspended app restores saved release and hides release/config/undeploy controls', async ({
  page,
}) => {
  const m = await setup(page, true)
  let resumed = false
  await page.route('**/api/v1' + m.root + '/environments/' + m.env.id + '/resumptions', (route) => {
    expect(route.request().postDataJSON()).toEqual({
      expectedRevision: 3,
      suspensionId: 'suspension',
    })
    resumed = true
    return route.fulfill({
      status: 409,
      json: { error: { code: 'conflict', message: 'Fixture', retryable: false, fieldErrors: [] } },
    })
  })
  await page.goto(m.url)
  await expect(page.getByText('a'.repeat(40), { exact: true })).toBeVisible()
  await expect(page.getByRole('button', { name: 'Снять с эксплуатации' })).toHaveCount(0)
  await expect(page.getByRole('button', { name: 'Запустить релиз' })).toHaveCount(0)
  await page.getByRole('button', { name: 'Возобновить приложение', exact: true }).click()
  await page
    .getByRole('dialog')
    .getByRole('button', { name: /Подтвердить/ })
    .click()
  await expect.poll(() => resumed).toBe(true)
  await page.goto(m.url + '/settings')
  await expect(page.getByRole('button', { name: /Сохранить/ })).toHaveCount(0)
})

test('old API does not expose unsupported suspension action', async ({ page }) => {
  const m = await setup(page, false, false)
  await page.goto(m.url)
  await expect(
    page.getByRole('button', { name: 'Приостановить приложение', exact: true }),
  ).toHaveCount(0)
})

test('failed resume retries the same operation instead of starting another resume', async ({
  page,
}) => {
  const m = await setup(page, true)
  const operation = {
    id: 'resume-operation',
    applicationId: m.app.id,
    environmentId: m.env.id,
    kind: 'resume',
    status: 'needs_attention',
    createdAt: 1,
    steps: [],
    error: 'Fixture interruption',
    result: null,
  }
  await page.route('**/api/v1' + m.root + '/delivery', (route) =>
    route.fulfill({
      json: {
        ...m.original,
        canDeploy: true,
        canConfigure: true,
        canSuspend: true,
        releases: [],
        operations: [operation],
        environments: [
          {
            ...m.state,
            operationId: operation.id,
            needsAttention: true,
            suspended: { ...m.state.suspended, phase: 'resuming' },
          },
        ],
      },
    }),
  )
  let retried = 0
  await page.route('**/api/v1' + m.root + '/suspensions/' + operation.id + '/retry', (route) => {
    retried++
    expect(route.request().headers()['idempotency-key']).toBeTruthy()
    return route.fulfill({
      status: 409,
      json: {
        error: { code: 'conflict', message: 'Fixture retry', retryable: false, fieldErrors: [] },
      },
    })
  })
  await page.goto(m.url)
  await expect(
    page.getByRole('button', { name: 'Возобновить приложение', exact: true }),
  ).toBeDisabled()
  await page.getByRole('button', { name: 'Продолжить операцию', exact: true }).click()
  await page
    .getByRole('dialog')
    .getByRole('button', { name: /Подтвердить/ })
    .click()
  await expect.poll(() => retried).toBe(1)
})
