import { test, expect, type Page } from '@playwright/test'
import type { Application, Environment } from '../../src/entities/catalog/types'
import type { Delivery, DeliveryOperation } from '../../src/entities/delivery/types'

async function setup(page: Page, allowed: boolean) {
  expect((await page.request.get('/api/v1/bootstrap')).headers()['x-platform-mock']).toBe('true')
  expect(
    (
      await page.request.post('/api/v1/auth/login', {
        data: { login: 'admin', password: 'PlatformDemo2026!' },
      })
    ).ok(),
  ).toBeTruthy()
  const applications: Application[] = await (
    await page.request.get('/api/v1/projects/lectify/applications')
  ).json()
  const app = applications[0]
  const environments: Environment[] = await (
    await page.request.get(`/api/v1/applications/${app.id}/environments`)
  ).json()
  const environment = environments.find((row) => row.kind === 'prod') ?? environments[0]
  const delivery: Delivery = await (
    await page.request.get(`/api/v1/applications/${app.id}/delivery`)
  ).json()
  const state = delivery.environments.find((row) => row.id === environment.id)!
  state.active = {
    releaseId: 'release_test',
    deploymentId: 'deploy_test',
    instances: [],
    gateway: { vpsId: 'host_test', ip: '192.0.2.1', port: 18080 },
  }
  state.operationId = null
  state.needsAttention = false
  state.revision = 42
  delivery.canUndeploy = allowed
  await page.route(`**/api/v1/applications/${app.id}/delivery`, (route) =>
    route.fulfill({ json: delivery }),
  )
  const path = `/projects/lectify/deployments/${app.id}/${environment.id}`
  return { app, environment, state, path, delivery }
}

test('administrator confirms the exact environment and cancellation does not write', async ({
  page,
}) => {
  const { app, environment, path } = await setup(page, true)
  const requests: { body: unknown; key: string | undefined }[] = []
  const operation: DeliveryOperation = {
    id: 'undeploy_test',
    applicationId: app.id,
    environmentId: environment.id,
    kind: 'undeploy',
    status: 'queued',
    createdAt: Date.now() / 1000,
    steps: [],
    result: null,
    error: null,
  }
  await page.route(
    `**/api/v1/applications/${app.id}/environments/${environment.id}/undeployments`,
    (route) => {
      requests.push({
        body: route.request().postDataJSON(),
        key: route.request().headers()['idempotency-key'],
      })
      return route.fulfill({ status: 202, json: operation })
    },
  )
  await page.route(`**/api/v1/applications/${app.id}/delivery/operations/undeploy_test`, (route) =>
    route.fulfill({ json: operation }),
  )
  await page.goto(path)
  const button = page.getByRole('button', { name: 'Снять с эксплуатации', exact: true })
  await expect(button).toBeVisible()
  await button.click()
  await expect(page.getByRole('dialog')).toContainText(
    'База данных, секреты и исходники сохранятся',
  )
  await expect(page.getByRole('dialog')).toContainText(app.name)
  await page.getByRole('button', { name: 'Отмена', exact: true }).click()
  expect(requests).toHaveLength(0)
  await button.click()
  await page.getByRole('button', { name: 'Подтвердить', exact: true }).click()
  await expect.poll(() => requests.length).toBe(1)
  expect(requests[0].body).toEqual({ expectedRevision: 42, deploymentId: 'deploy_test' })
  expect(requests[0].key).toBeTruthy()
  await expect(page).toHaveURL(new RegExp(`/operations/undeploy_test`))
})

test('the destructive action is absent without server administrator capability', async ({
  page,
}) => {
  const { path } = await setup(page, false)
  await page.goto(path)
  await expect(page.getByRole('button', { name: 'Снять с эксплуатации', exact: true })).toHaveCount(
    0,
  )
})

test('an interrupted undeployment resumes the same operation rather than restoring a release', async ({
  page,
}) => {
  const { app, environment, state, path, delivery } = await setup(page, true)
  const operation: DeliveryOperation = {
    id: 'undeploy_interrupted',
    applicationId: app.id,
    environmentId: environment.id,
    kind: 'undeploy',
    status: 'needs_attention',
    createdAt: Date.now() / 1000,
    steps: [],
    result: null,
    error: 'Transient failure',
  }
  state.needsAttention = true
  state.operationId = operation.id
  delivery.operations = [operation]
  const requests: string[] = []
  await page.route(
    `**/api/v1/applications/${app.id}/undeployments/${operation.id}/resume`,
    (route) => {
      requests.push(route.request().url())
      return route.fulfill({ status: 202, json: { ...operation, status: 'queued' } })
    },
  )
  await page.route(
    `**/api/v1/applications/${app.id}/delivery/operations/${operation.id}`,
    (route) => route.fulfill({ json: operation }),
  )
  await page.goto(path)
  await expect(
    page.getByRole('alert').filter({ hasText: 'Снятие с эксплуатации прервано' }),
  ).toBeVisible()
  await expect(
    page.getByRole('button', { name: 'Снять с эксплуатации', exact: true }),
  ).toBeDisabled()
  await page.getByRole('button', { name: 'Продолжить снятие с эксплуатации', exact: true }).click()
  await page.getByRole('button', { name: 'Подтвердить', exact: true }).click()
  await expect.poll(() => requests.length).toBe(1)
  expect(requests[0]).toContain('/undeployments/undeploy_interrupted/resume')
})
