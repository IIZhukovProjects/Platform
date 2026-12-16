import { test, expect, type Page } from '@playwright/test'
let cookies: any
async function setup(page: Page, existing: any, modern = true) {
  expect((await page.request.get('/api/v1/bootstrap')).headers()['x-platform-mock']).toBe('true')
  if (cookies) await page.context().addCookies(cookies)
  else {
    expect(
      (
        await page.request.post('/api/v1/auth/login', {
          data: { login: 'admin', password: 'PlatformDemo2026!' },
        })
      ).ok(),
    ).toBeTruthy()
    cookies = await page.context().cookies()
  }
  const app = (await (await page.request.get('/api/v1/projects/lectify/applications')).json())[0]
  const root = `/applications/${app.id}`
  const env = (await (await page.request.get('/api/v1' + root + '/environments')).json())[0]
  const original = await (await page.request.get('/api/v1' + root + '/delivery')).json()
  const state = {
    id: env.id,
    revision: 1,
    configurationRevision: 1,
    configuration: existing,
    active: null,
    operationId: null,
    needsAttention: false,
  }
  await page.route('**/api/v1' + root + '/delivery', (route) =>
    route.fulfill({
      json: {
        ...original,
        canDeploy: true,
        canConfigure: true,
        ...(modern ? { placementModes: ['auto', 'manual'] } : {}),
        environments: [state],
      },
    }),
  )
  const release = {
    id: 'auto-release',
    buildId: 'auto-build',
    commitSha: 'a'.repeat(40),
    createdAt: Date.now() / 1000,
    toolchain: { codegenVersion: '1' },
    manifest: {
      components: {
        api: {
          image: { reference: 'api@sha256:' + '0'.repeat(64), architecture: 'amd64' },
          resources: {},
        },
      },
      environments: {
        [env.kind]: {
          enabled: true,
          workloads: { api: { instances: 1 } },
          variables: {},
          ingress: [],
        },
      },
    },
  }
  await page.route('**/api/v1' + root + '/delivery', (route) =>
    route.fulfill({
      json: {
        ...original,
        canDeploy: true,
        canConfigure: true,
        ...(modern ? { placementModes: ['auto', 'manual'] } : {}),
        releases: [release],
        operations: [],
        environments: [state],
      },
    }),
  )
  const bodies: any[] = []
  await page.route(
    '**/api/v1' + root + '/environments/' + env.id + '/delivery-configuration',
    (route) => {
      bodies.push(route.request().postDataJSON())
      return route.fulfill({ json: { ...state, configurationRevision: 2 } })
    },
  )
  await page.goto(`/projects/${app.projectId}/deployments/${app.id}/${env.id}/settings`)
  return { bodies, app, env, root, state, release }
}
const manual = {
  hosts: ['legacy-host'],
  resources: {},
  secrets: {},
  ingressPoolId: null,
  publicIpIngress: false,
  observabilityZoneId: null,
}
test('new configs default auto and manual roundtrip never sends hidden host IDs in auto', async ({
  page,
}) => {
  const { bodies } = await setup(page, null)
  const mode = page.getByLabel('Выбор серверов')
  await expect(mode).toHaveText('Подобрать автоматически')
  const save = page.getByRole('button', { name: /Сохранить/ })
  await expect(save).toBeEnabled()
  await mode.click()
  await page.getByRole('option', { name: 'Выбрать вручную', exact: true }).click()
  await expect(save).toBeDisabled()
  await page.locator('.delivery-host-options input').first().check()
  await expect(save).toBeEnabled()
  await mode.click()
  await page.getByRole('option', { name: 'Подобрать автоматически', exact: true }).click()
  await save.click()
  await expect.poll(() => bodies.length).toBe(1)
  expect(bodies[0].configuration.placementMode).toBe('auto')
  expect(bodies[0].configuration.hosts).toEqual([])
})
test('existing hosts-only configuration stays manual and old API receives no new field', async ({
  page,
}) => {
  const { bodies } = await setup(page, manual, false)
  await expect(page.getByLabel('Выбор серверов')).toHaveCount(0)
  await expect(page.getByRole('checkbox', { name: 'legacy-host', exact: true })).toBeChecked()
  await page.getByRole('button', { name: /Сохранить/ }).click()
  await expect.poll(() => bodies.length).toBe(1)
  expect(bodies[0].configuration.hosts).toEqual(['legacy-host'])
  expect(bodies[0].configuration).not.toHaveProperty('placementMode')
})
test('existing legacy config is manual on modern API and mobile selection fits', async ({
  page,
}) => {
  await page.setViewportSize({ width: 320, height: 844 })
  await setup(page, manual)
  await expect(page.getByLabel('Выбор серверов')).toHaveText('Выбрать вручную')
  await expect(page.getByRole('checkbox', { name: 'legacy-host', exact: true })).toBeChecked()
  await page.getByLabel('Выбор серверов').click()
  await page.getByRole('option', { name: 'Подобрать автоматически', exact: true }).click()
  await expect(page.locator('.delivery-host-options')).toHaveCount(0)
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true)
})

