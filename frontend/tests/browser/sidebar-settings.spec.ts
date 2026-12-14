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
async function settings(page: Page, menu = false) {
  await page
    .locator('.orange-footer')
    .getByRole('button', { name: 'Настройки', exact: true })
    .click()
  const panel = page.getByRole('dialog', { name: 'Настройки', exact: true })
  await expect(panel).toBeVisible()
  if (menu) await panel.getByRole('button', { name: 'Настройки меню', exact: true }).click()
  return panel
}
test('settings slide below the live primary sidebar and navigation closes them', async ({
  page,
}) => {
  await login(page)
  await page.goto('/projects')
  const panel = await settings(page)
  const sidebar = page.locator('.orange-shell [data-gn-aside-panel]')
  const edge = (await sidebar.boundingBox())!.x + (await sidebar.boundingBox())!.width
  await expect
    .poll(() => page.locator('.settings-drawer').evaluate((e) => e.getBoundingClientRect().x))
    .toBeCloseTo(edge, 0)
  await expect(page.locator('.settings-drawer')).toHaveCSS('overflow', 'hidden')
  await expect.poll(() => panel.evaluate((e) => e.getBoundingClientRect().x)).toBeCloseTo(edge, 0)
  expect(await sidebar.getAttribute('inert')).toBeNull()
  await page.screenshot({ path: test.info().outputPath('layered-settings.png'), fullPage: true })
  await sidebar.getByRole('link', { name: 'Операции', exact: true }).click()
  await expect(page).toHaveURL(/\/operations$/)
  await expect(panel).toHaveCount(0)
})

test('menu editor is in settings, creates folders inline and saves their flyouts', async ({
  page,
}) => {
  await login(page)
  await page.goto('/projects')
  const panel = await settings(page, true)
  await expect(panel.getByRole('button', { name: 'Редактировать сайдбар' })).toHaveCount(0)
  const menu = panel.locator('.sidebar-menu.is-editing')
  await expect(menu).toBeVisible()
  await expect(page.locator('.orange-shell .sidebar-menu.is-editing')).toHaveCount(0)
  await menu.getByRole('button', { name: 'Новая папка', exact: true }).click()
  const name = menu.getByRole('textbox', { name: 'Название папки' })
  await expect(name).toBeFocused()
  await name.fill('Инфраструктура')
  await name.press('Enter')
  await menu
    .getByRole('combobox', { name: 'Переместить Серверы', exact: true })
    .selectOption({ label: 'Инфраструктура' })
  await menu
    .getByRole('combobox', { name: 'Переместить Данные', exact: true })
    .selectOption({ label: 'Инфраструктура' })
  await menu
    .getByRole('button', { name: 'Переименовать папку Инфраструктура', exact: true })
    .click()
  const rename = menu.getByRole('textbox', { name: 'Новое имя папки' })
  await rename.fill('Черновик')
  await rename.press('Escape')
  await expect(panel).toBeVisible()
  await expect(rename).toHaveCount(0)
  await expect(
    menu.getByRole('button', { name: 'Переименовать папку Инфраструктура', exact: true }),
  ).toBeFocused()
  await page.screenshot({ path: test.info().outputPath('menu-editor.png'), fullPage: true })
  await panel.getByRole('button', { name: 'Сохранить', exact: true }).click()
  await expect(panel.getByText('Изменения сохранены', { exact: true })).toBeVisible()
  await panel.getByRole('button', { name: 'Закрыть настройки', exact: true }).click()
  await expect(panel).toHaveCount(0)
  await page
    .locator('.orange-shell')
    .getByRole('button', { name: 'Инфраструктура', exact: true })
    .click()
  const folder = page.getByRole('dialog', { name: 'Инфраструктура', exact: true })
  await expect(folder.getByRole('link', { name: 'Серверы', exact: true })).toBeVisible()
  await folder.getByRole('link', { name: 'Серверы', exact: true }).click()
  await expect(page).toHaveURL(/\/vps$/)
  await page.reload()
  await page
    .locator('.orange-shell')
    .getByRole('button', { name: 'Инфраструктура', exact: true })
    .click()
  await expect(
    page
      .getByRole('dialog', { name: 'Инфраструктура' })
      .getByRole('link', { name: 'Данные', exact: true }),
  ).toBeVisible()
})

