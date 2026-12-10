import { test, expect } from '@playwright/test'
test('mobile spacing, list cards and dock fit small screens while desktop remains identical', async ({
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
  const apps = await (await page.request.get('/api/v1/projects/lectify/applications')).json()
  const app = apps.find((a: any) => a.name === 'Lectify')
  const routes = [
    '/',
    '/projects',
    '/projects/lectify',
    '/applications/' + app.id,
    '/vps',
    '/vps/vps_lectify',
    '/data',
    '/users',
    '/memberships',
    '/invitations',
    '/profile',
    '/operations',
    '/documentation',
    '/traffic',
  ]
  const errors: string[] = []
  page.on('pageerror', (error) => errors.push(error.message))
  for (const width of [390, 320, 760]) {
    await page.setViewportSize({ width, height: 844 })
    for (const path of routes) {
      await page.goto(path)
      await expect(page.locator('main h1').first()).toBeVisible()
      await expect
        .poll(() => page.evaluate(() => document.documentElement.scrollWidth <= innerWidth))
        .toBeTruthy()
      const menu = page.getByRole('button', { name: 'Открыть меню', exact: true })
      const bell = page.getByRole('button', { name: 'Уведомления', exact: true })
      const a = (await menu.boundingBox())!,
        b = (await bell.boundingBox())!
      expect(a.y).toBe(b.y)
      expect(a.x + a.width).toBeLessThan(b.x)
      if (width === 390)
        await page.screenshot({
          path: test.info().outputPath(path.replaceAll('/', '-') + '-mobile.png'),
        })
      if (path === '/vps' && width <= 600) {
        await expect(page.locator('.vps-list-table tbody tr').first()).toBeVisible()
        const rowBox = (await page.locator('.vps-list-table tbody tr').first().boundingBox())!
        const nameBox = (await page.locator('.vps-list-table tbody tr td').first().boundingBox())!
        expect(nameBox.width).toBeGreaterThan(rowBox.width - 50)

        expect(
          await page
            .locator('.vps-list-table tbody tr')
            .first()
            .evaluate((el) => getComputedStyle(el).display),
        ).toBe('grid')
      }
    }
  }
  await page.setViewportSize({ width: 390, height: 844 })
  await page.goto('/projects')
  await page.getByRole('button', { name: 'Создать проект', exact: true }).click()
  const create = page.getByRole('dialog', { name: 'Новый проект', exact: true })
  await expect(create).toBeVisible()
  expect((await create.boundingBox())!.width).toBeLessThanOrEqual(366)
  await page.keyboard.press('Escape')
  await page.getByRole('button', { name: 'Открыть меню', exact: true }).click()
  const navigation = page.getByRole('dialog', { name: 'PLATFORM', exact: true })
  await expect(navigation).toBeVisible()
  await navigation.getByRole('link', { name: 'Профиль', exact: true }).click()
  await expect(page).toHaveURL(/\/profile/)
  await expect(navigation).toBeHidden()
  await page.getByRole('button', { name: 'Уведомления', exact: true }).click()
  const notifications = page.getByRole('dialog', { name: 'Уведомления', exact: true })
  await expect(notifications).toBeVisible()
  expect((await notifications.boundingBox())!.width).toBeLessThanOrEqual(390)
  await page.keyboard.press('Escape')
  await page.setViewportSize({ width: 1440, height: 1000 })
  for (const path of [
    '/',
    '/projects/lectify',
    '/applications/' + app.id,
    '/vps',
    '/users',
    '/profile',
  ]) {
    await page.goto(path)
    await expect(page.locator('main h1').first()).toBeVisible()
    await expect(page.locator('.mobile-menu-toggle')).toBeHidden()
    await page.waitForLoadState('networkidle')
    const desktop = () =>
      page.locator('main').evaluate((el) =>
        [el, ...el.querySelectorAll('*')].map((node) => {
          const r = node.getBoundingClientRect(),
            s = getComputedStyle(node)
          return [r.x, r.y, r.width, r.height, s.padding, s.margin, s.fontSize, s.display]
        }),
      )
    const before = await desktop()
    // Disable just the isolated mobile rules and compare every desktop element's geometry and spacing.
    await page.evaluate(() => {
      for (const style of document.querySelectorAll('style'))
        if (style.textContent?.includes('Phone and narrow tablet presentation only'))
          style.sheet!.disabled = true
    })
    expect(await desktop()).toEqual(before)
  }
  expect(errors).toEqual([])
})
