import { test, expect, type Locator, type Page } from '@playwright/test'

let cookies: Awaited<ReturnType<ReturnType<Page['context']>['cookies']>> | undefined

async function login(page: Page) {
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
}
async function wheel(item: Locator, deltaX: number, deltaY = 0, ctrlKey = false) {
  return item.evaluate(
    (element, values) =>
      element.dispatchEvent(
        new WheelEvent('wheel', {
          ...values,
          bubbles: true,
          cancelable: true,
        }),
      ),
    { deltaX, deltaY, ctrlKey },
  )
}

test('trackpad swipe dismisses error toast while vertical scrolling, pinch and short swipes are preserved', async ({
  page,
}) => {
  await login(page)
  await page.route('**/api/v1/configurations', (route) =>
    route.fulfill({
      status: 503,
      json: {
        error: { code: 'SOURCE_UNAVAILABLE', message: 'Swipe error example', retryable: true },
      },
    }),
  )
  await page.route('**/api/v1/observability/projects', (route) => route.fulfill({ json: [] }))
  await page.goto('/configurations')
  const toast = page.getByRole('group', { name: 'Swipe error example', exact: true })
  await expect(toast).toBeVisible()
  expect(await wheel(toast, 0, 100)).toBe(true)
  expect(await wheel(toast, 100, 0, true)).toBe(true)
  expect(await wheel(toast, 18)).toBe(false)
  await expect(toast.locator('.swipe-dismiss-content')).not.toHaveCSS(
    'transform',
    'matrix(1, 0, 0, 1, 0, 0)',
  )
  await expect(toast.locator('.swipe-dismiss-content')).toHaveCSS(
    'transform',
    'matrix(1, 0, 0, 1, 0, 0)',
  )
  await expect(toast).toBeVisible()
  const toastBox = (await toast.boundingBox())!
  await page.mouse.move(toastBox.x + toastBox.width / 2, toastBox.y + toastBox.height / 2)
  await page.mouse.wheel(-140, 0)
  await expect(toast).toHaveCount(0)
  await page.locator('.notification-toggle').click()
  const drawer = page.getByRole('dialog', { name: 'Уведомления', exact: true })
  const history = drawer.getByRole('group', { name: 'Уведомление Ошибка API (503)', exact: true })
  await expect(history).toBeVisible()
  await history.getByRole('button', { name: 'Ошибка API (503)', exact: false }).focus()
  await page.keyboard.press('Delete')
  await expect(history).toHaveCount(0)
  await expect(
    drawer.getByRole('button', { name: 'Закрыть уведомления', exact: true }),
  ).toBeFocused()
  await expect(drawer.getByText('Уведомлений пока нет.', { exact: true })).toBeVisible()
})

test('swiping monitoring alerts hides them locally and never acknowledges the rule', async ({
  page,
}) => {
  await login(page)
  let mutations = 0
  page.on('request', (request) => {
    if (request.url().includes('/observability/') && request.method() !== 'GET') mutations++
  })
  await page.route('**/api/v1/observability/projects', (route) =>
    route.fulfill({
      json: [
        {
          projectId: 'lectify',
          projectName: 'Lectify',
          assignment: null,
          alerts: [
            {
              id: 'swipe-alert',
              name: 'Алерт для смахивания',
              enabled: true,
              state: 'firing',
              evaluation: 'ok',
              evaluatedAt: Date.now() / 1000,
              firedAt: 123,
              value: 0,
            },
          ],
        },
      ],
    }),
  )
  await page.goto('/projects')
  await page.locator('.notification-toggle').click()
  const drawer = page.getByRole('dialog', { name: 'Уведомления', exact: true })
  const alert = drawer.getByRole('group', { name: 'Алерт Алерт для смахивания', exact: true })
  await expect(alert).toBeVisible()
  await page.screenshot({
    path: test.info().outputPath('swipe-alert-panel.png'),
    fullPage: true,
    animations: 'disabled',
  })
  const original = page.url()
  expect(await wheel(alert, 140)).toBe(false)
  // Momentum must not turn a swipe into navigation.
  await alert.getByRole('link').dispatchEvent('click')
  expect(page.url()).toBe(original)
  await expect(alert).toHaveCount(0)
  await expect(
    drawer.getByText('Все текущие алерты скрыты в уведомлениях.', { exact: false }),
  ).toBeVisible()
  await drawer.getByRole('button', { name: 'Закрыть уведомления', exact: true }).click()
  await page.locator('.notification-toggle').click()
  await expect(alert).toHaveCount(0)
  await drawer.getByRole('button', { name: 'Показать скрытые алерты', exact: true }).click()
  await expect(alert).toBeVisible()
  await alert.getByRole('button', { name: 'Скрыть уведомление', exact: true }).click()
  await expect(alert).toHaveCount(0)
  expect(mutations).toBe(0)
})