test('auto plan shows actual selected host outside list and blocks apply on capacity errors', async ({
  page,
}) => {
  const { app, env, root, state, release } = await setup(page, {
    ...manual,
    hosts: [],
    placementMode: 'auto',
  })
  let insufficient = false
  await page.route('**/api/v1/vps/auto-selected-host', (route) =>
    route.fulfill({ json: { id: 'auto-selected-host', name: 'Selected compute' } }),
  )
  await page.route('**/api/v1' + root + '/environments/' + env.id + '/deployment-plans', (route) =>
    route.fulfill({
      status: 201,
      json: {
        id: 'auto-plan',
        releaseId: release.id,
        baseRevision: state.revision,
        configurationRevision: state.configurationRevision,
        previous: null,
        placementMode: 'auto',
        autoHosts: ['auto-selected-host'],
        hostDecisions: [
          { vpsId: 'candidate-only', eligible: true, reason: 'Недостаточно свободной памяти' },
        ],
        placement: insufficient
          ? []
          : [
              {
                component: 'api',
                vpsId: 'auto-selected-host',
                ordinal: 0,
                replaces: null,
                resources: { cpuCores: 1, memoryMiB: 512, diskMiB: 1024 },
              },
            ],
        reservations: {},
        errors: insufficient ? ['Недостаточно RAM на серверах приложения'] : [],
        expiresAt: Date.now() / 1000 + 600,
        rollback: false,
        schemaCompatible: false,
      },
    }),
  )
  await page.goto(`/projects/${app.projectId}/deployments/${app.id}/${env.id}`)
  await page.getByRole('button', { name: 'Запустить релиз', exact: true }).click()
  const plan = page.locator('.delivery-plan')
  await plan.getByRole('button', { name: 'Рассчитать план', exact: true }).click()
  await expect(plan.getByRole('link', { name: 'Selected compute' }).first()).toBeVisible()
  await expect(plan.getByText('api #1', { exact: true })).toBeVisible()
  await expect(plan.getByText('candidate-only', { exact: true })).toHaveCount(0)
  await expect(plan.getByRole('button', { name: 'Запустить выкладку', exact: true })).toBeEnabled()
  insufficient = true
  await plan.getByRole('button', { name: 'Пересчитать план', exact: true }).click()
  await expect(
    plan.getByText('Недостаточно RAM на серверах приложения', { exact: true }),
  ).toBeVisible()
  await expect(plan.getByRole('button', { name: 'Запустить выкладку', exact: true })).toBeDisabled()
  await plan.getByText('Почему серверы подходят или недоступны', { exact: true }).click()
  await expect(plan.getByText('Недостаточно свободной памяти', { exact: true })).toBeVisible()
  await expect(plan.getByText('Подходит как кандидат', { exact: true })).toBeVisible()
})

test('412 reload preserves server legacy manual configuration despite auto default for new', async ({
  page,
}) => {
  const { root, env, state, release } = await setup(page, null)
  const server = {
    ...state,
    revision: 2,
    configurationRevision: 2,
    configuration: { ...manual, hosts: ['server-explicit-host'] },
  }
  let conflict = false
  await page.route('**/api/v1' + root + '/delivery', (route) =>
    route.fulfill({
      json: {
        canDeploy: true,
        canConfigure: true,
        placementModes: ['auto', 'manual'],
        releases: [release],
        operations: [],
        environments: [conflict ? server : state],
      },
    }),
  )
  const bodies: any[] = []
  await page.route(
    '**/api/v1' + root + '/environments/' + env.id + '/delivery-configuration',
    (route) => {
      bodies.push(route.request().postDataJSON())
      if (!conflict) {
        conflict = true
        return route.fulfill({
          status: 412,
          json: { error: { code: 'REVISION_CONFLICT', message: 'Конфигурация изменилась' } },
        })
      }
      return route.fulfill({ json: { ...server, configurationRevision: 3 } })
    },
  )
  const mode = page.getByLabel('Выбор серверов')
  const save = page.getByRole('button', { name: /Сохранить/ })
  await expect(mode).toHaveText('Подобрать автоматически')
  await save.click()
  await expect(
    page.getByRole('button', { name: 'Загрузить актуальную', exact: true }),
  ).toBeVisible()
  await expect(save).toBeDisabled()
  await page.getByRole('button', { name: 'Загрузить актуальную', exact: true }).click()
  await expect(mode).toHaveText('Выбрать вручную')
  await expect(
    page.getByRole('checkbox', { name: 'server-explicit-host', exact: true }),
  ).toBeChecked()
  await mode.click()
  await page.getByRole('option', { name: 'Подобрать автоматически', exact: true }).click()
  await mode.click()
  await page.getByRole('option', { name: 'Выбрать вручную', exact: true }).click()
  await expect(
    page.getByRole('checkbox', { name: 'server-explicit-host', exact: true }),
  ).toBeChecked()
  await save.click()
  await expect.poll(() => bodies.length).toBe(2)
  expect(bodies[0].configuration.placementMode).toBe('auto')
  expect(bodies[1].expectedRevision).toBe(2)
  expect(bodies[1].configuration.placementMode).toBe('manual')
  expect(bodies[1].configuration.hosts).toEqual(['server-explicit-host'])
})
