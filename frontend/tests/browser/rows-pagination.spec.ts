import { expect, test, type Page } from '@playwright/test'

test.setTimeout(60000)

let cookies: Awaited<ReturnType<ReturnType<Page['context']>['storageState']>> | undefined

type Read = {
  schema: string
  table: string
  limit: number
  cursor?: string | null
  after?: Record<string, string> | null
}

type Row = [tenant: string, id: string, name: string]
const rows = (start: number, count: number): Row[] =>
  Array.from({ length: count }, (_, index) => {
    const number = start + index
    return ['tenant-a', String(9007199254740991n + BigInt(number)), 'Product ' + number]
  })
const rowKey = ([tenant, id]: Row) => ({ tenant, id })
const columns = [{ name: 'tenant' }, { name: 'id' }, { name: 'name' }]
const chunkSize = 32

async function fixture(page: Page, keyless = false, legacy?: 'unsafe' | 'repeat') {
  expect((await page.request.get('/api/v1/bootstrap')).headers()['x-platform-mock']).toBe('true')
  if (cookies) {
    await page.context().addCookies(cookies.cookies)
  } else {
    expect(
      (
        await page.request.post('/api/v1/auth/login', {
          data: { login: 'admin', password: 'PlatformDemo2026!' },
        })
      ).ok(),
    ).toBeTruthy()
    cookies = await page.context().storageState()
  }

  const resources: { id: string; clusterId: string; kind: string; status: string }[] = await (
    await page.request.get('/api/v1/data-resources')
  ).json()
  const pg = resources.find(
    (resource) => resource.kind === 'postgresql-database' && resource.status !== 'archived',
  )
  if (!pg) throw new Error('The standalone mock needs a PostgreSQL resource')

  const table = keyless ? 'keyless_products' : 'products'
  const reads: Read[] = []
  const results: { id: string; offset: number; limit: number }[] = []
  const jobs = new Map<string, Read>()
  const pages = [rows(1, chunkSize), rows(chunkSize + 1, chunkSize), rows(2 * chunkSize + 1, 3)]
  let keylessBuffer: Row[] | undefined
  let secondPageReady = false
  let secondPagePolling = false

  const api = '**/api/v1/data-resources/' + encodeURIComponent(pg.id)
  await page.route(api + '/rows', async (route) => {
    const body: Read = route.request().postDataJSON()
    reads.push(body)
    const id = 'pg-pagination-rows-' + reads.length
    jobs.set(id, body)
    await route.fulfill({
      status: 202,
      json: { id, status: 'queued', error: null, resultAvailable: false },
    })
  })
  await page.route('**/api/v1/data-access-jobs/pg-pagination-rows-**', async (route) => {
    const url = new URL(route.request().url())
    const parts = url.pathname.split('/')
    const isResult = parts.at(-1) === 'result'
    const id = parts.at(isResult ? -2 : -1)!
    const job = jobs.get(id)!
    if (!isResult) {
      const queued = !keyless && id.endsWith('-2') && !secondPageReady
      if (queued) secondPagePolling = true
      await route.fulfill({
        json: {
          id,
          status: queued ? 'running' : 'succeeded',
          error: null,
          resultAvailable: !queued,
        },
      })
      return
    }

    const offset = Number(url.searchParams.get('offset') ?? 0)
    const limit = Number(url.searchParams.get('limit') ?? 200)
    results.push({ id, offset, limit })
    if (keyless) {
      // Model a native buffer slightly larger than the first result slice.
      keylessBuffer ??= rows(1, Math.min(job.limit, limit + 2))
      const slice = keylessBuffer.slice(offset, offset + limit)
      const nextOffset = offset + slice.length < keylessBuffer.length ? offset + slice.length : null
      await route.fulfill({
        json: {
          columns,
          rows: slice,
          primaryKey: [],
          editable: false,
          truncated: true,
          nextOffset,
          nextCursor: null,
          nextKey: null,
          paginationMode: 'unavailable',
          paginationReason: 'no_primary_key',
        },
      })
      return
    }

    const pageIndex =
      job.cursor === 'cursor-two' ? 2 : job.cursor === 'cursor-one' || job.after ? 1 : 0
    const slice = pages[pageIndex]
    const nextCursor = legacy ? null : ['cursor-one', 'cursor-two', null][pageIndex]
    const legacyKey = rowKey(pages[0].at(-1)!)
    await route.fulfill({
      json: {
        columns,
        rows: slice,
        primaryKey: ['tenant', 'id'],
        editable: true,
        truncated: !!legacy || nextCursor !== null,
        nextOffset: null,
        nextCursor,
        nextKey:
          legacy === 'unsafe'
            ? { ...legacyKey, id: Number(legacyKey.id) }
            : legacy === 'repeat'
              ? pageIndex === 0
                ? legacyKey
                : { id: legacyKey.id, tenant: legacyKey.tenant }
              : nextCursor
                ? rowKey(slice.at(-1)!)
                : null,
        paginationMode: 'keyset',
        paginationReason: null,
      },
    })
  })

  await page.setViewportSize({ width: 1440, height: 768 })
  await page.goto(
    '/data/' + pg.clusterId + '/resources/' + pg.id + '/table?schema=public&table=' + table,
  )
  const grid = page.locator('.postgres-grid')
  return {
    api,
    table,
    reads,
    results,
    pages,
    grid,
    names: grid.locator('tbody td:nth-child(3)'),
    more: page.getByRole('button', { name: 'Загрузить ещё', exact: true }),
    secondPagePolling: () => secondPagePolling,
    releaseSecondPage: () => (secondPageReady = true),
  }
}

