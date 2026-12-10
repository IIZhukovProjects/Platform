import { test, expect } from '@playwright/test'
async function login(page: any) {
  expect((await page.request.get('/api/v1/bootstrap')).headers()['x-platform-mock']).toBe('true')
  expect(
    (
      await page.request.post('/api/v1/auth/login', {
        data: { login: 'admin', password: 'PlatformDemo2026!' },
      })
    ).ok(),
  ).toBeTruthy()
}
test('invitation status filter, contextual create action and password-reset role isolation', async ({
  page,
}) => {
  await login(page)
  await page.route('**/api/v1/invitations', (route) =>
    route.request().method() === 'GET'
      ? route.fulfill({
          json: [
            {
              id: 'active-review',
              email: 'active@example.invalid',
              purpose: 'enroll',
              delivery: 'link',
              expiresAt: '2099-01-01T00:00:00Z',
              revoked: false,
            },
            {
              id: 'revoked-review',
              email: 'revoked@example.invalid',
              purpose: 'enroll',
              delivery: 'link',
              expiresAt: '2099-01-01T00:00:00Z',
              revoked: true,
            },
            {
              id: 'expired-review',
              email: 'expired@example.invalid',
              purpose: 'enroll',
              delivery: 'link',
              expiresAt: '2020-01-01T00:00:00Z',
              revoked: false,
            },
          ],
        })
      : route.continue(),
  )
  await page.goto('/invitations')
  await expect(page.getByText('active@example.invalid', { exact: false })).toBeVisible()
  await expect(page.getByText('revoked@example.invalid', { exact: false })).toHaveCount(0)
  await expect(page.locator('.section-crumbs')).toHaveCount(0)
  await expect(page.locator('[data-gn-aside-panel] a[href="/users"]')).toHaveClass(/current/)
  const filter = page.getByRole('combobox', { name: 'Статус приглашения', exact: true })
  await filter.click()
  await page.getByRole('option', { name: 'Отозванные', exact: true }).click()
  await expect(page.getByText('revoked@example.invalid', { exact: false })).toBeVisible()
  await expect(page.getByText('active@example.invalid', { exact: false })).toHaveCount(0)
  await expect(page.locator('thead th').last()).toHaveText('Статус')
  const last = page.locator('tbody td').last()
  expect(await last.evaluate((el) => getComputedStyle(el).textAlign)).toBe('right')
  await page.locator('.access-filter-action button').click()
  const dialog = page.getByRole('dialog')
  await expect(dialog).toBeVisible()
  const purpose = dialog.getByRole('combobox', { name: 'Назначение', exact: true })
  await purpose.click()
  await page.getByRole('option', { name: 'Сброс пароля', exact: true }).click()
  await expect(dialog.getByRole('combobox', { name: 'Роль', exact: true })).toHaveCount(0)
  await page.keyboard.press('Escape')
})
test('menu removal only appears while dragging and profile is responsive', async ({ page }) => {
  await login(page)
  await page.goto('/profile')
  await expect(page.locator('.profile-identity')).toBeVisible()
  await page.getByRole('button', { name: 'Настроить меню', exact: true }).click()
  const dialog = page.getByRole('dialog', { name: 'Настройка меню', exact: true })
  await expect(dialog.locator('.orange-menu-trash')).toBeHidden()
  await expect(dialog.getByRole('button', { name: /Убрать:/ })).toHaveCount(0)
  const grip = dialog.getByRole('button', { name: 'Переместить: Обзор', exact: true })
  await grip.focus()
  await page.keyboard.press('Space')
  await expect(dialog.locator('.orange-menu-trash')).toBeVisible()
  await page.keyboard.press('Escape')
  await expect(dialog.locator('.orange-menu-trash')).toBeHidden()
  const before = await dialog.locator('.orange-menu-sortable-row').count()
  const handle = (await grip.boundingBox())!
  await page.mouse.move(handle.x + handle.width / 2, handle.y + handle.height / 2)
  await page.mouse.down()
  await page.mouse.move(handle.x + handle.width / 2 + 10, handle.y + handle.height / 2 + 10, {
    steps: 5,
  })
  await expect(dialog.locator('.orange-menu-trash')).toBeVisible()
  const trash = (await dialog.locator('.orange-menu-trash').boundingBox())!
  await page.mouse.move(trash.x + trash.width / 2, trash.y + trash.height / 2, { steps: 20 })
  await expect(dialog.locator('.orange-menu-trash')).toHaveClass(/is-over/)
  await page.mouse.up()
  await expect(dialog.locator('.orange-menu-sortable-row')).toHaveCount(before - 1)
  await expect(dialog.locator('.orange-menu-trash')).toBeHidden()
  await page.keyboard.press('Escape')
  await page.setViewportSize({ width: 390, height: 844 })
  await expect
    .poll(() => page.evaluate(() => document.documentElement.scrollWidth <= innerWidth))
    .toBeTruthy()
})

test('updated access, profile and documentation layouts fit desktop and mobile', async ({
  page,
}) => {
  await login(page)
  for (const width of [1257, 390]) {
    await page.setViewportSize({ width, height: 844 })
    for (const path of [
      '/users',
      '/memberships',
      '/oidc-clients',
      '/invitations',
      '/profile',
      '/documentation',
    ]) {
      await page.goto(path)
      await expect(page.locator('main h1')).toBeVisible()
      await expect
        .poll(() => page.evaluate(() => document.documentElement.scrollWidth <= innerWidth))
        .toBeTruthy()
    }
  }
})
