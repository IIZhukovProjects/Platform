import { test, expect, type Page, type Locator } from '@playwright/test'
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
async function dropOnFolder(page: Page, menu: Locator, pageName: string, folderName: string) {
  const source = menu.getByRole('button', { name: 'Переместить ' + pageName, exact: true })
  await source.scrollIntoViewIfNeeded()
  const target = menu.getByRole('button', { name: folderName, exact: true })
  const row = (await source.locator('..').boundingBox())!
  const a = (await source.boundingBox())!,
    b = (await target.boundingBox())!
  await page.mouse.move(a.x + a.width / 2, a.y + a.height / 2)
  await page.mouse.down()
  await page.mouse.move(a.x + a.width / 2, a.y + a.height / 2 + 8, { steps: 4 })
  await expect(page.locator('.menu-tree-row.is-dragging')).toBeVisible()
  // UIKit DND combines when the dragged row's leading edge overlaps the folder center.
  const pointerOffset = a.y + a.height / 2 - row.y
  await page.mouse.move(a.x + a.width / 2, b.y + b.height / 2 + pointerOffset, { steps: 20 })
  await expect(menu.locator('.menu-tree-row.is-folder-target')).toBeVisible()
  await page.mouse.up()
  await expect(menu.locator('.menu-tree-row.is-dragging')).toHaveCount(0)
  await expect(source.locator('..')).toHaveClass(/is-child/)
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
  const menu = panel.locator('.menu-tree-editor')
  await expect(menu).toBeVisible()
  await expect(page.locator('.orange-shell .menu-tree-editor')).toHaveCount(0)
  await menu.getByRole('button', { name: 'Новая папка', exact: true }).click()
  const name = menu.getByRole('textbox', { name: 'Название папки' })
  await expect(name).toBeFocused()
  await name.fill('Инфраструктура')
  await name.press('Enter')
  // Move the new folder to the first root slot, then drop pages onto its header.
  const folderGrip = menu.getByRole('button', { name: 'Переместить Инфраструктура', exact: true })
  await folderGrip.focus()
  await page.keyboard.press('Space')
  for (let i = 0; i < 13; i++) await page.keyboard.press('ArrowUp')
  await page.keyboard.press('Space')
  await expect(menu.locator('.menu-tree-row').first()).toHaveAttribute('data-menu-id', /^folder:/)
  await dropOnFolder(page, menu, 'Серверы', 'Инфраструктура')
  await dropOnFolder(page, menu, 'Данные', 'Инфраструктура')
  await expect(menu.getByRole('combobox')).toHaveCount(0)
  await expect(menu.locator('.sidebar-folder-editor')).toHaveCount(0)
  await menu.getByRole('button', { name: 'Инфраструктура', exact: true }).dblclick()
  const rename = menu.getByRole('textbox', { name: 'Имя папки' })
  await expect(rename).toBeFocused()
  await rename.fill('Черновик')
  await rename.press('Escape')
  await expect(panel).toBeVisible()
  await expect(rename).toHaveCount(0)
  await expect(menu.getByRole('button', { name: 'Инфраструктура', exact: true })).toBeFocused()
  await menu.getByRole('button', { name: 'Инфраструктура', exact: true }).dblclick()
  await rename.fill('Инфраструктура и данные')
  await rename.press('Enter')
  await expect(
    menu.getByRole('button', { name: 'Инфраструктура и данные', exact: true }),
  ).toBeFocused()
  await page.screenshot({ path: test.info().outputPath('menu-editor.png'), fullPage: true })
  await panel.getByRole('button', { name: 'Сохранить', exact: true }).click()
  await expect(panel.getByText('Изменения сохранены', { exact: true })).toBeVisible()
  await panel.getByRole('button', { name: 'Закрыть настройки', exact: true }).click()
  await expect(panel).toHaveCount(0)
  const folderButton = page
    .locator('.orange-shell')
    .getByRole('button', { name: 'Инфраструктура и данные', exact: true })
  const settingsButton = page
    .locator('.orange-footer')
    .getByRole('button', { name: 'Настройки', exact: true })
  await settingsButton.focus()
  await folderButton.hover()
  const folder = page.getByRole('dialog', { name: 'Инфраструктура и данные', exact: true })
  await expect(folder.getByRole('link', { name: 'Серверы', exact: true })).toBeVisible()
  await expect(settingsButton).toBeFocused()
  const buttonBox = (await folderButton.boundingBox())!,
    popupBox = (await folder.boundingBox())!
  expect(popupBox.x - buttonBox.x - buttonBox.width).toBeGreaterThanOrEqual(7)
  const asideBox = (await page.locator('.orange-shell [data-gn-aside-panel]').boundingBox())!
  expect(popupBox.x - asideBox.x - asideBox.width).toBeGreaterThanOrEqual(7)
  await folder.getByRole('link', { name: 'Данные', exact: true }).hover()
  await expect(folder).toBeVisible()
  await page.mouse.move(1200, 40)
  await expect(folder).toHaveCount(0)
  // Keyboard focus inside the hovered block keeps it open after pointer leave.
  await folderButton.hover()
  await expect(folder).toBeVisible()
  await folder.getByRole('link', { name: 'Данные', exact: true }).focus()
  await page.mouse.move(1200, 40)
  await expect(folder.getByRole('link', { name: 'Данные', exact: true })).toBeFocused()
  await page.keyboard.press('Escape')
  await expect(folder).toHaveCount(0)
  await expect(folderButton).toBeFocused()
  await folderButton.press('ArrowRight')
  await expect(folder.getByRole('link', { name: 'Серверы', exact: true })).toBeFocused()
  await expect(page.locator('.g-popup.sidebar-folder-popup')).toHaveCSS('opacity', '1')
  await page.screenshot({
    path: test.info().outputPath('folder-flyout.png'),
    fullPage: true,
    animations: 'disabled',
  })
  await folder.getByRole('link', { name: 'Серверы', exact: true }).click()
  await expect(page).toHaveURL(/\/vps$/)
  await page.reload()
  await page
    .locator('.orange-shell')
    .getByRole('button', { name: 'Инфраструктура и данные', exact: true })
    .click()
  await expect(
    page
      .getByRole('dialog', { name: 'Инфраструктура и данные' })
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
  await expect
    .poll(() =>
      area.evaluate((e) => getComputedStyle(e).getPropertyValue('--scroll-edge-color').trim()),
    )
    .not.toBe('')
  const fade = await area.evaluate((e) => ({
    actual: getComputedStyle(e).getPropertyValue('--scroll-edge-color').trim(),
    accent: getComputedStyle(e).getPropertyValue('--accent-selection-hover').trim(),
  }))
  expect(fade.actual).toBe(fade.accent)
  await area.locator('.scroll-area-viewport').evaluate((e) => {
    e.scrollTop = e.scrollHeight
  })
  await expect(area).toHaveAttribute('data-scroll-bottom', 'false')
  await expect(area).toHaveAttribute('data-scroll-top', 'true')
  await page.setViewportSize({ width: 1440, height: 2000 })
  await expect(area).toHaveAttribute('data-scroll-bottom', 'false')
  await expect(area).toHaveAttribute('data-scroll-top', 'false')
})

