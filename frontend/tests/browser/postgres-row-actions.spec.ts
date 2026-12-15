import { test, expect, type Page } from '@playwright/test'
let cookies: Awaited<ReturnType<ReturnType<Page['context']>['cookies']>> | undefined

async function openTable(page: Page) {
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
  const resources = await (await page.request.get('/api/v1/data-resources')).json()
  const pg = resources.find((r: any) => r.kind === 'postgresql-database' && r.status !== 'archived')
  await page.goto(`/data/${pg.clusterId}/resources/${pg.id}`)
  await page.locator('.postgres-table-list a').first().click()
  await expect(page.locator('.postgres-grid tbody tr').first()).toBeVisible()
  return pg
}
test('row has an explicit view action, pencil fields and delete without entering edit mode', async ({
  page,
}) => {
  const pg = await openTable(page)
  await page.getByRole('button', { name: 'Открыть строку 1', exact: true }).click()
  const dialog = page.getByRole('dialog', { name: 'Запись 1', exact: true })
  await expect(dialog).toBeVisible()
  await expect(dialog.locator('textarea')).toHaveCount(0)
  await expect(dialog.getByRole('button', { name: 'Удалить', exact: true })).toBeVisible()
  await dialog.getByRole('button', { name: 'Изменить строку', exact: true }).click()
  await expect(dialog.getByRole('textbox', { name: 'name', exact: true })).toBeVisible()
  await page.screenshot({
    path: test.info().outputPath('postgres-row-fields.png'),
    fullPage: true,
    animations: 'disabled',
  })
  await dialog.getByRole('textbox', { name: 'name', exact: true }).fill('not submitted')
  await dialog.getByRole('button', { name: 'Отмена', exact: true }).click()
  let writes = 0
  await page.route('**/api/v1/data-resources/' + pg.id + '/row-mutations', (route) => {
    writes++
    const request = route.request().postDataJSON()
    expect(request.schema).toBe('public')
    expect(request.table).toBe('items')
    expect(request.changes[0].operation).toBe('delete')
    expect(request.changes[0].key).toEqual({ id: '1' })
    expect(request.changes[0].expected.name).not.toBe('not submitted')
    return route.fulfill({
      status: 503,
      json: { error: { code: 'SOURCE_UNAVAILABLE', message: 'Test delete failure' } },
    })
  })
  await dialog.getByRole('button', { name: 'Удалить', exact: true }).click()
  const confirmation = page.getByRole('dialog', { name: 'Подтверждение', exact: true })
  await confirmation.getByRole('button', { name: 'Отмена', exact: true }).click()
  expect(writes).toBe(0)
  await dialog.getByRole('button', { name: 'Удалить', exact: true }).click()
  await confirmation.getByRole('button', { name: 'Подтвердить', exact: true }).click()
  await expect.poll(() => writes).toBe(1)
  await expect(dialog).toBeVisible()
  await expect(dialog.getByRole('button', { name: 'Удалить', exact: true })).toBeEnabled()
})
test('a table without primary key stays viewable and explains why mutations are unavailable', async ({
  page,
}) => {
  await page.route('**/api/v1/data-access-jobs/*/result?*', async (route) => {
    const response = await route.fetch()
    const data = await response.json()
    await route.fulfill({ response, json: { ...data, editable: false, primaryKey: [] } })
  })
  await openTable(page)
  await page.locator('.postgres-grid tbody tr').first().click()
  const dialog = page.getByRole('dialog', { name: 'Запись 1', exact: true })
  await expect(dialog.getByRole('note')).toContainText('первичным ключом')
  await expect(dialog.getByRole('button', { name: 'Изменить строку', exact: true })).toHaveCount(0)
  await expect(dialog.getByRole('button', { name: 'Удалить', exact: true })).toHaveCount(0)
})
