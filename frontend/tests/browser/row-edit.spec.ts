import { test, expect } from '@playwright/test'
test('PostgreSQL row opens from the row, edits fields in place and cancels without writes', async ({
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
  const resources = await (await page.request.get('/api/v1/data-resources')).json()
  const pg = resources.find((r: any) => r.kind === 'postgresql-database' && r.status !== 'archived')
  const writes: string[] = []
  page.on('request', (req) => {
    if (req.url().includes('row-mutations')) writes.push(req.url())
  })
  await page.goto(`/data/${pg.clusterId}/resources/${pg.id}`)
  await page.locator('.postgres-table-list a').first().click()
  const row = page.locator('.postgres-grid tbody tr').first()
  await expect(row).toBeVisible()
  await row.focus()
  await page.keyboard.press('Enter')
  const dialog = page.getByRole('dialog', { name: 'Запись 1', exact: true })
  await expect(dialog).toBeVisible()
  await expect(dialog.locator('.postgres-record-header')).toHaveCount(0)
  await dialog.getByRole('button', { name: 'Изменить строку', exact: true }).click()
  await expect(dialog.locator('textarea').first()).toBeVisible()
  await expect(dialog.getByRole('button', { name: 'Сохранить', exact: true })).toBeVisible()
  await dialog.getByRole('button', { name: 'Отмена', exact: true }).click()
  await expect(dialog.locator('textarea')).toHaveCount(0)
  await page.screenshot({ path: test.info().outputPath('postgres-inline-edit.png') })
  await dialog.getByRole('button', { name: 'Закрыть запись', exact: true }).click()
  await expect(dialog).toHaveCount(0)
  expect(writes).toEqual([])
  await row.click()
  await dialog.getByRole('button', { name: 'Изменить строку', exact: true }).click()
  const nameInput = dialog.locator('textarea[name="column-1"]')
  await nameInput.fill('UI draft')
  await page.route('**/row-mutations', (route) =>
    route.fulfill({
      status: 503,
      json: { error: { code: 'SOURCE_UNAVAILABLE', message: 'Test write failure' } },
    }),
  )
  const submitted = page.waitForRequest((req) => req.url().includes('row-mutations'))
  await dialog.getByRole('button', { name: 'Сохранить', exact: true }).click()
  const payload = (await submitted).postDataJSON()
  expect(payload.changes[0].operation).toBe('update')
  expect(payload.changes[0].values).toEqual({ name: 'UI draft' })
  expect(payload.changes[0].key).toBeTruthy()
  expect(payload.changes[0].expected.name).not.toBe('UI draft')
  await expect(nameInput).toHaveValue('UI draft')
  await expect(dialog.getByRole('button', { name: 'Удалить', exact: true })).toBeVisible()
})
