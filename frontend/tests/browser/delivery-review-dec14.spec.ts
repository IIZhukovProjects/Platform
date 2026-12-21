import { test, expect, type Page } from '@playwright/test'
import type { Application, Environment, Project } from '../../src/entities/catalog/types'
import type {
  ActiveDelivery,
  Delivery,
  DeliveryOperation,
  DeliveryOverview,
  Release,
} from '../../src/entities/delivery/types'

async function get<T>(page: Page, path: string): Promise<T> {
  const response = await page.request.get('/api/v1' + path)
  expect(response.ok(), path).toBeTruthy()
  return response.json()
}

test('project cards open stable deployment navigation and the chosen release uses safe preflight', async ({
  page,
}) => {
  test.setTimeout(60_000)
  expect((await page.request.get('/api/v1/bootstrap')).headers()['x-platform-mock']).toBe('true')
  expect(
    (
      await page.request.post('/api/v1/auth/login', {
        data: { login: 'admin', password: 'PlatformDemo2026!' },
      })
    ).ok(),
  ).toBeTruthy()
  const project = await get<Project>(page, '/projects/lectify')
  const applications = await get<Application[]>(page, `/projects/${project.id}/applications`)
  const app = applications.find((item) => item.name === project.name) ?? applications[0]
  const root = `/applications/${app.id}`
  const environments = await get<Environment[]>(page, root + '/environments')
  const environment = environments.find((item) => item.kind === 'prod') ?? environments[0]
  const original = await get<Delivery>(page, root + '/delivery')
  const overview = await get<DeliveryOverview>(page, '/deployments')
  const otherEnvironment = environments.find((item) => item.id !== environment.id)!
  const now = Math.floor(Date.now() / 1000)
  const release: Release = {
    id: 'review-latest-release',
    buildId: 'review-latest-build',
    commitSha: 'a'.repeat(40),
    createdAt: now,
    toolchain: { codegenVersion: '1' },
    manifest: {
      components: {
        backend: {
          image: { reference: 'backend@sha256:' + '0'.repeat(64), architecture: 'amd64' },
          resources: { postgres: { resource: 'main', migrations: { command: ['migrate'] } } },
        },
      },
      environments: Object.fromEntries(
        environments.map((item) => [
          item.kind,
          {
            enabled: true,
            workloads: { backend: { instances: 1 } },
            variables: {},
            ingress: [],
          },
        ]),
      ),
    },
  }
  const previous = {
    ...release,
    id: 'review-previous-release',
    buildId: 'review-previous-build',
    commitSha: 'b'.repeat(40),
    createdAt: now - 60,
  }
  const rollout: DeliveryOperation = {
    id: 'review-previous-rollout',
    applicationId: app.id,
    environmentId: environment.id,
    kind: 'deploy',
    status: 'succeeded',
    createdAt: now - 30,
    startedAt: now - 25,
    finishedAt: now - 10,
    steps: [
      {
        name: 'migrate/backend/postgres',
        status: 'succeeded',
        startedAt: now - 24,
        finishedAt: now - 22,
      },
    ],
    result: { releaseId: previous.id },
    error: null,
  }
  const oldBuild: DeliveryOperation = {
    ...rollout,
    id: previous.buildId,
    environmentId: null,
    kind: 'build',
    createdAt: now - 75,
    startedAt: now - 74,
    finishedAt: now - 60,
    steps: [{ name: 'release', status: 'succeeded', startedAt: now - 61, finishedAt: now - 60 }],
  }
  const active: ActiveDelivery = {
    releaseId: previous.id,
    deploymentId: rollout.id,
    instances: [],
    gateway: { vpsId: 'review-vps', ip: '192.0.2.1', port: 80 },
  }
  const state = {
    id: environment.id,
    revision: 1,
    configurationRevision: 1,
    configuration: null,
    active,
    operationId: null,
    needsAttention: false,
  }
  const delivery: Delivery = {
    ...original,
    canDeploy: true,
    releases: [release, previous],
    operations: [rollout, oldBuild],
    environments: [
      state,
      {
        ...state,
        id: otherEnvironment.id,
        active: null,
        operationId: 'running-other',
        needsAttention: true,
      },
    ],
  }
  const seenPaths: string[] = []
  page.on('request', (request) => seenPaths.push(new URL(request.url()).pathname))
  await page.route('**/api/v1' + root + '/delivery', (route) => route.fulfill({ json: delivery }))
  let buildRunning = false
  await page.route('**/api/v1' + root + '/delivery/operations/' + oldBuild.id, (route) =>
    route.fulfill({
      json: buildRunning ? { ...oldBuild, status: 'running', result: null } : oldBuild,
    }),
  )
  const planBodies: unknown[] = []
  await page.route(`**/api/v1${root}/environments/${environment.id}/deployment-plans`, (route) => {
    const body = route.request().postDataJSON() as { schemaCompatible: boolean; releaseId: string }
    planBodies.push(body)
    return route.fulfill({
      status: 201,
      json: {
        id: 'review-plan',
        releaseId: body.releaseId,
        baseRevision: 1,
        configurationRevision: 1,
        previous: active,
        placement: [],
        reservations: {},
        errors: body.schemaCompatible ? [] : ['Нужно подтвердить совместимость'],
        warnings: ['Тестовое предупреждение плана'],
        ...(body.schemaCompatible
          ? { migrationSteps: ['migrate/reporting/postgres'], requiresSchemaConfirmation: true }
          : {}),
        expiresAt: now + 600,
        rollback: false,
        schemaCompatible: body.schemaCompatible,
      },
    })
  })
  const deployRequests: { body: unknown; idempotencyKey?: string }[] = []
  const submitted = { ...rollout, id: 'review-submitted-deploy', status: 'queued', result: null }
  await page.route(`**/api/v1${root}/environments/${environment.id}/deployments`, (route) => {
    const request = route.request()
    deployRequests.push({
      body: request.postDataJSON(),
      idempotencyKey: request.headers()['idempotency-key'],
    })
    return route.fulfill({ status: 202, json: submitted })
  })
  await page.route(`**/api/v1${root}/delivery/operations/${submitted.id}`, (route) =>
    route.fulfill({ json: submitted }),
  )

  await page.goto('/deployments')
  const card = page.getByRole('region', { name: project.name, exact: true })
  await expect(card).toBeVisible()
  expect(await page.locator('.delivery-board-project').count()).toBeGreaterThan(1)
  expect(seenPaths.filter((path) => path === '/api/v1/deployments')).toHaveLength(1)
  expect(
    seenPaths.filter((path) => /\/applications\/[^/]+\/(delivery|environments)$/.test(path)),
  ).toHaveLength(0)
  const url = `/projects/${project.id}/deployments/${app.id}/${environment.id}`
  const projectPath = `**/api/v1/projects/${project.id}`
  let finishProjectRead!: () => void
  const projectRead = new Promise<void>((resolve) => {
    finishProjectRead = resolve
  })
  await page.route(projectPath, async (route) => {
    await projectRead
    await route.fulfill({ json: project })
  })
  await card
    .locator('details')
    .filter({ has: page.locator(`a[href="${url}"]`) })
    .locator('summary')
    .click()
  await card.locator(`a[href="${url}"]`).click()
  await expect(
    page.getByRole('heading', { name: `${app.name} · ${environment.kind}`, exact: true }),
  ).toBeVisible()
  const breadcrumb = page.getByRole('list', { name: 'Путь к странице' })
  await expect(breadcrumb).toHaveCount(0)
  const heading = page.getByRole('heading', {
    name: `${app.name} · ${environment.kind}`,
    exact: true,
  })
  const headingY = (await heading.boundingBox())?.y
  finishProjectRead()
  await expect(breadcrumb.getByText(project.name, { exact: true })).toHaveCount(1)
  await expect(breadcrumb.getByRole('link', { name: project.name, exact: true })).toHaveAttribute(
    'href',
    `/projects/${project.id}/deployments`,
  )
  expect((await heading.boundingBox())?.y).toBe(headingY)
  await page.unroute(projectPath)
  await expect(page.locator('.delivery-release-progress .delivery-migrations')).toContainText(
    'backend · postgres',
  )
  await expect(page.locator('.delivery-release-progress .delivery-migrations')).toContainText(
    'Завершено',
  )

  await page.getByRole('button', { name: 'Запустить релиз', exact: true }).click()
  const plan = page.locator('.delivery-plan')
  await expect(plan.getByText(release.commitSha, { exact: true })).toBeVisible()
  expect(planBodies).toHaveLength(0)
  await plan.getByRole('button', { name: 'Рассчитать план', exact: true }).click()
  await expect(plan.getByText('Нужно подтвердить совместимость', { exact: true })).toBeVisible()
  await expect(plan.getByText('Тестовое предупреждение плана', { exact: true })).toBeVisible()
  await expect(plan.getByRole('button', { name: 'Запустить выкладку', exact: true })).toBeDisabled()
  await plan.getByRole('checkbox').check()
  await plan.getByRole('button', { name: 'Пересчитать план', exact: true }).click()
  await expect(plan.getByRole('button', { name: 'Запустить выкладку', exact: true })).toBeEnabled()
  await expect(
    plan.getByText('reporting · postgres · перед запуском реплик', { exact: true }),
  ).toBeVisible()
  expect(planBodies).toEqual([
    { releaseId: release.id, rollback: false, schemaCompatible: false },
    { releaseId: release.id, rollback: false, schemaCompatible: true },
  ])
  expect(deployRequests).toHaveLength(0)
  await plan.getByRole('button', { name: 'Закрыть', exact: true }).click()
  await page
    .getByRole('navigation', { name: 'Разделы окружения' })
    .getByRole('button', { name: 'Сборки и релизы', exact: true })
    .click()
  await expect(page.getByRole('heading', { name: 'Сборки', exact: true })).toBeVisible()
  await page
    .locator(
      `a[href="/deployments/${app.id}/operations/${oldBuild.id}?environment=${environment.id}"]`,
    )
    .click()
  await page.getByRole('button', { name: 'Подготовить выкладку', exact: true }).click()
  await expect(plan.getByText(previous.commitSha, { exact: true })).toBeVisible()
  await expect(plan.getByRole('checkbox')).not.toBeChecked()
  await page.setViewportSize({ width: 390, height: 844 })
  await expect
    .poll(() => page.evaluate(() => document.documentElement.scrollWidth <= innerWidth))
    .toBeTruthy()

  await page.setViewportSize({ width: 1440, height: 1000 })
  buildRunning = true
  await page.route('**/api/v1/deployments', (route) =>
    route.fulfill({
      json: {
        ...overview,
        deliveries: {
          ...overview.deliveries,
          [app.id]: {
            environments: [state],
            operations: [{ ...oldBuild, status: 'running', result: null }],
            releases: [release, previous],
          },
        },
      },
    }),
  )
  await page.route(projectPath, (route) =>
    route.fulfill({ status: 403, json: { code: 'forbidden', message: 'Проект недоступен' } }),
  )
  await page.clock.install()
  await page.goto('/deployments')
  const buildUrl = `/deployments/${app.id}/operations/${oldBuild.id}`
  await page.locator(`.delivery-board-attention a[href="${buildUrl}"]`).click()
  await expect(page).toHaveURL(new RegExp(buildUrl + '$'))
  await expect(page.getByRole('heading', { name: 'Сборка', exact: true })).toBeVisible()
  await expect(page.getByRole('heading', { name: 'Куда выложить релиз', exact: true })).toHaveCount(
    0,
  )
  buildRunning = false
  await page.clock.runFor(6000)
  const availableTarget = page.getByRole('button', {
    name: 'Подготовить выкладку в ' + environment.kind,
    exact: true,
  })
  await expect(availableTarget).toBeVisible()
  await expect(
    page.getByRole('button', {
      name: 'Подготовить выкладку в ' + otherEnvironment.kind,
      exact: true,
    }),
  ).toHaveCount(0)
  await expect(page).toHaveURL(new RegExp(buildUrl + '$'))
  await availableTarget.click()
  await expect(plan.getByText(previous.commitSha, { exact: true })).toBeVisible()
  await expect(breadcrumb.getByRole('link', { name: app.name, exact: true })).toHaveAttribute(
    'href',
    root,
  )
  await plan.getByRole('checkbox').check()
  await plan.getByRole('button', { name: 'Рассчитать план', exact: true }).click()
  await expect(plan.getByRole('button', { name: 'Запустить выкладку', exact: true })).toBeEnabled()
  expect(planBodies.at(-1)).toEqual({
    releaseId: previous.id,
    rollback: false,
    schemaCompatible: true,
  })
  expect(deployRequests).toHaveLength(0)
  await page.route(`**/api/v1${root}/environments`, (route) =>
    route.fulfill({
      status: 403,
      json: { code: 'forbidden', message: 'Список окружений недоступен' },
    }),
  )
  await plan.getByRole('button', { name: 'Запустить выкладку', exact: true }).click()
  await expect(page).toHaveURL(new RegExp(`/deployments/${app.id}/operations/${submitted.id}$`))
  expect(deployRequests).toEqual([
    { body: { planId: 'review-plan' }, idempotencyKey: expect.any(String) },
  ])
  expect(deployRequests[0].idempotencyKey?.length).toBeGreaterThan(0)
  await expect(
    page
      .getByRole('navigation', { name: 'Путь к операции' })
      .getByRole('link', { name: `${app.name} · Окружение`, exact: true }),
  ).toHaveAttribute('href', url)
})