test('scroll gradients reflect overflow and clear after resizing', async ({ page }) => {
  await login(page)
  await page.setViewportSize({ width: 1306, height: 619 })
  await page.goto('/projects')
  const area = page.locator('.shell-navigation-scroll')
  await expect(area).toHaveAttribute('data-scroll-bottom', 'true')
  await expect(area).toHaveAttribute('data-scroll-top', 'false')
  await area.locator('.scroll-area-viewport').evaluate((e) => {
    e.scrollTop = e.scrollHeight
  })
  await expect(area).toHaveAttribute('data-scroll-bottom', 'false')
  await expect(area).toHaveAttribute('data-scroll-top', 'true')
  await page.setViewportSize({ width: 1440, height: 2000 })
  await expect(area).toHaveAttribute('data-scroll-bottom', 'false')
  await expect(area).toHaveAttribute('data-scroll-top', 'false')
})

test('context menu adds folders and Escape cancels an inline name without closing settings', async ({
  page,
}) => {
  await login(page)
  await page.goto('/projects')
  const panel = await settings(page, true)
  const tree = panel.locator('.sidebar-menu.is-editing')
  await tree.click({ button: 'right', position: { x: 4, y: 65 } })
  const context = page.getByRole('menu', { name: 'Действия с меню' })
  await expect(context).toBeVisible()
  await context.getByRole('menuitem', { name: 'Новая папка', exact: true }).click()
  const name = tree.getByRole('textbox', { name: 'Название папки' })
  await expect(name).toBeFocused()
  await name.fill('Не сохранять')
  await name.press('Escape')
  await expect(name).toHaveCount(0)
  await expect(panel).toBeVisible()
  await expect(tree.getByText('Не сохранять', { exact: true })).toHaveCount(0)
})

test('editor drag works with mouse and Escape cancels keyboard drag before the panel', async ({
  page,
}) => {
  await login(page)
  await page.goto('/projects')
  const panel = await settings(page, true)
  const menu = panel.locator('.sidebar-menu.is-editing')
  const handle = menu.getByRole('button', { name: 'Переместить Обзор', exact: true })
  const target = menu.getByRole('button', { name: 'Переместить Проекты', exact: true })
  const a = (await handle.boundingBox())!,
    b = (await target.boundingBox())!
  await page.mouse.move(a.x + a.width / 2, a.y + a.height / 2)
  await page.mouse.down()
  await page.mouse.move(a.x + a.width / 2, a.y + a.height / 2 + 8, { steps: 4 })
  await expect(page.locator('.sidebar-edit-row.is-dragging')).toBeVisible()
  await page.mouse.move(b.x + b.width / 2, b.y + b.height / 2 + 12, { steps: 12 })
  await page.mouse.up()
  await expect(
    menu.locator('[aria-label="Порядок основного меню"] .sidebar-edit-label').first(),
  ).toHaveText('Проекты')
  await handle.focus()
  await page.keyboard.press('Space')
  await page.keyboard.press('Escape')
  await expect(page.locator('.sidebar-edit-row.is-dragging')).toHaveCount(0)
  await expect(panel).toBeVisible()
})

test('mobile editor remains in settings and theme changes preserve SQL drafts', async ({
  page,
}) => {
  await login(page)
  const resources = await (await page.request.get('/api/v1/data-resources')).json()
  const pg = resources.find((x: any) => x.kind === 'postgresql-database' && x.status !== 'archived')
  await page.goto('/data/' + pg.clusterId + '/resources/' + pg.id + '/sql')
  const editor = page.locator('.postgres-sql-input textarea')
  await editor.fill('SELECT id FROM draft;')
  const panel = await settings(page)
  await panel.getByText('Слива', { exact: true }).click()
  await panel.getByRole('button', { name: 'Закрыть настройки' }).click()
  await expect(editor).toHaveValue('SELECT id FROM draft;')
  await page.setViewportSize({ width: 390, height: 844 })
  await page.getByRole('button', { name: 'Открыть меню', exact: true }).click()
  await page
    .getByRole('dialog', { name: 'PLATFORM', exact: true })
    .getByRole('button', { name: 'Настройки', exact: true })
    .click()
  await panel.getByRole('button', { name: 'Настройки меню', exact: true }).click()
  await expect(panel.locator('.sidebar-menu.is-editing')).toBeVisible()
  await expect
    .poll(() => panel.evaluate((e) => Math.abs(e.getBoundingClientRect().x)))
    .toBeLessThan(1)
  await expect.poll(() => panel.evaluate((e) => e.scrollWidth <= e.clientWidth)).toBeTruthy()
  await page.screenshot({ path: test.info().outputPath('mobile-editor.png'), fullPage: true })
})
