import { test, expect, type Page } from '@playwright/test'
test.setTimeout(60000)
let cookies: Awaited<ReturnType<ReturnType<Page['context']>['storageState']>> | undefined
async function login(page: Page) {
  expect((await page.request.get('/api/v1/bootstrap')).headers()['x-platform-mock']).toBe('true')
  if (cookies) return page.context().addCookies(cookies.cookies)
  expect(
    (
      await page.request.post('/api/v1/auth/login', {
        data: { login: 'admin', password: 'PlatformDemo2026!' },
      })
    ).ok(),
  ).toBeTruthy()
  cookies = await page.context().storageState()
}
async function gap(page: Page) {
  await expect(page.locator('h1')).toBeVisible()
  await expect
    .poll(() =>
      page.evaluate(() => {
        const crumb = document.querySelector('.section-crumbs')!,
          heading = document.querySelector('h1')!
        return heading.getBoundingClientRect().top - crumb.getBoundingClientRect().bottom
      }),
    )
    .toBeGreaterThanOrEqual(16)
}
async function select(page: Page, name: string, value: string) {
  await page.getByRole('combobox', { name, exact: true }).click()
  await page.getByRole('option', { name: value, exact: true }).click()
}

test('breadcrumbs have spacing, project metadata edits from its toolbar and app labels are compact', async ({
  page,
}) => {
  await login(page)
  let project = await (await page.request.get('/api/v1/projects/lectify')).json()
  const revision = project.revision
  let payload: any, match: string | undefined
  await page.route('**/api/v1/projects/lectify', async (route) => {
    if (route.request().method() === 'PATCH') {
      payload = route.request().postDataJSON()
      match = route.request().headers()['if-match']
      project = { ...project, ...payload, revision: revision + 1 }
    }
    await route.fulfill({ json: project })
  })
  const apps = await (await page.request.get('/api/v1/projects/lectify/applications')).json()
  const app = apps.find((a: any) => a.name === 'Lectify')
  await page.goto('/projects/lectify')
  await gap(page)
  await page.getByRole('button', { name: 'Редактировать проект', exact: true }).click()
  const dialog = page.getByRole('dialog', { name: 'Изменить проект', exact: true })
  await expect(dialog).toBeVisible()
  await dialog.getByLabel('Описание', { exact: true }).fill('Edited project description')
  await dialog.getByLabel('Метки', { exact: true }).fill('{"team":"ui"}')
  await expect(dialog.locator('.json-token-key')).toHaveText('"team":')
  await dialog.getByRole('button', { name: 'Сохранить', exact: true }).click()
  await expect(dialog).toBeHidden()
  await expect(page.locator('.project-heading .subtitle')).toHaveText('Edited project description')
  expect(payload.labels).toEqual({ team: 'ui' })
  expect(match).toBe('"' + revision + '"')
  await page.goto('/projects/lectify/settings')
  await page.getByRole('button', { name: 'Редактировать проект', exact: true }).click()
  const labels = page.getByRole('textbox', { name: 'Метки', exact: true })
  await labels.fill('{\n  "team": "ui",\n  "area": "catalog"\n}')
  await expect(page.locator('.project-settings-value .json-editor .json-token-key')).toHaveCount(2)
  await page.getByRole('button', { name: 'Сохранить изменения', exact: true }).click()
  await expect(labels).toBeHidden()
  expect(payload.labels).toEqual({ team: 'ui', area: 'catalog' })
  expect(match).toBe('"' + (revision + 1) + '"')
  await page.goto('/applications/' + app.id)
  await expect(page.locator('.ga-eyebrow')).toHaveCount(0)
  await gap(page)
  await page.goto('/applications/' + app.id + '/settings')
  await gap(page)
  const pencil = page.getByRole('button', { name: 'Изменить приложение', exact: true })
  await expect(pencil).toBeVisible()
  expect(await pencil.innerText()).toBe('')
  const services = await (
    await page.request.get('/api/v1/applications/' + app.id + '/services')
  ).json()
  await page.goto('/applications/' + app.id + '/services/' + services[0].id)
  await gap(page)
})

test('secret names wrap without horizontal scrolling and plus actions align with filters', async ({
  page,
}) => {
  await login(page)
  await page.route(
    (url) => url.pathname === '/api/v1/secrets/page',
    (route) =>
      route.fulfill({
        json: {
          items: [
            {
              id: 'secret-ui-review',
              name: 'Flowline prod orchestrator endpoint '.repeat(3),
              description: 'Private endpoint for main deployment deploy_' + 'a'.repeat(100),
              status: 'active',
              currentVersion: 12,
              bindings: [],
              updatedAt: new Date().toISOString(),
              allowedActions: ['secret.read'],
            },
          ],
          nextCursor: null,
          hasMore: false,
        },
      }),
  )
  for (const width of [1306, 820, 761, 650, 390]) {
    await page.setViewportSize({ width, height: 900 })
    await page.goto('/secrets')
    const plus = page
      .getByRole('button', { name: 'Создать секрет', exact: true })
      .or(page.getByRole('link', { name: 'Создать секрет', exact: true }))
    if (width > 760) {
      await expect(plus).toBeVisible()
      const box = (await plus.boundingBox())!
      expect(Math.abs(box.width - box.height)).toBeLessThan(1)
    }
    await expect(page.locator('.secret-list-name')).toBeVisible()
    await expect
      .poll(
        () =>
          page
            .locator('.secret-catalog .table-wrap')
            .evaluate((el) => el.scrollWidth - el.clientWidth),
        { message: `Secret table overflows at ${width}px` },
      )
      .toBeLessThanOrEqual(1)
    await expect
      .poll(() => page.evaluate(() => document.documentElement.scrollWidth <= innerWidth))
      .toBeTruthy()
    await page.screenshot({ path: test.info().outputPath(`secrets-${width}.png`) })
  }
  await page.setViewportSize({ width: 1306, height: 900 })
  await page.goto('/users')
  const add = page.getByRole('button', { name: 'Добавить пользователя', exact: true })
  await expect(add).toBeVisible()
  const a = (await add.boundingBox())!,
    s = (await page
      .getByRole('combobox', { name: 'Статус пользователя', exact: true })
      .boundingBox())!
  expect(Math.abs(a.y + a.height / 2 - s.y - s.height / 2)).toBeLessThan(2)
  expect(Math.abs(a.width - a.height)).toBeLessThan(1)
})

