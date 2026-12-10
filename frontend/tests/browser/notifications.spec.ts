import { test, expect } from '@playwright/test'
test('notifications keep session errors, load permitted alerts on demand and remain below dialogs', async ({
  page,
}) => {
  expect((await page.request.get('/api/v1/bootstrap')).headers()['x-platform-mock']).toBe('true')
  expect(
    (
      await page.request.post('/api/v1/auth/login', {
        data: { login: 'admin', password: 'PlatformDemo2026!' },
      })
    ).ok(),
  ).toBeTruthy()
  await page.route('**/api/v1/configurations', (route) =>
    route.fulfill({
      status: 503,
      json: {
        error: { code: 'SOURCE_UNAVAILABLE', message: 'Test source unavailable', retryable: true },
      },
    }),
  )
  let requests = 0
  await page.route('**/api/v1/observability/projects', (route) => {
    requests++
    return route.fulfill({
      json: [
        {
          projectId: 'lectify',
          projectName: 'Lectify',
          assignment: null,
          alerts: [
            {
              id: 'review-alert',
              projectId: 'lectify',
              name: 'Проверка уведомлений',
              enabled: true,
              state: 'firing',
              evaluation: 'ok',
              evaluatedAt: Date.now() / 1000,
              value: 0,
            },
          ],
        },
      ],
    })
  })
  await page.goto('/configurations')
  await expect(page.locator('.notification-count')).toHaveText('1')
  expect(requests).toBe(0)
  await page.locator('.ui-error-toast .g-alert__close-btn').click()
  await expect(page.locator('.ui-error-toast')).toHaveCount(0)
  const bellBox = (await page.locator('.notification-toggle').boundingBox())!
  expect(bellBox.width).toBe(40)
  expect(bellBox.height).toBe(40)

  const bell = page.getByRole('button', { name: 'Уведомления', exact: true })
  await bell.click()
  const drawer = page.getByRole('dialog', { name: 'Уведомления', exact: true })
  await expect(drawer).toBeVisible()
  await expect(page.getByRole('region', { name: 'Ошибки', includeHidden: true })).toBeHidden()
  await expect(drawer.getByText('Ошибка API (503)', { exact: true })).toBeVisible()
  await expect(drawer.getByText('Проверка уведомлений', { exact: true }).first()).toBeVisible()
  expect(requests).toBeGreaterThan(0)
  await page.screenshot({ path: test.info().outputPath('notifications.png'), fullPage: true })
  const initialUrl = page.url()
  await drawer.getByRole('button', { name: 'Ошибка API (503)', exact: false }).click()
  const details = page.getByRole('dialog', { name: 'Ошибка API (503)', exact: true })
  await expect(details.getByText('Test source unavailable', { exact: true })).toBeVisible()
  expect(page.url()).toBe(initialUrl)
  await page.keyboard.press('Escape')
  await bell.click()
  await drawer.getByRole('button', { name: 'Очистить', exact: true }).click()
  await expect(drawer.getByText('Уведомлений пока нет.', { exact: true })).toBeVisible()

  await page.keyboard.press('Escape')
  await expect(drawer).toBeHidden()
  await page.locator('[data-gn-aside-panel] a[href="/projects"]').click()
  await page.getByRole('button', { name: 'Создать проект', exact: true }).click()
  await expect(page.getByRole('dialog', { name: 'Новый проект', exact: true })).toBeVisible()
  expect(
    await page.locator('.notification-toggle').evaluate((el) => {
      const box = el.getBoundingClientRect()
      return (
        document
          .elementFromPoint(box.x + box.width / 2, box.y + box.height / 2)
          ?.closest('.notification-toggle') === null
      )
    }),
  ).toBeTruthy()
  await page.keyboard.press('Escape')
  await page.setViewportSize({ width: 390, height: 844 })
  await bell.click()
  await expect(drawer).toBeVisible()
  await expect
    .poll(() => page.evaluate(() => document.documentElement.scrollWidth <= innerWidth))
    .toBeTruthy()
  await page.keyboard.press('Escape')
  await page.getByRole('button', { name: 'Открыть меню', exact: true }).click()
  await page.getByRole('link', { name: 'Профиль', exact: true }).click()
  await page.getByRole('button', { name: 'Выйти', exact: true }).click()
  await expect(page).toHaveURL(/\/login/)
  await expect(bell).toHaveCount(0)
  expect(
    (await page.evaluate(() => JSON.stringify(localStorage))).includes('Ошибка API'),
  ).toBeFalsy()
})
