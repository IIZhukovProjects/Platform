import { expect, test, type Page, type Route } from '@playwright/test'

let mockCookies: Awaited<ReturnType<ReturnType<Page['context']>['cookies']>> | undefined
const mockHeaders = { 'x-platform-mock': 'true' }
const timestamp = '2026-12-12T12:00:00Z'

async function login(page: Page) {
  expect((await page.request.get('/api/v1/bootstrap')).headers()['x-platform-mock']).toBe('true')
  if (mockCookies) return page.context().addCookies(mockCookies)
  const result = await page.request.post('/api/v1/auth/login', {
    data: { login: 'admin', password: 'PlatformDemo2026!' },
  })
  expect(result.ok()).toBeTruthy()
  mockCookies = await page.context().cookies()
}

function secret(id: string) {
  return {
    id,
    name: id,
    description: 'Тестовая запись каталога',
    bindings: [{ projectId: 'lectify' }],
    currentVersion: 1,
    revision: 1,
    status: 'active',
    createdAt: timestamp,
    updatedAt: timestamp,
    createdBy: 'test',
  }
}

function secretPage(
  route: Route,
  items: ReturnType<typeof secret>[],
  nextCursor: string | null = null,
) {
  return route.fulfill({
    json: { items, nextCursor, hasMore: nextCursor !== null },
    headers: mockHeaders,
  })
}

test('secrets append on scroll, discard an old search response and clear pages on 403', async ({
  page,
}) => {
  await login(page)
  await page.setViewportSize({ width: 1100, height: 640 })
  const head = Array.from({ length: 20 }, (_, i) => secret('Initial secret ' + i))
  const tail = Array.from({ length: 15 }, (_, i) => secret('Older secret ' + i))
  const matches = Array.from({ length: 20 }, (_, i) => secret('Filtered secret ' + i))
  const requests: { search: string | null; cursor: string | null; status: string | null }[] = []
  let legacyReads = 0
  let oldResponseHandled = false
  let releaseOld!: () => void
  const oldResponse = new Promise<void>((resolve) => {
    releaseOld = resolve
  })
  await page.route(
    (url) => url.pathname === '/api/v1/secrets',
    async (route) => {
      legacyReads++
      await route.abort()
    },
  )
  await page.route(
    (url) => url.pathname === '/api/v1/secrets/page',
    async (route) => {
      const params = new URL(route.request().url()).searchParams
      const search = params.get('search')
      const cursor = params.get('cursor')
      requests.push({ search, cursor, status: params.get('status') })
      if (cursor === 'denied') {
        await route.fulfill({
          status: 403,
          json: { error: { code: 'FORBIDDEN', message: 'Test access was revoked' } },
          headers: mockHeaders,
        })
      } else if (search === 'поиск %') {
        await secretPage(route, matches, 'denied')
      } else if (cursor === 'waiting') {
        await oldResponse
        // The browser may have cancelled this intercepted request on the filter change.
        await secretPage(route, [secret('Late old result')]).catch(() => {})
        oldResponseHandled = true
      } else if (cursor === 'older/+?=') {
        await secretPage(route, [head[0], ...tail], 'waiting')
      } else {
        await secretPage(route, head, 'older/+?=')
      }
    },
  )
  try {
    await page.goto('/secrets')
    const rows = page.locator('.secret-catalog tbody tr')
    const more = page.getByRole('button', { name: 'Загрузить ещё', exact: true })
    await expect(rows).toHaveCount(20)
    expect(requests).toEqual([{ search: null, cursor: null, status: 'active' }])

    await more.scrollIntoViewIfNeeded()
    await expect(rows).toHaveCount(35)
    await expect(page.getByRole('link', { name: head[0].name, exact: true })).toHaveCount(1)
    await expect(page.getByRole('link', { name: tail[0].name, exact: true })).toBeVisible()

    await more.scrollIntoViewIfNeeded()
    await expect.poll(() => requests.at(-1)?.cursor).toBe('waiting')
    await page.getByRole('searchbox', { name: 'Поиск', exact: true }).fill('поиск %')
    await expect(page.getByRole('link', { name: matches[0].name, exact: true })).toBeVisible()
    releaseOld()
    await expect.poll(() => oldResponseHandled).toBe(true)
    await expect(page.getByRole('link', { name: 'Late old result', exact: true })).toHaveCount(0)
    await expect(page.getByRole('link', { name: head[0].name, exact: true })).toHaveCount(0)
    expect(requests.at(-1)).toEqual({ search: 'поиск %', cursor: null, status: 'active' })

    await more.scrollIntoViewIfNeeded()
    await expect(page.getByText('Не удалось загрузить данные', { exact: true })).toBeVisible()
    await expect(rows).toHaveCount(0)
    await expect(more).toHaveCount(0)
    expect(requests.at(-1)).toEqual({ search: 'поиск %', cursor: 'denied', status: 'active' })
    expect(legacyReads).toBe(0)
  } finally {
    releaseOld()
  }
})

