import { expect, test } from '@playwright/test'

test.beforeEach(async ({ page }) => {
  expect((await page.request.get('/api/v1/bootstrap')).headers()['x-platform-mock']).toBe('true')
  await page.request.post('/api/v1/auth/login', {
    data: { login: 'admin', password: 'PlatformDemo2026!' },
  })
})

test('active projects sort first by default and the switch restores catalog order', async ({
  page,
}) => {
  const projects = [
    { id: 'idle', name: 'Idle project', slug: 'idle' },
    { id: 'active', name: 'Active project', slug: 'active' },
  ]
  await page.route('**/api/v1/projects', (route) => route.fulfill({ json: projects }))
  await page.route('**/api/v1/project-delivery-activity', (route) =>
    route.fulfill({ json: ['active'] }),
  )
  await page.goto('/projects')
  const toggle = page.getByRole('checkbox', { name: 'Активные сначала' })
  const cards = page.locator('.project-card h2')
  await expect(toggle).toBeChecked()
  await expect(cards).toHaveText(['Active project', 'Idle project'])
  await toggle.press('Space')
  await expect(cards).toHaveText(['Idle project', 'Active project'])
  await page.reload()
  await expect(toggle).not.toBeChecked()
  await expect(cards).toHaveText(['Idle project', 'Active project'])
})

test('project suspension confirms all environments and resume submits one operation', async ({
  page,
}) => {
  const projects = await (await page.request.get('/api/v1/projects')).json()
  const root = '/projects/' + projects[0].id
  const path = '**/api/v1' + root + '/delivery-lifecycle'
  const targets = [
    {
      applicationId: 'app1',
      applicationName: 'First service',
      environmentId: 'one',
      environment: 'prod',
    },
    {
      applicationId: 'app2',
      applicationName: 'Second service',
      environmentId: 'two',
      environment: 'test',
    },
  ]
  let revision = 'initial'
  let stopped = 0
  let resumed = 0
  await page.route(path, (route) =>
    route.fulfill({
      json: {
        revision,
        active: stopped ? 0 : 2,
        suspended: stopped ? 2 : 0,
        blocked: false,
        lastBatch: stopped
          ? {
              kind: 'suspend',
              items: targets.map((target) => ({
                ...target,
                operationId: target.environmentId,
                status: 'succeeded',
              })),
            }
          : null,
      },
    }),
  )
  await page.route(path + '/suspension-plan', (route) =>
    route.fulfill({
      json: {
        revision,
        items: targets.map((target) => ({
          ...target,
          planId: 'plan-' + target.environmentId,
          clusters: [],
        })),
      },
    }),
  )
  await page.route(path + '/suspensions', (route) => {
    expect(route.request().postDataJSON()).toEqual({
      revision: 'initial',
      plans: { one: 'plan-one', two: 'plan-two' },
    })
    expect(route.request().headers()['idempotency-key']).toBeTruthy()
    stopped++
    revision = 'paused'
    return route.fulfill({ status: 202, json: {} })
  })
  await page.route(path + '/resumptions', (route) => {
    expect(route.request().postDataJSON()).toEqual({ revision: 'paused' })
    expect(route.request().headers()['idempotency-key']).toBeTruthy()
    resumed++
    return route.fulfill({ status: 202, json: {} })
  })
  await page.goto(root)
  await page.getByRole('button', { name: 'Приостановить проект', exact: true }).click()
  await expect(page.getByText('First service · prod', { exact: true })).toBeVisible()
  await expect(page.getByText('Second service · test', { exact: true })).toBeVisible()
  expect(stopped).toBe(0)
  await page.getByRole('button', { name: 'Подтвердить приостановку проекта' }).click()
  await expect(page.getByRole('link', { name: 'Second service · test' })).toBeVisible()
  await page.getByRole('button', { name: 'Возобновить проект' }).click()
  await page
    .getByRole('dialog')
    .getByRole('button', { name: /Подтвердить/ })
    .click()
  await expect.poll(() => resumed).toBe(1)
  expect(stopped).toBe(1)
})
