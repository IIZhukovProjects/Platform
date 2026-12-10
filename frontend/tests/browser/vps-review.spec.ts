import { test, expect, type Page } from '@playwright/test'
async function login(page: Page) {
  expect((await page.request.get('/api/v1/bootstrap')).headers()['x-platform-mock']).toBe('true')
  expect(
    (
      await page.request.post('/api/v1/auth/login', {
        data: { login: 'admin', password: 'PlatformDemo2026!' },
      })
    ).ok(),
  ).toBeTruthy()
}
test('VPS live filters, usage fallback, compact toolbar and metadata editing', async ({ page }) => {
  await login(page)
  const errors: string[] = []
  page.on('pageerror', (error) => errors.push(error.message))
  // Supply an agent observation while retaining the actual mock server list/filter contract.
  await page.route('**/api/v1/vps?*', async (route) => {
    const response = await route.fetch(),
      body = await response.json()
    for (const host of Object.values(body.entities?.vps ?? {}) as any[]) {
      host.usage = { cpuRatio: 0.25, memoryUsedBytes: 1073741824, diskUsedBytes: 2147483648 }
      host.capacity = { cpuCores: 4, memoryBytes: 4294967296, diskBytes: 8589934592 }
    }
    await route.fulfill({ response, json: body })
  })
  await page.goto('/vps')
  await expect(page.getByRole('button', { name: 'Найти', exact: true })).toHaveCount(0)
  await expect(page.getByRole('columnheader', { name: 'Наблюдение', exact: true })).toHaveCount(0)
  await expect(page.getByRole('columnheader').last()).toHaveText('Статус')
  await expect(page.getByText('1 / 4 vCPU', { exact: true }).first()).toBeVisible()
  await expect(page.getByText('1 GiB / 4 GiB', { exact: true }).first()).toBeVisible()
  const table = page.locator('.vps-list-table table'),
    statusIcon = page
      .locator('.vps-list-table tbody tr')
      .first()
      .locator('td:last-child [role="img"]')
  const tableBox = (await table.boundingBox())!,
    iconBox = (await statusIcon.boundingBox())!
  expect(tableBox.x + tableBox.width - iconBox.x - iconBox.width).toBeLessThanOrEqual(24)
  expect(
    await page
      .locator('.vps-usage strong')
      .first()
      .evaluate((element) => Number(getComputedStyle(element).fontWeight)),
  ).toBeGreaterThanOrEqual(600)
  const search = page.getByRole('searchbox', { name: 'Поиск серверов', exact: true })
  const filtered = page.waitForResponse(
    (response) =>
      new URL(response.url()).pathname === '/api/v1/vps' &&
      new URL(response.url()).searchParams.get('q') === 'lectify',
  )
  await search.fill('lectify')
  await filtered
  const statusRequest = page.waitForResponse(
    (response) =>
      new URL(response.url()).pathname === '/api/v1/vps' &&
      new URL(response.url()).searchParams.get('preparationState') === 'failed',
  )
  await page.getByRole('combobox', { name: 'Состояние подготовки', exact: true }).click()
  await page.getByRole('option', { name: 'Ошибка', exact: true }).click()
  await statusRequest
  const root = '/vps/vps_lectify'
  await page.goto(root)
  await expect(page.locator('.vps-connection')).toBeVisible()
  for (const item of await page.locator('.vps-connection dd').all())
    expect((await item.boundingBox())!.width).toBeGreaterThan(150)
  await expect(
    page.getByRole('heading', { name: 'Кластеры данных на сервере', exact: true }),
  ).toBeVisible()
  const toolbar = page.getByRole('navigation', { name: 'Разделы сервера', exact: true })
  expect((await toolbar.textContent())?.trim()).toBe('')
  await expect(
    page.locator('.page-heading').getByRole('button', { name: 'Настройки сервера', exact: true }),
  ).toBeVisible()
  await page.screenshot({ path: test.info().outputPath('vps-overview.png'), fullPage: true })
  await page.goto(root + '/settings')
  const edit = page.getByRole('button', { name: 'Редактировать параметры', exact: true })
  await expect(edit).toBeVisible()
  await expect(page.getByRole('textbox', { name: 'Метки (JSON)', exact: true })).toHaveCount(0)
  await edit.click()
  const labels = page.getByRole('textbox', { name: 'Метки (JSON)', exact: true })
  const original = await labels.inputValue()
  await labels.fill('{bad')
  await expect(labels).toHaveAttribute('aria-invalid', 'true')
  await page.getByRole('button', { name: 'Отменить изменения', exact: true }).click()
  await edit.click()
  await labels.fill(JSON.stringify({ ui: 'review', ...JSON.parse(original) }, null, 2))
  expect(
    await labels.evaluate((element) => element.scrollHeight <= element.clientHeight + 1),
  ).toBeTruthy()
  await page.screenshot({ path: test.info().outputPath('vps-json-editor.png'), fullPage: true })
  const request = page.waitForRequest(
    (request) => request.method() === 'PATCH' && request.url().endsWith(root),
  )
  await page.getByRole('button', { name: 'Сохранить параметры', exact: true }).click()
  expect((await request).headers()['if-match']).toBeTruthy()
  await expect(edit).toBeVisible()
  await expect(page.getByText('ui: review', { exact: true })).toBeVisible()
  await edit.click()
  await labels.fill(original)
  await page.getByRole('button', { name: 'Сохранить параметры', exact: true }).click()
  await expect(edit).toBeVisible()
  await page.screenshot({ path: test.info().outputPath('vps-settings.png'), fullPage: true })
  await page.setViewportSize({ width: 390, height: 844 })
  await expect
    .poll(() => page.evaluate(() => document.documentElement.scrollWidth <= innerWidth))
    .toBeTruthy()
  await page.goto(root + '/configuration')
  await expect(page.getByRole('button', { name: 'Редактировать', exact: true })).toBeVisible()
  expect(
    (await page.getByRole('button', { name: 'Редактировать', exact: true }).textContent())?.trim(),
  ).toBe('')
  await page.screenshot({ path: test.info().outputPath('vps-configuration.png'), fullPage: true })
  expect(errors).toEqual([])
})
