import { expect, test } from '@playwright/test'

test.beforeEach(async ({ page }) => {
  expect((await page.request.get('/api/v1/bootstrap')).headers()['x-platform-mock']).toBe('true')
  await page.request.post('/api/v1/auth/login', {
    data: { login: 'admin', password: 'PlatformDemo2026!' },
  })
})

test('active projects sort first by default and the select restores catalog order', async ({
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
  const sort = page.getByRole('combobox', { name: 'Сортировка проектов' })
  const cards = page.locator('.project-card h2')
  await expect(sort).toHaveText('Активные сначала')
  await expect(cards).toHaveText(['Active project', 'Idle project'])
  await sort.click()
  await page.getByRole('option', { name: 'Порядок каталога' }).click()
  await expect(cards).toHaveText(['Idle project', 'Active project'])
  await page.reload()
  await expect(sort).toHaveText('Порядок каталога')
  await expect(cards).toHaveText(['Idle project', 'Active project'])
  for (const width of [1440, 900, 390, 320]) {
    await page.setViewportSize({ width, height: 900 })
    await expect.poll(() => page.evaluate(() => document.documentElement.scrollWidth)).toBe(width)
  }
  await sort.click()
  await page.getByRole('option', { name: 'Активные сначала' }).click()
  await expect(cards).toHaveText(['Active project', 'Idle project'])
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
  const heading = page.getByRole('heading', { name: 'Работа проекта' })
  await expect(page.getByRole('heading', { name: 'Приложения' })).toBeVisible()
  await expect(heading).toHaveCount(0)
  await page.getByRole('button', { name: 'Настройки проекта' }).click()
  await expect(page).toHaveURL(root + '/settings')
  await expect(heading).toBeVisible()
  const pause = page.getByRole('button', { name: 'Приостановить проект', exact: true })
  for (const width of [1440, 390]) {
    await page.setViewportSize({ width, height: 900 })
    const panel = page.locator('.panel').filter({ has: heading })
    await expect
      .poll(() =>
        panel.evaluate((card) => {
          const inside = card.querySelector('.project-lifecycle-summary button')
          if (!inside) return 0
          const frame = card.getBoundingClientRect()
          const button = inside.getBoundingClientRect()
          return Math.min(button.left - frame.left, frame.right - button.right)
        }),
      )
      .toBeGreaterThanOrEqual(12)
  }
  await pause.click()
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
