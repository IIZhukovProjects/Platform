import { expect, test } from '@playwright/test'

test('PostgreSQL SQL editor keeps native keyboard and wrapping, and scrolls wide results locally', async ({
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
  const resources: { id: string; clusterId: string; kind: string; status: string }[] = await (
    await page.request.get('/api/v1/data-resources')
  ).json()
  const pg = resources.find(
    (resource) => resource.kind === 'postgresql-database' && resource.status !== 'archived',
  )
  if (!pg) throw new Error('The standalone mock needs a PostgreSQL resource')

  const endpoint = '**/api/v1/data-resources/' + encodeURIComponent(pg.id) + '/queries'
  const job = { id: 'pgsql-editor-ui', status: 'succeeded', resultAvailable: true, error: null }
  await page.route(endpoint, (route) => route.fulfill({ status: 202, json: job }))
  await page.route('**/api/v1/data-access-jobs/pgsql-editor-ui', (route) =>
    route.fulfill({ json: job }),
  )
  const uuid = '4fc4ec0d-f0de-4e50-a150-a8bd52fc82f8'
  await page.route('**/api/v1/data-access-jobs/pgsql-editor-ui/result?**', (route) =>
    route.fulfill({
      json: {
        columns: ['project_id', 'environment', 'deployment', 'long_comment', 'owner'].map(
          (name) => ({
            name,
          }),
        ),
        rows: [[uuid, 'production', 'observability', 'Long result text '.repeat(24), 'operator']],
        truncated: false,
        nextOffset: null,
      },
    }),
  )

  await page.setViewportSize({ width: 390, height: 844 })
  await page.goto('/data/' + pg.clusterId + '/resources/' + pg.id + '/sql')
  const editor = page.getByRole('textbox', { name: 'Запрос', exact: true })
  const backdrop = page.locator('.postgres-sql-input pre')
  await expect(editor).toHaveValue('SELECT 1;')
  await expect(page.getByText('Параметры запроса', { exact: true })).toHaveCount(0)
  await expect(page.locator('[name="parameters"], [name="limit"]')).toHaveCount(0)

  const query = [
    'SELECT\t42 AS "sample id", E\'line\\n\' AS escaped, $tag$<img src=x>$tag$ AS value;',
    '/* outer /* nested */ still a comment */',
    ...Array.from({ length: 16 }, () => '-- ' + 'PostgreSQL'.repeat(12)),
    '',
  ].join('\n')
  await editor.fill(query)
  await expect(backdrop.locator('.postgres-sql-keyword').first()).toHaveText('SELECT')
  await expect(backdrop.locator('.postgres-sql-string').last()).toHaveText('$tag$<img src=x>$tag$')
  await expect(backdrop.locator('.postgres-sql-comment').first()).toHaveText(
    '/* outer /* nested */ still a comment */',
  )
  await expect(backdrop.locator('img')).toHaveCount(0)

  await editor.press('Tab')
  await expect(editor).not.toBeFocused()
  await expect(editor).toHaveValue(query)
  await editor.evaluate((input) => {
    input.scrollTop = input.scrollHeight
  })
  await expect
    .poll(() =>
      editor.evaluate((input) => {
        const mirror = input.parentElement!.querySelector('pre')!
        const source = getComputedStyle(input)
        const rendered = getComputedStyle(mirror)
        return {
          scrolls: input.scrollTop > 0 && Math.abs(input.scrollTop - mirror.scrollTop) <= 1,
          wraps: input.scrollWidth <= input.clientWidth + 1,
          metrics: ['fontSize', 'lineHeight', 'tabSize', 'paddingLeft', 'whiteSpace'].every(
            (property) =>
              source[property as keyof CSSStyleDeclaration] ===
              rendered[property as keyof CSSStyleDeclaration],
          ),
        }
      }),
    )
    .toEqual({ scrolls: true, wraps: true, metrics: true })

  const submitted = page.waitForRequest(endpoint)
  await editor.press('Control+Enter')
  expect((await submitted).postDataJSON()).toEqual({ sql: query, write: false })

  const result = page.getByRole('region', { name: 'Результат запроса', exact: true })
  await expect(result.getByText(uuid, { exact: true })).toBeVisible()
  expect(
    await result.locator('td[data-label="project_id"]').evaluate((cell) => cell.clientWidth),
  ).toBeGreaterThanOrEqual(320)
  expect(
    await result.evaluate((grid) => {
      grid.scrollLeft = grid.scrollWidth
      return grid.scrollLeft > 0 && document.documentElement.scrollWidth <= innerWidth
    }),
  ).toBe(true)
})
