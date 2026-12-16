import { test, expect } from '@playwright/test'
test('manual secret variable survives missing YAML and can be edited independently', async ({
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
  const apps = await (await page.request.get('/api/v1/projects/lectify/applications')).json()
  const app = apps[0]
  const root = `/applications/${app.id}`
  const envs = await (await page.request.get('/api/v1' + root + '/environments')).json()
  const env = envs[0]
  const delivery = await (await page.request.get('/api/v1' + root + '/delivery')).json()
  const configuration = {
    hosts: ['manual-host'],
    resources: {},
    secrets: { 'manual/LEGACY_TOKEN': 'manual-secret-id' },
    ingressPoolId: null,
    publicIpIngress: false,
    observabilityZoneId: null,
  }
  const state = {
    id: env.id,
    revision: 1,
    configurationRevision: 1,
    configuration,
    active: null,
    operationId: null,
    needsAttention: false,
  }
  await page.route('**/api/v1' + root + '/delivery', (route) =>
    route.fulfill({
      json: {
        ...delivery,
        canDeploy: true,
        canConfigure: true,
        releases: [],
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
  const fieldset = page
    .locator('fieldset')
    .filter({ has: page.locator('legend', { hasText: /^Секреты$/ }) })
  await expect(fieldset.getByLabel('Сервис', { exact: true })).toHaveValue('manual')
  await expect(fieldset.getByLabel('Переменная окружения')).toHaveValue('LEGACY_TOKEN')
  await expect(fieldset.getByText('Переменная добавлена вручную', { exact: false })).toBeVisible()
  await fieldset.getByLabel('Переменная окружения').fill('NEW_TOKEN')
  await page.getByRole('button', { name: /Сохранить/ }).click()
  await expect.poll(() => bodies.length).toBe(1)
  expect(bodies[0].configuration.secrets).toEqual({ 'manual/NEW_TOKEN': 'manual-secret-id' })
})