function operation(id: string, status = 'running') {
  return {
    id,
    kind: 'vps.command',
    status,
    target: { type: 'vps', id: 'vps_one' },
    queuedAt: timestamp,
  }
}

function operationPage(
  route: Route,
  items: ReturnType<typeof operation>[],
  nextCursor: string | null = null,
) {
  return route.fulfill({
    json: {
      data: items.map(({ id }) => ({ type: 'operations', id })),
      entities: { operations: Object.fromEntries(items.map((item) => [item.id, item])) },
      page: { hasMore: nextCursor !== null, nextCursor, total: null },
    },
    headers: mockHeaders,
  })
}

test('operations retain summary cursors, restart on 422 and poll the refreshed list', async ({
  page,
}) => {
  await login(page)
  await page.clock.install()
  // Keep the manual control deterministic while the secrets test exercises scrolling.
  await page.addInitScript(() => {
    const observe = IntersectionObserver.prototype.observe
    IntersectionObserver.prototype.observe = function (target) {
      if (!target.matches('.panel-footer')) observe.call(this, target)
    }
  })
  const requests: { summary: string | null; cursor: string | null }[] = []
  let headReads = 0
  await page.route(
    (url) => url.pathname === '/api/v1/operations',
    async (route) => {
      const params = new URL(route.request().url()).searchParams
      const cursor = params.get('cursor')
      requests.push({ summary: params.get('summary'), cursor })
      if (cursor === 'expired/+?=') {
        await route.fulfill({
          status: 422,
          json: { error: { code: 'INVALID_INPUT', message: 'Invalid or expired cursor' } },
          headers: mockHeaders,
        })
      } else if (cursor) {
        await operationPage(route, [operation('older-operation')])
      } else {
        headReads++
        if (headReads === 1) {
          await operationPage(route, [operation('expired-head')], 'expired/+?=')
        } else {
          const status = headReads === 2 ? 'running' : 'succeeded'
          await operationPage(route, [operation('current-head', status)], 'current/+?=')
        }
      }
    },
  )

  await page.goto('/operations')
  const more = page.getByRole('button', { name: 'Загрузить ещё', exact: true })
  await expect(page.getByText('expired-head', { exact: true })).toBeVisible()
  expect(requests).toEqual([{ summary: 'true', cursor: null }])
  await more.click()
  await expect(page.getByText('current-head', { exact: true })).toBeVisible()
  await expect(page.getByText('expired-head', { exact: true })).toHaveCount(0)
  await more.click()
  await expect(page.getByText('older-operation', { exact: true })).toBeVisible()
  await expect(more).toHaveCount(0)
  expect(requests).toEqual([
    { summary: 'true', cursor: null },
    { summary: 'true', cursor: 'expired/+?=' },
    { summary: 'true', cursor: null },
    { summary: 'true', cursor: 'current/+?=' },
  ])

  await page.clock.fastForward(16_000)
  const currentRow = page.getByRole('row').filter({ hasText: 'current-head' })
  await expect(currentRow.getByText('Завершено', { exact: true })).toBeVisible()
  await expect(page.getByText('older-operation', { exact: true })).toBeVisible()
  expect(requests.at(-1)).toEqual({ summary: 'true', cursor: null })
})
