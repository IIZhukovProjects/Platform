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
test('appearance offers three themes, persists selection and supports keyboard control', async ({
  page,
}) => {
  await login(page)
  const writes: string[] = []
  page.on('request', (req) => {
    if (req.url().includes('/api/v1/') && !['GET', 'HEAD'].includes(req.method()))
      writes.push(req.method())
  })
  await page.goto('/profile')
  await page.getByRole('button', { name: 'Настройки', exact: true }).click()
  await expect(page).toHaveURL(/\/profile$/)
  await expect(page.getByRole('dialog', { name: 'Настройки', exact: true })).toBeVisible()
  await expect(page.getByRole('radio')).toHaveCount(3)
  await expect(page.getByText('Раздел не найден.', { exact: true })).toHaveCount(0)
  await page.getByText('Слива', { exact: true }).click()
  await expect(page.locator('.g-root')).toHaveClass(/g-root_theme_dark/)
  await expect(page.getByRole('radio', { name: /Слива/ })).toBeChecked()
  await expect(page.locator('meta[name="theme-color"]')).toHaveAttribute('content', '#19191d')
  const plumIcon = await page.locator('link[rel="icon"]').getAttribute('href')
  expect(decodeURIComponent(plumIcon!)).toContain('fill="#76556f"')
  expect(decodeURIComponent(plumIcon!)).toContain('fill="#eeeaf0"')
  await page.reload()
  await expect(page.locator('.g-root')).toHaveClass(/g-root_theme_dark/)
  await expect(page.locator('meta[name="theme-color"]')).toHaveAttribute('content', '#19191d')
  await expect(page.locator('link[rel="icon"]')).toHaveAttribute('href', plumIcon!)
  await page.getByRole('button', { name: 'Настройки', exact: true }).click()
  await page.getByRole('radio', { name: /Слива/ }).focus()
  await page.keyboard.press('ArrowRight')
  await expect(page.getByRole('radio', { name: /Новый год/ })).toBeChecked()
  await expect(page.locator('meta[name="theme-color"]')).toHaveAttribute('content', '#f5efed')
  expect(
    decodeURIComponent((await page.locator('link[rel="icon"]').getAttribute('href'))!),
  ).toContain('fill="#a33f4a"')
  await expect(page.locator('.g-root')).toHaveClass(/g-root_theme_light/)
  await page.screenshot({ path: test.info().outputPath('holiday-settings.png'), fullPage: true })
  await page.getByText('Оливковая', { exact: true }).click()
  await expect(page.getByRole('radio', { name: /Оливковая/ })).toBeChecked()
  expect(await page.evaluate(() => localStorage.getItem('platform.appearance'))).toBe('olive')
  expect(writes).toEqual([])
})

test('dark surfaces stay readable across widgets and themes fit the mobile settings', async ({
  page,
}) => {
  await login(page)
  const errors: string[] = []
  page.on('pageerror', (e) => errors.push(e.message))
  await page.goto('/profile/appearance')
  await page.getByText('Слива', { exact: true }).click()
  await expect(page.getByText('Раздел не найден.', { exact: true })).toHaveCount(0)
  await expect
    .poll(() =>
      page
        .locator('.notification-toggle')
        .evaluate((el) => getComputedStyle(el, '::before').backgroundColor),
    )
    .toBe('rgb(34, 34, 38)')

  await page.screenshot({ path: test.info().outputPath('dark-settings.png'), fullPage: true })
  const routes = [
    '/projects',
    '/vps/vps_lectify',
    '/operations',
    '/data',
    '/documentation',
    '/configurations',
    '/profile',
    '/traffic',
    '/deployments',
  ]
  for (const path of routes) {
    await page.goto(path)
    await expect(page.locator('main')).toBeVisible()
    await expect(page.getByText('Не удалось отобразить страницу', { exact: true })).toHaveCount(0)
    await expect(page.locator('.g-root')).toHaveClass(/g-root_theme_dark/)
    const colours = await page.locator('main').evaluate((el) => ({
      bg: getComputedStyle(document.querySelector('.orange-main')!).backgroundColor,
      fg: getComputedStyle(el).color,
      cards: [...el.querySelectorAll('.panel,.g-card')].map(
        (e) => getComputedStyle(e).backgroundColor,
      ),
    }))
    expect(colours.bg).toBe('rgb(25, 25, 29)')
    expect(colours.fg).toBe('rgb(238, 234, 240)')
    expect(colours.cards).not.toContain('rgb(255, 255, 255)')
    if (['/projects', '/vps/vps_lectify'].includes(path))
      await page.screenshot({
        path: test.info().outputPath(path.replaceAll('/', '-') + '-dark.png'),
        fullPage: true,
      })
  }
  await page.goto('/profile/appearance')
  await page.setViewportSize({ width: 390, height: 844 })
  await expect
    .poll(() => page.locator('main').evaluate((el) => el.clientWidth))
    .toBeGreaterThan(340)
  await expect
    .poll(() => page.evaluate(() => document.documentElement.scrollWidth <= innerWidth))
    .toBeTruthy()
  await page.screenshot({
    path: test.info().outputPath('dark-settings-mobile.png'),
    fullPage: true,
  })
  await page.getByText('Оливковая', { exact: true }).click()
  await expect(page.locator('.g-root')).toHaveClass(/g-root_theme_light/)
  await page.screenshot({
    path: test.info().outputPath('olive-settings-mobile.png'),
    fullPage: true,
  })
  expect(errors).toEqual([])
})

test('invalid saved themes fall back to olive and changes from another tab are applied', async ({
  page,
}) => {
  await login(page)
  await page.addInitScript(() => localStorage.setItem('platform.appearance', 'invalid'))
  await page.goto('/profile/appearance')
  await expect(page.getByRole('radio', { name: /Оливковая/ })).toBeChecked()
  await page.evaluate(() =>
    window.dispatchEvent(
      new StorageEvent('storage', { key: 'platform.appearance', newValue: 'plum' }),
    ),
  )
  await expect(page.getByRole('radio', { name: /Слива/ })).toBeChecked()
})

test('changing themes preserves a SQL draft and keeps the editor overlay readable', async ({
  page,
}) => {
  await login(page)
  const resources = await (await page.request.get('/api/v1/data-resources')).json()
  const pg = resources.find(
    (item: any) => item.kind === 'postgresql-database' && item.status !== 'archived',
  )
  expect(pg).toBeTruthy()
  await page.goto('/data/' + pg.clusterId + '/resources/' + pg.id + '/sql')
  const editor = page.locator('.postgres-sql-input textarea')
  await editor.fill('SELECT id, name FROM public.items LIMIT 20;')
  const change = async (theme: string) =>
    page.evaluate(
      (value) =>
        window.dispatchEvent(
          new StorageEvent('storage', { key: 'platform.appearance', newValue: value }),
        ),
      theme,
    )
  await change('plum')
  await expect(page.locator('.g-root')).toHaveClass(/g-root_theme_dark/)
  await expect(editor).toHaveValue('SELECT id, name FROM public.items LIMIT 20;')
  await expect(editor).toHaveCSS('color', 'rgba(0, 0, 0, 0)')
  await expect(page.locator('.postgres-sql-input')).toHaveCSS('background-color', 'rgb(40, 40, 45)')
  await page.screenshot({ path: test.info().outputPath('sql-dark.png'), fullPage: true })
  await change('holiday')
  await expect(editor).toHaveValue('SELECT id, name FROM public.items LIMIT 20;')
})
