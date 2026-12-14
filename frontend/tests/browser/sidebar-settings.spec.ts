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
async function edit(page: Page) {
  await page.getByRole('button', { name: 'Настройки', exact: true }).click()
  const drawer = page.getByRole('dialog', { name: 'Настройки', exact: true })
  await drawer.getByRole('button', { name: 'Настройки меню', exact: true }).click()
  await drawer.getByRole('button', { name: 'Редактировать сайдбар' }).click()
  await expect(drawer).toHaveCount(0)
  await expect(page.locator('.sidebar-menu.is-editing')).toBeVisible()
}
test('settings open over the current page and retain a SQL draft and focus', async ({ page }) => {
  await login(page)
  const resources = await (await page.request.get('/api/v1/data-resources')).json()
  const pg = resources.find((x: any) => x.kind === 'postgresql-database' && x.status !== 'archived')
  await page.goto('/data/' + pg.clusterId + '/resources/' + pg.id + '/sql')
  const editor = page.locator('.postgres-sql-input textarea')
  await editor.fill('SELECT id FROM draft;')
  const url = page.url()
  const trigger = page.getByRole('button', { name: 'Настройки', exact: true })
  await trigger.click()
  const settings = page.getByRole('dialog', { name: 'Настройки', exact: true })
  await expect(settings).toBeVisible()
  await expect(settings.getByRole('radio')).toHaveCount(3)
  expect(page.url()).toBe(url)
  await settings.getByText('Слива', { exact: true }).click()
  await page.screenshot({ path: test.info().outputPath('settings-dark.png'), fullPage: true })
  await page.keyboard.press('Escape')
  await expect(settings).toHaveCount(0)
  await expect(trigger).toBeFocused()
  await expect(editor).toHaveValue('SELECT id FROM draft;')
  await trigger.click()
  await page.setViewportSize({ width: 390, height: 844 })
  await expect
    .poll(() => settings.evaluate((e) => e.getBoundingClientRect().width))
    .toBeLessThanOrEqual(390)
  await expect.poll(() => settings.evaluate((e) => e.scrollWidth <= e.clientWidth)).toBeTruthy()
  await expect
    .poll(() => settings.evaluate((e) => Math.abs(e.getBoundingClientRect().x)))
    .toBeLessThan(1)
  await page.screenshot({ path: test.info().outputPath('settings-mobile.png'), fullPage: true })
  await settings.getByRole('button', { name: 'Закрыть настройки' }).click()
  await expect(settings).toHaveCount(0)
})

test('folders are created in the sidebar, keep saved pages and open beside the menu', async ({
  page,
}) => {
  await login(page)
  await page.goto('/projects')
  await edit(page)
  const menu = page.locator('.sidebar-menu.is-editing')
  const overview = menu.getByRole('button', { name: 'Переместить Обзор', exact: true })
  await overview.focus()
  await page.keyboard.press('Space')
  await page.keyboard.press('ArrowDown')
  await page.keyboard.press('Space')
  await menu.getByRole('button', { name: 'Создать папку', exact: true }).click()
  await menu.getByRole('textbox', { name: 'Название папки' }).fill('Инфраструктура')
  await menu
    .locator('.sidebar-folder-form')
    .getByRole('button', { name: 'Создать', exact: true })
    .click()
  await menu
    .getByRole('combobox', { name: 'Переместить Серверы', exact: true })
    .selectOption({ label: 'Инфраструктура' })
  await menu
    .getByRole('combobox', { name: 'Переместить Данные', exact: true })
    .selectOption({ label: 'Инфраструктура' })
  await page.screenshot({ path: test.info().outputPath('sidebar-edit.png'), fullPage: true })
  await page.getByRole('button', { name: 'Сохранить', exact: true }).click()
  await page.getByRole('button', { name: 'Инфраструктура', exact: true }).click()
  const folder = page.getByRole('dialog', { name: 'Инфраструктура', exact: true })
  await expect(folder.getByRole('link', { name: 'Серверы', exact: true })).toBeVisible()
  await page.screenshot({ path: test.info().outputPath('folder-flyout.png'), fullPage: true })
  await folder.getByRole('link', { name: 'Серверы', exact: true }).click()
  await expect(page).toHaveURL(/\/vps$/)
  await page.reload()
  await page.getByRole('button', { name: 'Инфраструктура', exact: true }).click()
  await expect(
    page
      .getByRole('dialog', { name: 'Инфраструктура' })
      .getByRole('link', { name: 'Данные', exact: true }),
  ).toBeVisible()
  await page.keyboard.press('Escape')
  await edit(page)
  await page
    .locator('.sidebar-menu.is-editing')
    .getByRole('button', { name: 'Удалить папку Инфраструктура', exact: true })
    .click()
  await page.getByRole('button', { name: 'Сохранить', exact: true }).click()
  await expect(page.getByRole('button', { name: 'Инфраструктура', exact: true })).toHaveCount(0)
  await expect(
    page.locator('.sidebar-menu').getByRole('link', { name: 'Серверы', exact: true }),
  ).toBeVisible()
})