test('configuration history opens a highlighted JSON dialog and JSON editors preserve form input', async ({
  page,
}) => {
  await login(page)
  const values = { message: '<img src=x onerror=alert(1)>', count: 7, enabled: true }
  const revision = {
    revision: 1,
    values,
    createdAt: new Date().toISOString(),
    createdBy: 'UI reviewer',
  }
  const detail = {
    id: 'json-review',
    projectId: 'lectify',
    schemaVersion: '1',
    published: revision,
    schema: {
      type: 'object',
      properties: {
        message: { type: 'string' },
        count: { type: 'number' },
        enabled: { type: 'boolean' },
      },
    },
  }
  await page.route('**/api/v1/configurations', (route) =>
    route.fulfill({
      json: [
        {
          id: detail.id,
          projectId: 'lectify',
          applicationName: 'Lectify',
          environmentName: 'prod',
          serviceName: 'backend',
          schemaVersion: '1',
          revision: 1,
        },
      ],
    }),
  )
  await page.route('**/api/v1/configurations/json-review', (route) =>
    route.fulfill({ json: detail }),
  )
  await page.route('**/api/v1/configurations/json-review/revisions', (route) =>
    route.fulfill({ json: [revision] }),
  )
  await page.goto('/configurations/json-review/history')
  await page.getByRole('button', { name: 'Посмотреть v1', exact: true }).click()
  const dialog = page.getByRole('dialog', { name: 'Конфигурация · v1', exact: true })
  await expect(dialog).toBeVisible()
  await expect(dialog.locator('.json-token-key')).toHaveCount(3)
  await expect(dialog.locator('img')).toHaveCount(0)
  expect(await dialog.locator('code').innerText()).toBe(JSON.stringify(values, null, 2))
  await page.keyboard.press('Escape')
  await expect(dialog).toBeHidden()
  await page.goto('/configurations/json-review/edit')
  const editor = page.getByRole('textbox', { name: 'Конфигурация JSON', exact: true })
  await editor.fill('{"message":"changed","count":8,"enabled":false}')
  await page.getByRole('button', { name: 'Предпросмотр', exact: true }).click()
  await expect(page.getByRole('heading', { name: 'JSON к публикации', exact: true })).toBeVisible()
  await expect(page.locator('.config-values .json-token-number')).toHaveText('8')
  await page.setViewportSize({ width: 390, height: 844 })
  await expect
    .poll(() => page.locator('main').evaluate((el) => el.getBoundingClientRect().width))
    .toBeGreaterThan(370)
  await expect
    .poll(() => page.evaluate(() => document.documentElement.scrollWidth <= innerWidth))
    .toBeTruthy()
  const fonts = await editor.evaluate((input) => {
    const preview = input.previousElementSibling!
    return [getComputedStyle(input).fontSize, getComputedStyle(preview).fontSize]
  })
  expect(fonts[0]).toBe(fonts[1])
  await page.screenshot({ path: test.info().outputPath('json-editor-mobile.png') })
})

test('deployment project search stays client-side and session list defaults to active including expiry', async ({
  page,
}) => {
  await login(page)
  let summaries = 0
  await page.route('**/api/v1/deployments', (route) => {
    summaries++
    return route.fulfill({ json: { applications: [], environments: [], deliveries: {} } })
  })
  await page.goto('/deployments')
  await expect(page.getByRole('searchbox', { name: 'Поиск проектов', exact: true })).toBeVisible()
  await expect.poll(() => summaries).toBe(1)
  const search = page.getByRole('searchbox', { name: 'Поиск проектов', exact: true })
  await search.fill('definitely-no-project')
  await expect(page.getByText('Проекты не найдены.', { exact: true })).toBeVisible()
  await search.fill('Lectify')
  await expect(page.locator('.delivery-board-project')).toHaveCount(1)
  expect(summaries).toBe(1)
  const future = new Date(Date.now() + 3600000).toISOString(),
    past = new Date(Date.now() - 3600000).toISOString()
  await page.route('**/api/v1/me/sessions', (route) =>
    route.fulfill({
      json: [
        {
          id: 'active-review',
          createdAt: past,
          lastSeenAt: past,
          expiresAt: future,
          revoked: false,
          current: false,
        },
        {
          id: 'revoked-review',
          createdAt: past,
          lastSeenAt: past,
          expiresAt: future,
          revoked: true,
          current: false,
        },
        {
          id: 'expired-review',
          createdAt: past,
          lastSeenAt: past,
          expiresAt: past,
          revoked: false,
          current: false,
        },
      ],
    }),
  )
  await page.goto('/profile/sessions')
  await expect(page.locator('tbody tr')).toHaveCount(1)
  await select(page, 'Статус сессии', 'Все сессии')
  await expect(page.locator('tbody tr')).toHaveCount(3)
  await select(page, 'Статус сессии', 'Завершённые')
  await expect(page.locator('tbody tr')).toHaveCount(2)
  await expect(page.getByRole('button', { name: 'Завершить', exact: true })).toHaveCount(0)
})
