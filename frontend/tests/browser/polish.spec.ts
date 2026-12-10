import { test, expect, type Page } from '@playwright/test'

let cookies: Awaited<ReturnType<ReturnType<Page['context']>['storageState']>> | undefined
async function login(page: Page) {
  const bootstrap = await page.request.get('/api/v1/bootstrap')
  expect(bootstrap.headers()['x-platform-mock'], 'UI checks must use the mock').toBe('true')
  if (cookies) {
    await page.context().addCookies(cookies.cookies)
    return
  }
  expect(
    (
      await page.request.post('/api/v1/auth/login', {
        data: { login: 'admin', password: 'PlatformDemo2026!' },
      })
    ).ok(),
  ).toBeTruthy()
  cookies = await page.context().storageState()
}

test('short create forms open in bounded dialogs and cancel without mutations', async ({
  page,
}) => {
  await login(page)
  const writes: string[] = []
  page.on('request', (request) => {
    if (['POST', 'PATCH', 'PUT', 'DELETE'].includes(request.method())) writes.push(request.url())
  })
  for (const [route, button, title] of [
    ['/projects', 'Создать проект', 'Новый проект'],
    ['/observability/zones', 'Создать зону', 'Новая зона'],
    ['/traffic', 'Создать пул', 'Новый публичный прокси'],
    ['/documentation', 'Подключить репозиторий', 'Подключить документацию'],
    ['/data/targets', 'Создать назначение', 'Новое назначение'],
  ]) {
    await page.goto(route)
    await page.getByRole('button', { name: button, exact: true }).click()
    const dialog = page.getByRole('dialog', { name: title, exact: true })
    await expect(dialog).toBeVisible()
    await expect.poll(async () => (await dialog.boundingBox())!.width).toBeLessThanOrEqual(600)
    await page.keyboard.press('Escape')
    await expect(dialog).toBeHidden()
  }
  expect(writes).toEqual([])
})

test('compact mobile action keeps its icon, accessible name and tooltip', async ({ page }) => {
  await login(page)
  await page.setViewportSize({ width: 390, height: 844 })
  await page.goto('/users')
  const add = page.getByRole('button', { name: 'Добавить пользователя', exact: true })
  await expect(add).toBeVisible()
  await expect(add.locator('svg')).toBeVisible()
  expect((await add.textContent())?.trim()).toBe('')
  await add.click()
  const dialog = page.getByRole('dialog')
  await expect(dialog).toBeVisible()
  await expect
    .poll(() => page.evaluate(() => document.documentElement.scrollWidth <= innerWidth))
    .toBeTruthy()
  await page.keyboard.press('Escape')
  await expect(dialog).toBeHidden()
})

test('project context, three-column cards and environment overview stay compact', async ({
  page,
}) => {
  await login(page)
  await page.setViewportSize({ width: 1257, height: 800 })
  const apps = await (await page.request.get('/api/v1/projects/lectify/applications')).json()
  const app = apps.find((item: any) => item.name === 'Lectify')
  await page.goto('/projects/lectify')
  const grid = page.locator('.project-app-grid')
  await expect(grid).toBeVisible()
  expect(
    await grid.evaluate((el) => getComputedStyle(el).gridTemplateColumns.split(' ').length),
  ).toBe(3)
  const title = page.locator('.project-app-title').first()
  const frame = (await title.boundingBox())!,
    arrow = (await title.locator('svg').boundingBox())!
  expect(frame.x + frame.width - arrow.x - arrow.width).toBeLessThan(2)
  const add = page.getByRole('button', { name: 'Добавить приложение', exact: true })
  const size = (await add.boundingBox())!
  expect(size.width).toBe(size.height)
  await page.goto('/applications/' + app.id)
  await expect(page.locator('.section-crumbs a[href="/projects/lectify"]')).toBeVisible()
  await expect(page.locator('.ga-environments')).toBeVisible()
  expect(
    await page
      .locator('.ga-environments')
      .evaluate((el) => getComputedStyle(el).gridTemplateColumns.split(' ').length),
  ).toBe(3)
  await page.locator('.ga-env-link').first().click()
  await expect(page.getByRole('navigation', { name: 'Разделы окружения' })).toBeVisible()
  await expect(page.locator('main h1')).toHaveCount(0)
})
