import { test, expect, type Page } from '@playwright/test'
let cookies: Awaited<ReturnType<ReturnType<Page['context']>['cookies']>> | undefined

async function openSql(page: Page) {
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
  const resource = resources.find(
    (item: any) => item.kind === 'postgresql-database' && item.status !== 'archived',
  )
  await page.goto(
    `/data/${resource.clusterId}/resources/${resource.id}/sql?schema=public&table=items`,
  )
  return page.locator('.postgres-sql-input textarea')
}
test('SQL completes table names, aliased columns and syntax without executing requests', async ({
  page,
}) => {
  const input = await openSql(page)
  const queries: string[] = []
  page.on('request', (req) => {
    if (req.url().includes('/queries') && req.method() === 'POST') queries.push(req.url())
  })
  await input.fill('SELECT * FROM it')
  await input.press('Control+Space')
  const list = page.getByRole('listbox', { name: 'Подсказки SQL' })
  await expect(list.getByRole('option', { name: /public.items/ })).toBeVisible()
  await list.getByRole('option', { name: /public.items/ }).click()
  await expect(input).toHaveValue('SELECT * FROM public.items')
  await input.fill('SELECT i.na FROM public.items AS i')
  await input.evaluate((e: HTMLTextAreaElement) => e.setSelectionRange(11, 11))
  await input.press('Control+Space')
  await expect(list.getByRole('option', { name: /name.*Колонка/ })).toBeVisible()
  await page.screenshot({
    path: test.info().outputPath('sql-column-completion.png'),
    fullPage: true,
    animations: 'disabled',
  })
  await input.press('Tab')
  await expect(input).toHaveValue('SELECT i.name FROM public.items AS i')
  await input.fill('SELECT "nameless" FROM public.items')
  await input.evaluate((e: HTMLTextAreaElement) => e.setSelectionRange(10, 10))
  await input.press('Control+Space')
  await list.getByRole('option', { name: /name.*Колонка/ }).click()
  await expect(input).toHaveValue('SELECT name FROM public.items')
  await input.fill('sel')
  await input.press('Control+Space')
  await expect(list.getByRole('option', { name: /SELECT/ })).toBeVisible()
  await input.press('Enter')
  await expect(input).toHaveValue('SELECT')
  expect(queries).toEqual([])
  await input.fill("SELECT 'it")
  await input.press('Control+Space')
  await expect(list).toHaveCount(0)
})
test('SQL undo groups rapid typing, preserves caret and supports redo', async ({ page }) => {
  const input = await openSql(page)
  await input.fill('')
  await input.pressSequentially('SELECT id FROM items', { delay: 15 })
  await input.press('Escape')
  await input.press('Meta+z')
  await expect(input).toHaveValue('')
  await input.press('Meta+Shift+z')
  await expect(input).toHaveValue('SELECT id FROM items')
  await expect.poll(() => input.evaluate((e: HTMLTextAreaElement) => e.selectionStart)).toBe(20)
  await input.press('End')
  await input.pressSequentially(' LIMIT 5', { delay: 15 })
  await input.press('Meta+z')
  await expect(input).toHaveValue('SELECT id FROM items')
  await input.press('Meta+z')
  await expect(input).toHaveValue('')
})
