import { test, expect } from '@playwright/test'

test('mobile login fields keep readable text centred and fit narrow screens', async ({ page }) => {
  for (const width of [320, 390, 430]) {
    await page.setViewportSize({ width, height: 844 })
    await page.goto('/login')
    const login = page.getByRole('textbox', { name: 'Логин', exact: true })
    await expect(login).toBeVisible()
    await login.fill('mobile-user')
    const password = page.locator('input[name=password]')
    await password.fill('sample password')
    for (const input of [login, password]) {
      const metrics = await input.evaluate((element) => {
        const style = getComputedStyle(element)
        const control = element.getBoundingClientRect()
        const field = element.closest('.g-text-input__content')!.getBoundingClientRect()
        return {
          font: parseFloat(style.fontSize),
          height: field.height,
          centre: Math.abs(control.y + control.height / 2 - field.y - field.height / 2),
          paddingTop: style.paddingTop,
          paddingBottom: style.paddingBottom,
        }
      })
      expect(metrics.font).toBeGreaterThanOrEqual(16)
      expect(metrics.height).toBeGreaterThanOrEqual(48)
      expect(metrics.centre).toBeLessThanOrEqual(1)
      expect(metrics.paddingTop).toBe(metrics.paddingBottom)
    }
    await password.focus()
    const focus = await password.evaluate((element) => {
      const field = element.closest('.g-text-input__content')!
      const outer = getComputedStyle(field)
      return {
        inputOutline: getComputedStyle(element).outlineStyle,
        ring: outer.outlineStyle,
        ringWidth: parseFloat(outer.outlineWidth),
        radius: parseFloat(outer.borderTopLeftRadius),
      }
    })
    expect(focus.inputOutline).toBe('none')
    expect(focus.ring).toBe('solid')
    expect(focus.ringWidth).toBeGreaterThanOrEqual(2)
    expect(focus.radius).toBeGreaterThan(0)
    const submit = page.getByRole('button', { name: 'Войти', exact: true })
    expect((await submit.boundingBox())!.height).toBeGreaterThanOrEqual(48)
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true)
    if (width === 390)
      await page.screenshot({ path: test.info().outputPath('mobile-login.png'), fullPage: true })
  }
  await page.setViewportSize({ width: 390, height: 844 })
  await page.evaluate(() => localStorage.setItem('platform.appearance', 'plum'))
  await page.reload()
  await expect(page.locator('meta[name="theme-color"]')).toHaveAttribute('content', '#19191d')
  await expect(page.locator('.g-root')).toHaveClass(/g-root_theme_dark/)
  await page.screenshot({ path: test.info().outputPath('mobile-login-dark.png'), fullPage: true })
})

test('mobile catalogs and operational pages retain usable spacing without page overflow', async ({
  page,
}) => {
  expect((await page.request.get('/api/v1/bootstrap')).headers()['x-platform-mock']).toBe('true')
  const login = await page.request.post('/api/v1/auth/login', {
    data: { login: 'admin', password: 'PlatformDemo2026!' },
  })
  expect(login.ok()).toBe(true)
  const errors: string[] = []
  page.on('pageerror', (error) => errors.push(error.message))
  for (const width of [320, 390, 760]) {
    await page.setViewportSize({ width, height: 844 })
    for (const route of [
      '/projects',
      '/deployments',
      '/vps',
      '/data',
      '/secrets',
      '/operations',
      '/documentation',
      '/profile',
    ]) {
      await page.goto(route)
      await expect(page.locator('main h1').first()).toBeVisible()
      await expect
        .poll(() => page.evaluate(() => document.documentElement.scrollWidth <= innerWidth))
        .toBe(true)
      const heading = (await page.locator('main h1').first().boundingBox())!
      expect(heading.x).toBeGreaterThanOrEqual(12)
      expect(heading.x + heading.width).toBeLessThanOrEqual(width - 12)
      for (const input of await page.locator('main .g-text-input__control:visible').all()) {
        expect(
          await input.evaluate((element) => parseFloat(getComputedStyle(element).fontSize)),
        ).toBeGreaterThanOrEqual(16)
        expect((await input.boundingBox())!.height).toBeGreaterThanOrEqual(40)
      }
      for (const text of await page
        .locator(
          'main .g-select-control__option-text:visible, main .g-select-control__placeholder:visible',
        )
        .all())
        expect(
          await text.evaluate((element) => parseFloat(getComputedStyle(element).fontSize)),
        ).toBeGreaterThanOrEqual(16)
      if (width === 390)
        await page.screenshot({
          path: test.info().outputPath(`mobile-${route.slice(1)}.png`),
          fullPage: true,
        })
    }
  }
  expect(errors).toEqual([])
})