test('winter theme uses cranberry accents and real decorative trees, presents and lights', async ({
  page,
}) => {
  await login(page)
  await page.goto('/projects')
  await page.getByRole('button', { name: 'Настройки', exact: true }).click()
  const settings = page.getByRole('dialog', { name: 'Настройки', exact: true })
  await settings.getByText('Новый год', { exact: true }).click()
  await settings.getByRole('button', { name: 'Закрыть настройки' }).click()
  await expect(settings).toHaveCount(0)
  await expect(page.locator('.winter-decor')).toBeVisible()
  await expect(page.locator('.winter-forest')).toBeVisible()
  await expect(page.locator('.winter-garland')).toBeVisible()
  await expect(page.locator('.winter-decor')).toHaveCSS('pointer-events', 'none')
  expect(await page.locator('html').getAttribute('data-theme-decoration')).toBe('winter')
  await page.screenshot({ path: test.info().outputPath('winter-projects.png'), fullPage: true })
  await page.getByRole('button', { name: 'Настройки', exact: true }).click()
  await settings.getByText('Оливковая', { exact: true }).click()
  await settings.getByRole('button', { name: 'Закрыть настройки' }).click()
  await expect(settings).toHaveCount(0)
  await expect(page.locator('.winter-decor')).toHaveCount(0)
})

test('mobile menu editing is visible and cancelled folders do not persist', async ({ page }) => {
  await login(page)
  await page.setViewportSize({ width: 390, height: 844 })
  await page.goto('/projects')
  await page.getByRole('button', { name: 'Открыть меню', exact: true }).click()
  const navigation = page.getByRole('dialog', { name: 'PLATFORM', exact: true })
  await navigation.getByRole('button', { name: 'Настройки', exact: true }).click()
  const settings = page.getByRole('dialog', { name: 'Настройки', exact: true })
  await settings.getByRole('button', { name: 'Настройки меню', exact: true }).click()
  await settings.getByRole('button', { name: 'Редактировать сайдбар' }).click()
  const editor = page.getByRole('dialog', { name: 'Редактирование меню', exact: true })
  await expect(editor).toBeVisible()
  await expect(editor.locator('.sidebar-menu.is-editing')).toBeVisible()
  await editor.getByRole('button', { name: 'Создать папку', exact: true }).click()
  await editor.getByRole('textbox', { name: 'Название папки' }).fill('Черновик')
  await editor
    .locator('.sidebar-folder-form')
    .getByRole('button', { name: 'Создать', exact: true })
    .click()
  await editor.getByRole('button', { name: 'Отмена', exact: true }).click()
  await page.getByRole('button', { name: 'Открыть меню', exact: true }).click()
  await expect(page.getByRole('button', { name: 'Черновик', exact: true })).toHaveCount(0)
  await expect(navigation.getByRole('link', { name: 'Проекты', exact: true })).toBeVisible()
})

test('sidebar accepts pointer ordering and preserves the page when editing is cancelled', async ({
  page,
}) => {
  await login(page)
  await page.goto('/projects')
  await edit(page)
  const menu = page.locator('.sidebar-menu.is-editing')
  const handle = menu.getByRole('button', { name: 'Переместить Обзор', exact: true })
  const target = menu.getByRole('button', { name: 'Переместить Проекты', exact: true })
  await handle.scrollIntoViewIfNeeded()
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
  await page.getByRole('button', { name: 'Отмена', exact: true }).click()
  await expect(page).toHaveURL(/\/projects$/)
  await expect(page.locator('.sidebar-menu .sidebar-link').first()).toHaveAttribute('href', '/')
})

test('folder ordering keeps hidden entries when visible pages are reordered', async ({ page }) => {
  await login(page)
  const bootstrap = await (await page.request.get('/api/v1/bootstrap')).json()
  const user = String(bootstrap.user.id ?? bootstrap.user.login)
  await page.addInitScript(
    ({ user }) => {
      localStorage.setItem(
        'platform.navigation.v1',
        JSON.stringify({
          [user]: {
            order: ['folder:infra'],
            hidden: ['/secrets'],
            folders: [
              { id: 'folder:infra', name: 'Инфраструктура', items: ['/secrets', '/vps', '/data'] },
            ],
          },
        }),
      )
    },
    { user },
  )
  await page.goto('/projects')
  await edit(page)
  const menu = page.locator('.sidebar-menu.is-editing')
  const handle = menu.getByRole('button', { name: 'Переместить Серверы', exact: true })
  await handle.scrollIntoViewIfNeeded()
  await handle.focus()
  await page.keyboard.press('Space')
  await page.keyboard.press('ArrowDown')
  await page.keyboard.press('Space')
  await page.getByRole('button', { name: 'Сохранить', exact: true }).click()
  const saved = await page.evaluate(() =>
    JSON.parse(localStorage.getItem('platform.navigation.v1')!),
  )
  expect(saved[user].folders[0].items).toEqual(['/secrets', '/data', '/vps'])
})