test('PostgreSQL appends three cursor pages and edits using the late row snapshot', async ({
  page,
}) => {
  const view = await fixture(page)
  const [first, second, third] = view.pages
  await expect(view.names).toHaveText(first.map((row) => row[2]))
  expect(view.reads).toHaveLength(1)
  await expect(view.more).toBeVisible()

  await view.grid.evaluate((grid) => {
    if (grid.scrollHeight <= grid.clientHeight) throw new Error('Expected the inner grid to scroll')
    grid.scrollTop = grid.scrollHeight
  })
  await expect.poll(view.secondPagePolling).toBe(true)
  expect(view.reads).toHaveLength(2)
  await expect(view.names).toHaveText(first.map((row) => row[2]))
  view.releaseSecondPage()
  await expect(view.names).toHaveText([...first, ...second].map((row) => row[2]))

  await view.more.click()
  await expect(view.names).toHaveText([...first, ...second, ...third].map((row) => row[2]))
  expect(view.reads.map(({ cursor, after }) => [cursor ?? null, after ?? null])).toEqual([
    [null, null],
    ['cursor-one', null],
    ['cursor-two', null],
  ])

  const original = third[0]
  await view.names.getByText(original[2], { exact: true }).click()
  const dialog = page.getByRole('dialog')
  await dialog.getByRole('button', { name: 'Изменить строку', exact: true }).click()
  const name = dialog.locator('textarea[name="column-2"]')
  await name.fill('Late row draft')
  let writeRequests = 0
  let statusRecovered = false
  await page.route(view.api + '/row-mutations', async (route) => {
    writeRequests++
    await route.fulfill({
      status: 202,
      json: { id: 'pg-pagination-write', status: 'queued', error: null, resultAvailable: false },
    })
  })
  await page.route('**/api/v1/data-access-jobs/pg-pagination-write', (route) =>
    statusRecovered
      ? route.fulfill({
          json: {
            id: 'pg-pagination-write',
            status: 'failed',
            error: 'Test write failure',
            resultAvailable: false,
          },
        })
      : route.fulfill({
          status: 503,
          json: { error: { code: 'SOURCE_UNAVAILABLE', message: 'Temporary status error' } },
        }),
  )
  const submitted = page.waitForRequest(view.api + '/row-mutations')
  await dialog.getByRole('button', { name: 'Сохранить', exact: true }).click()
  expect((await submitted).postDataJSON()).toEqual({
    schema: 'public',
    table: view.table,
    changes: [
      {
        operation: 'update',
        values: { name: 'Late row draft' },
        key: rowKey(original),
        expected: { ...rowKey(original), name: original[2] },
      },
    ],
  })
  await expect(dialog.getByRole('button', { name: 'Повторить', exact: true })).toBeVisible()
  await expect(dialog.getByRole('button', { name: 'Сохранить', exact: true })).toBeDisabled()
  await dialog.locator('form').evaluate((form: HTMLFormElement) => form.requestSubmit())
  statusRecovered = true
  await expect(page.getByText('Test write failure', { exact: true })).toBeVisible()
  await expect(dialog.getByRole('button', { name: 'Сохранить', exact: true })).toBeEnabled()
  expect(writeRequests).toBe(1)
  await expect(name).toHaveValue('Late row draft')
  expect(view.reads).toHaveLength(3)
})

