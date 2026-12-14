import { test, expect, type Page } from '@playwright/test'

let cookies: Awaited<ReturnType<ReturnType<Page['context']>['cookies']>> | undefined
async function login(page: Page) {
  expect((await page.request.get('/api/v1/bootstrap')).headers()['x-platform-mock']).toBe('true')
  if (cookies) return page.context().addCookies(cookies)
  expect(
    (
      await page.request.post('/api/v1/auth/login', {
        data: { login: 'admin', password: 'PlatformDemo2026!' },
      })
    ).ok(),
  ).toBeTruthy()
  cookies = await page.context().cookies()
}

test('empty logs stay steady while polling and collect the final output', async ({ page }) => {
  await login(page)
  let complete = false,
    logReads = 0
  let release!: () => void
  const pause = new Promise<void>((resolve) => {
    release = resolve
  })
  await page.route('**/api/v1/operations/polish-operation', (route) => {
    const op = {
      id: 'polish-operation',
      kind: 'vps.onboard',
      status: complete ? 'succeeded' : 'running',
      target: { type: 'vps', id: 'vps_lectify' },
      allowedActions: [],
      queuedAt: new Date().toISOString(),
      finishedAt: null,
      result: {},
      error: null,
      progress: { completedSteps: 4, totalSteps: 14 },
      steps: Array.from({ length: 14 }, (_, index) => ({
        id: String(index),
        key: 'setup',
        title: [
          'Проверка соединения с сервером',
          'Установка Docker и Compose',
          'Подготовка каталогов и прав доступа',
          'Настройка сети и проверка доступности агента',
        ][index % 4],
        status: index < 4 ? 'succeeded' : index === 4 ? 'running' : 'queued',
      })),
    }
    return route.fulfill({
      json: { data: { id: op.id }, entities: { operations: { [op.id]: op } } },
    })
  })
  await page.route('**/api/v1/operations/polish-operation/logs?*', async (route) => {
    logReads++
    if (logReads === 3) await pause
    const text = complete ? 'Готово: агент подключён.\n' : ''
    await route.fulfill({ json: { data: text, nextCursor: text.length, truncated: false } })
  })
  await page.goto('/operations/polish-operation')
  const waiting = page.getByText('Ожидаем вывод операции', { exact: true })
  await expect(waiting).toBeVisible()
  const initial = await page.locator('.operation-log-body').boundingBox()
  await expect.poll(() => logReads).toBeGreaterThanOrEqual(3)
  await expect(waiting).toBeVisible()
  await expect(page.locator('.operation-log-body .content-skeleton')).toHaveCount(0)
  expect((await page.locator('.operation-log-body').boundingBox())!.height).toBe(initial!.height)
  await page.screenshot({ path: test.info().outputPath('operations-desktop.png'), fullPage: true })
  await page.setViewportSize({ width: 390, height: 844 })
  await expect
    .poll(() => page.evaluate(() => document.documentElement.scrollWidth <= innerWidth))
    .toBeTruthy()
  await expect
    .poll(() => page.locator('#main').evaluate((el) => el.getBoundingClientRect().width))
    .toBeGreaterThan(385)
  const step = page.locator('.operation-workspace li button').first()
  expect((await step.boundingBox())!.height).toBeGreaterThanOrEqual(48)
  await page.screenshot({ path: test.info().outputPath('operations-mobile.png'), fullPage: true })
  release()
  complete = true
  await expect(page.getByLabel('Вывод операции')).toContainText('Готово: агент подключён.')
})

test('page motion respects reduced motion and leaves filtering in place', async ({ page }) => {
  await login(page)
  await page.addInitScript(() => {
    const original = Element.prototype.animate
    ;(window as any).pageMotions = 0
    Element.prototype.animate = function (...args: Parameters<typeof original>) {
      if (this.id === 'main') (window as any).pageMotions++
      return original.apply(this, args)
    }
  })
  await page.goto('/projects')
  const search = page
    .getByRole('searchbox')
    .or(page.getByRole('textbox', { name: /Найти|Поиск/ }))
    .first()
  await expect(page.locator('a.project-card').first()).toBeVisible()
  const motions = await page.evaluate(() => (window as any).pageMotions)
  expect(motions).toBeGreaterThan(0)
  await search.fill('lect')
  await expect(search).toHaveValue('lect')
  expect(await page.evaluate(() => (window as any).pageMotions)).toBe(motions)
  await search.fill('')
  await page.locator('a.project-card').first().hover()
  await page.screenshot({ path: test.info().outputPath('projects-desktop.png'), fullPage: true })
  await page.emulateMedia({ reducedMotion: 'reduce' })
  await page.reload()
  await expect(page.locator('a.project-card').first()).toBeVisible()
  expect(await page.evaluate(() => (window as any).pageMotions)).toBe(0)
  await page.locator('a.project-card').first().hover()
  await expect(page.locator('a.project-card').first()).toHaveCSS('transform', 'none')
})