test('only folder creation is available and right-click does not open an app menu', async ({
  page,
}) => {
  await login(page)
  await page.goto('/projects')
  const panel = await settings(page, true)
  const tree = panel.locator('.menu-tree-editor')
  await expect(tree.locator('.menu-tree-toolbar button')).toHaveCount(1)
  const prevented = await tree.evaluate((e) => {
    const event = new MouseEvent('contextmenu', { bubbles: true, cancelable: true })
    e.dispatchEvent(event)
    return event.defaultPrevented
  })
  expect(prevented).toBe(false)
  await expect(page.getByRole('menu', { name: 'Действия с меню' })).toHaveCount(0)
  await tree.getByRole('button', { name: 'Новая папка', exact: true }).click()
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
  const menu = panel.locator('.menu-tree-editor')
  const handle = menu.getByRole('button', { name: 'Переместить Обзор', exact: true })
  const target = menu.getByRole('button', { name: 'Переместить Проекты', exact: true })
  const a = (await handle.boundingBox())!,
    b = (await target.boundingBox())!
  await page.mouse.move(a.x + a.width / 2, a.y + a.height / 2)
  await page.mouse.down()
  await page.mouse.move(a.x + a.width / 2, a.y + a.height / 2 + 8, { steps: 4 })
  await expect(page.locator('.menu-tree-row.is-dragging')).toBeVisible()
  await page.mouse.move(b.x + b.width / 2, b.y + b.height + 5, { steps: 12 })
  await page.mouse.up()
  await expect(menu.locator('.menu-tree-row .menu-tree-title').first()).toHaveText('Проекты')
  await handle.focus()
  await page.keyboard.press('Space')
  await page.keyboard.press('Escape')
  await expect(page.locator('.menu-tree-row.is-dragging')).toHaveCount(0)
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
  await expect(panel.locator('.menu-tree-editor')).toBeVisible()
  await expect
    .poll(() => panel.evaluate((e) => Math.abs(e.getBoundingClientRect().x)))
    .toBeLessThan(1)
  await expect.poll(() => panel.evaluate((e) => e.scrollWidth <= e.clientWidth)).toBeTruthy()
  await page.screenshot({ path: test.info().outputPath('mobile-editor.png'), fullPage: true })
})