test('PostgreSQL continues a keyless result in the same job', async ({ page }) => {
  const view = await fixture(page, true)
  await expect.poll(() => view.results.length).toBe(1)
  const first = view.results[0]
  const nativeLimit = view.reads[0].limit
  expect(nativeLimit).toBeGreaterThan(first.limit)
  await expect(view.names).toHaveCount(first.limit)

  await view.more.click()
  const total = Math.min(nativeLimit, first.limit + 2)
  await expect(view.names).toHaveText(rows(1, total).map((row) => row[2]))
  expect(view.reads).toHaveLength(1)
  expect(view.results).toEqual([first, { ...first, offset: first.limit }])
  await expect(view.more).toHaveCount(0)
})

test('PostgreSQL stops at an unsafe numeric legacy key but keeps the loaded rows', async ({
  page,
}) => {
  const view = await fixture(page, false, 'unsafe')
  await expect(view.names).toHaveText(view.pages[0].map((row) => row[2]))
  await expect(page.getByText('Показана часть строк.', { exact: false })).toBeVisible()
  await expect(view.more).toHaveCount(0)
  expect(view.reads).toHaveLength(1)
})

test('PostgreSQL does not request the same legacy key again when its fields are reordered', async ({
  page,
}) => {
  const view = await fixture(page, false, 'repeat')
  view.releaseSecondPage()
  await expect(view.names).toHaveText(view.pages[0].map((row) => row[2]))
  await view.more.click()
  await expect(view.names).toHaveText(
    view.pages.slice(0, 2).flatMap((chunk) => chunk.map((row) => row[2])),
  )
  await expect(page.getByText('Показана часть строк.', { exact: false })).toBeVisible()
  await expect(view.more).toHaveCount(0)
  expect(view.reads).toHaveLength(2)
})

test('PostgreSQL retries the accepted mutation status outside a closable row viewer', async ({
  page,
}) => {
  const view = await fixture(page)
  view.releaseSecondPage()
  let writeRequests = 0
  let canReadStatus = false
  await page.route(view.api + '/row-mutations', async (route) => {
    writeRequests++
    await route.fulfill({
      json: { id: 'pg-revoked-write', status: 'queued', error: null, resultAvailable: false },
    })
  })
  await page.route('**/api/v1/data-access-jobs/pg-revoked-write', (route) =>
    canReadStatus
      ? route.fulfill({
          json: { id: 'pg-revoked-write', status: 'failed', error: null, resultAvailable: false },
        })
      : route.fulfill({
          status: 403,
          json: { error: { code: 'FORBIDDEN', message: 'Test status access' } },
        }),
  )
  await view.names.first().click()
  const dialog = page.getByRole('dialog')
  const edit = dialog.getByRole('button', { name: 'Изменить строку', exact: true })
  await edit.click()
  await dialog.locator('textarea[name="column-2"]').fill('Pending draft')
  await dialog.getByRole('button', { name: 'Сохранить', exact: true }).click()
  const retry = page.getByRole('button', { name: 'Повторить', exact: true })
  await expect(retry).toBeVisible()
  await expect(dialog).toBeHidden()
  await view.names.first().click()
  await expect(edit).toHaveCount(0)
  await dialog.getByRole('button', { name: 'Закрыть запись', exact: true }).click()
  await expect(dialog).toBeHidden()
  canReadStatus = true
  await retry.click()
  await expect(page.getByRole('button', { name: 'Добавить строку', exact: true })).toBeVisible()
  expect(writeRequests).toBe(1)
})
