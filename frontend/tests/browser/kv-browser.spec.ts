import { test, expect, type Page } from '@playwright/test'
test.setTimeout(60000)
let cookies: Awaited<ReturnType<ReturnType<Page['context']>['storageState']>> | undefined
async function login(page: Page) {
  expect((await page.request.get('/api/v1/bootstrap')).headers()['x-platform-mock']).toBe('true')
  if (cookies) return page.context().addCookies(cookies.cookies)
  expect(
    (
      await page.request.post('/api/v1/auth/login', {
        data: { login: 'admin', password: 'PlatformDemo2026!' },
      })
    ).ok(),
  ).toBeTruthy()
  cookies = await page.context().storageState()
}
const result = (value: any) => ({
  columns: [],
  rows: [],
  cursor: null,
  nextKey: null,
  nextOffset: null,
  primaryKey: [],
  editable: false,
  truncated: false,
  key: null,
  type: null,
  value: null,
  token: null,
  ttlMs: null,
  etag: null,
  contentBase64: null,
  contentType: null,
  size: null,
  affectedRows: null,
  ...value,
})
const token = (version: number) => version.toString(16).padStart(64, '0')
type Entry = {
  type: string
  value: any
  ttlMs: number
  token: string
  size: number
  editable: boolean
  truncated: boolean
}
const entry = (value: any, type = 'string', extra: Partial<Entry> = {}): Entry => ({
  value,
  type,
  ttlMs: -1,
  token: token(1),
  size: typeof value === 'string' ? new TextEncoder().encode(value).length : value.length,
  editable: true,
  truncated: false,
  ...extra,
})
async function fixture(
  page: Page,
  { readOnly = false, configured = true, external = false, deleteOnly = false } = {},
) {
  await login(page)
  const allowedActions = configured
    ? [
        'data.content.read',
        ...(readOnly || deleteOnly ? [] : ['data.content.write']),
        ...(readOnly ? [] : ['data.content.delete']),
      ]
    : ['data.resource.read', 'data.resource.manage']
  const stamp = new Date().toISOString()
  const cluster = {
    id: 'kv-review',
    name: 'Platform KV',
    kind: 'kv',
    engine: 'valkey',
    profile: 'single',
    phase: 'ready',
    management: external ? 'external' : 'managed',
    revision: 1,
    bindings: [],
    allowedActions: [],
    description: '',
    createdAt: stamp,
    updatedAt: stamp,
  }
  const resource = {
    id: 'kv-space',
    clusterId: cluster.id,
    kind: 'kv-namespace',
    name: 'demo',
    status: configured ? 'active' : 'registered',
    readConnectionId: configured ? 'read' : null,
    writeConnectionId: configured ? 'write' : null,
    revision: 1,
    allowedActions,
    createdAt: stamp,
    updatedAt: stamp,
  }
  const keys = new Map<string, Entry>([
    ['welcome', entry('Hello, world')],
    ['session:42', entry('active', 'string', { ttlMs: 60000 })],
    ['hash', entry([['field', 'value']], 'hash', { size: 1 })],
    ['binary', entry({ type: 'bytes', base64: '/w==' }, 'string', { size: 1 })],
    [
      'large',
      entry('preview', 'string', { size: 70000, truncated: true, editable: false, token: '' }),
    ],
    ['partial', entry([['field', 'value']], 'hash', { size: 2 })],
  ])
  const scans: any[] = [],
    mutations: any[] = [],
    reads: any[] = []
  const jobs = new Map<string, { state: any; result: any }>()
  let serial = 0
  await page.route('**/api/v1/data-clusters/kv-review', (route) => route.fulfill({ json: cluster }))
  await page.route('**/api/v1/data-clusters/kv-review/resources', (route) =>
    route.fulfill({ json: [resource] }),
  )
  await page.route('**/api/v1/data-resources/kv-space', (route) =>
    route.fulfill({ json: resource }),
  )
  await page.route('**/api/v1/data-clusters/kv-review/infra-jobs', (route) =>
    route.fulfill({ json: [] }),
  )
  await page.route('**/api/v1/data-resources/kv-space/keys/*', async (route) => {
    const request = route.request(),
      body = request.postDataJSON(),
      action = new URL(request.url()).pathname.split('/').at(-1)
    let data: any,
      error: string | null = null
    if (action === 'scan') {
      scans.push(body)
      const matching = [...keys].filter(([key]) => !body.regex || new RegExp(body.regex).test(key))
      data = result({
        rows: matching.map(([key, item]) => [
          key,
          item.type,
          item.type === 'string' ? item.value : null,
        ]),
        cursor: body.regex === '^missing' && String(body.cursor) === '0' ? '42' : '0',
      })
      if (body.regex === '^missing') data.rows = []
    } else if (action === 'read') {
      reads.push(body)
      data = result({
        key: body.key,
        ...(keys.get(body.key) ?? { type: 'none', ttlMs: -2, editable: true }),
      })
    } else {
      mutations.push(body)
      const before = keys.get(body.key)
      if ((before?.token ?? null) !== (body.expectedToken ?? null))
        error = 'Key changed; reload before editing'
      else if (body.operation === 'delete') keys.delete(body.key)
      else {
        const value =
          body.type === 'hash' || body.type === 'zset' ? Object.entries(body.value) : body.value
        keys.set(
          body.key,
          entry(value, body.type, {
            token: token(++serial + 10),
            ttlMs:
              body.ttlSeconds != null
                ? body.ttlSeconds * 1000
                : body.keepTTL
                  ? (before?.ttlMs ?? -1)
                  : -1,
          }),
        )
      }
      data = result({ affectedRows: error ? null : 1 })
    }
    const id = 'kv-ui-job-' + ++serial
    jobs.set(id, {
      state: { id, status: error ? 'failed' : 'succeeded', resultAvailable: !error, error },
      result: structuredClone(data),
    })
    await route.fulfill({
      status: 202,
      json: { id, status: 'queued', error: null, resultAvailable: false },
    })
  })
  await page.route('**/api/v1/data-access-jobs/kv-ui-job-**', (route) => {
    const path = new URL(route.request().url()).pathname.split('/')
    const isResult = path.at(-1) === 'result',
      id = path[isResult ? path.length - 2 : path.length - 1]
    const job = jobs.get(id)!
    return route.fulfill({ json: isResult ? job.result : job.state })
  })
  return { keys, scans, mutations, reads, resource }
}
async function select(page: Page, name: string, value: string) {
  await page.getByRole('combobox', { name, exact: true }).click()
  await page.getByRole('option', { name: value, exact: true }).click()
}
async function choose(page: Page, key: string) {
  await page
    .locator('.kv-key-row')
    .filter({ has: page.getByText(key, { exact: true }) })
    .click()
  await expect(page.locator('.kv-value-panel .panel-head h2')).toHaveText(key)
  await expect(page.locator('.kv-value-facts')).toBeVisible()
}
for (const width of [1440, 390])
  test(`KV CRUD, regex and TTL work at ${width}px for managed and external resources`, async ({
    page,
  }) => {
    const api = await fixture(page, { external: width === 390 })
    await page.setViewportSize({ width, height: 900 })
    await page.goto('/data/kv-review')
    await expect(page.getByText('Ключи и значения', { exact: true })).toBeVisible()
    await page.getByRole('link', { name: 'Открыть ключи «demo»' }).click()
    await expect(page.locator('.kv-key-row')).toHaveCount(6)
    expect(api.scans[0]).toMatchObject({ cursor: 0, pattern: '*', includeValues: true, limit: 100 })
    await page.getByRole('textbox', { name: 'Поиск по ключу', exact: true }).fill('^session:')
    await page.getByRole('button', { name: 'Найти', exact: true }).click()
    await expect(page.locator('.kv-key-row')).toHaveCount(1)
    expect(api.scans.at(-1).regex).toBe('^session:')
    await choose(page, 'session:42')
    await page.getByRole('button', { name: 'Изменить ключ', exact: true }).click()
    await expect(page.getByRole('textbox', { name: 'Значение ключа', exact: true })).toHaveValue(
      'active',
    )
    await expect
      .poll(() => page.evaluate(() => document.documentElement.scrollWidth <= innerWidth))
      .toBeTruthy()
    await page.screenshot({ path: test.info().outputPath(`kv-editor-${width}.png`) })
    await page.getByRole('textbox', { name: 'Значение ключа', exact: true }).fill('plain "text"')
    await page.getByRole('button', { name: 'Сохранить', exact: true }).click()
    await expect(page.locator('.kv-text-value')).toHaveText('plain "text"')
    expect(api.mutations.at(-1)).toMatchObject({
      value: 'plain "text"',
      expectedToken: token(1),
      keepTTL: true,
      ttlSeconds: null,
    })
    expect(api.keys.get('session:42')!.ttlMs).toBe(60000)
    await page.getByRole('button', { name: 'Изменить ключ', exact: true }).click()
    await select(page, 'Срок хранения', 'Без срока')
    await page.getByRole('button', { name: 'Сохранить', exact: true }).click()
    await expect(page.locator('.kv-value-facts')).toContainText('Без срока')
    expect(api.mutations.at(-1)).toMatchObject({ keepTTL: false, ttlSeconds: null })
    await page.getByRole('button', { name: 'Все ключи', exact: true }).click()
    await page.getByRole('button', { name: 'Добавить ключ', exact: true }).click()
    await page.getByRole('textbox', { name: 'Ключ', exact: true }).fill('session:99')
    await page.getByRole('textbox', { name: 'Значение ключа', exact: true }).fill('created')
    await select(page, 'Срок хранения', 'Задать TTL')
    await page.getByLabel('TTL, секунд', { exact: true }).fill('90')
    await page.getByRole('button', { name: 'Создать ключ', exact: true }).click()
    await expect(page.locator('.kv-text-value')).toHaveText('created')
    expect(api.mutations.at(-1)).toMatchObject({
      key: 'session:99',
      value: 'created',
      keepTTL: false,
      ttlSeconds: 90,
    })
    expect(api.mutations.at(-1).expectedToken).toBeUndefined()
    const count = api.mutations.length
    await page.getByRole('button', { name: 'Удалить', exact: true }).click()
    await expect(page.getByRole('dialog', { name: 'Подтверждение' })).toBeVisible()
    expect(api.mutations).toHaveLength(count)
    await page.getByRole('button', { name: 'Подтвердить', exact: true }).click()
    await expect(page.locator('.kv-key-row').filter({ hasText: 'session:99' })).toHaveCount(0)
    expect(api.mutations.at(-1)).toMatchObject({
      operation: 'delete',
      key: 'session:99',
      expectedToken: expect.any(String),
    })
    await page.getByRole('textbox', { name: 'Поиск по ключу', exact: true }).fill('^missing')
    await page.getByRole('button', { name: 'Найти', exact: true }).click()
    await page.getByRole('button', { name: 'Продолжить поиск', exact: true }).click()
    await expect.poll(() => api.scans.at(-1).cursor).toBe('42')
    await expect
      .poll(() => page.evaluate(() => document.documentElement.scrollWidth <= innerWidth))
      .toBeTruthy()
    await page.screenshot({ path: test.info().outputPath(`kv-list-${width}.png`) })
  })

test('KV conflict preserves a draft and refuses retry until explicit reload; unsafe previews cannot be replaced', async ({
  page,
}) => {
  const api = await fixture(page)
  await page.goto('/data/kv-review/resources/kv-space')
  await choose(page, 'welcome')
  await page.getByRole('button', { name: 'Изменить ключ', exact: true }).click()
  const draft = page.getByRole('textbox', { name: 'Значение ключа', exact: true })
  await draft.fill('my draft')
  api.keys.set('welcome', entry('external change', 'string', { token: token(123) }))
  await page.getByRole('button', { name: 'Сохранить', exact: true }).click()
  await expect(page.getByText('Изменения не сохранены', { exact: true })).toBeVisible()
  await expect(draft).toHaveValue('my draft')
  await expect(page.getByRole('button', { name: 'Сохранить', exact: true })).toBeDisabled()
  expect(api.mutations).toHaveLength(1)
  expect(api.keys.get('welcome')!.value).toBe('external change')
  await page.getByRole('button', { name: 'Загрузить актуальное значение', exact: true }).click()
  await page.getByRole('button', { name: 'Подтвердить', exact: true }).click()
  await expect(page.locator('.kv-text-value')).toHaveText('external change')
  await expect(page.getByRole('textbox', { name: 'Значение ключа' })).toHaveCount(0)
  for (const key of ['binary', 'large', 'partial']) {
    await choose(page, key)
    await expect(page.getByRole('button', { name: 'Изменить ключ', exact: true })).toHaveCount(0)
  }
  expect(api.mutations).toHaveLength(1)
})

test('KV read-only remains readable without mutation controls on mobile, and setup status is explicit', async ({
  page,
}) => {
  const api = await fixture(page, { readOnly: true })
  await page.setViewportSize({ width: 320, height: 844 })
  await page.goto('/data/kv-review/resources/kv-space')
  await expect(page.getByText('Только чтение', { exact: true })).toBeVisible()
  await choose(page, 'welcome')
  await expect(page.locator('.kv-text-value')).toHaveText('Hello, world')
  for (const name of ['Добавить ключ', 'Изменить ключ', 'Удалить'])
    await expect(page.getByRole('button', { name, exact: true })).toHaveCount(0)
  expect(api.mutations).toEqual([])
  await page.screenshot({ path: test.info().outputPath('kv-readonly-mobile.png') })
})

test('KV namespace without browsing connection explains setup and never scans keys', async ({
  page,
}) => {
  const api = await fixture(page, { configured: false })
  await page.setViewportSize({ width: 320, height: 844 })
  await page.goto('/data/kv-review')
  await expect(page.getByText('Просмотр ещё не настроен', { exact: true })).toBeVisible()
  await page.goto('/data/kv-review/resources/kv-space')
  await expect(
    page.getByRole('heading', { name: 'Просмотр ещё не настроен', exact: true }),
  ).toBeVisible()
  expect(api.scans).toEqual([])
  expect(api.mutations).toEqual([])
  await expect
    .poll(() => page.evaluate(() => document.documentElement.scrollWidth <= innerWidth))
    .toBeTruthy()
})

test('KV collection editors validate types before writing and send native collection shapes', async ({
  page,
}) => {
  const api = await fixture(page)
  await page.goto('/data/kv-review/resources/kv-space')
  for (const [type, value] of [
    ['hash', { field: 'text' }],
    ['list', ['first', 'second']],
    ['set', ['member']],
    ['zset', { member: 1.5 }],
  ] as const) {
    await page.getByRole('button', { name: 'Добавить ключ', exact: true }).click()
    await page.getByRole('textbox', { name: 'Ключ', exact: true }).fill('new-' + type)
    await select(page, 'Тип значения', type)
    const editor = page.getByRole('textbox', { name: 'Значение ключа', exact: true })
    if (type === 'hash') {
      await editor.fill('{"field":1}')
      await page.getByRole('button', { name: 'Создать ключ', exact: true }).click()
      await expect(
        page.getByText('Значения должны быть строками длиной до 64 КиБ.', { exact: true }),
      ).toBeVisible()
      expect(api.mutations).toHaveLength(0)
    }
    await editor.fill(JSON.stringify(value))
    await page.getByRole('button', { name: 'Создать ключ', exact: true }).click()
    await expect(page.locator('.kv-value-panel .panel-head h2')).toHaveText('new-' + type)
    await expect(page.locator('.kv-value-facts')).toBeVisible()
    expect(api.mutations.at(-1)).toMatchObject({ type, value, keepTTL: false, ttlSeconds: null })
    await page.getByRole('button', { name: 'Все ключи', exact: true }).click()
  }
  await expect(page.locator('.kv-key-row')).toHaveCount(10)
  await page.screenshot({ path: test.info().outputPath('kv-typed-list-desktop.png') })
})

test('KV browser history never reuses a different key snapshot or submits it under another heading', async ({
  page,
}) => {
  const api = await fixture(page)
  await page.goto('/data/kv-review/resources/kv-space?key=session%3A42')
  await expect(page.locator('.kv-text-value')).toHaveText('active')
  await choose(page, 'welcome')
  await page.getByRole('button', { name: 'Изменить ключ', exact: true }).click()
  await page.getByRole('textbox', { name: 'Значение ключа', exact: true }).fill('draft for A')
  await page.goBack()
  await expect(page.locator('.kv-value-panel .panel-head h2')).toHaveText('session:42')
  await expect(page.locator('.kv-editor')).toHaveCount(0)
  await expect(page.locator('.kv-text-value')).toHaveText('active')
  await page.getByRole('button', { name: 'Изменить ключ', exact: true }).click()
  await expect(page.getByRole('textbox', { name: 'Значение ключа', exact: true })).toHaveValue(
    'active',
  )
  await page.getByRole('textbox', { name: 'Значение ключа', exact: true }).fill('B saved')
  await page.getByRole('button', { name: 'Сохранить', exact: true }).click()
  await expect(page.locator('.kv-text-value')).toHaveText('B saved')
  expect(api.mutations).toHaveLength(1)
  expect(api.mutations[0]).toMatchObject({
    key: 'session:42',
    value: 'B saved',
    expectedToken: token(1),
  })
  expect(api.keys.get('welcome')!.value).toBe('Hello, world')
  await page.goForward()
  await expect(page.locator('.kv-value-panel .panel-head h2')).toHaveText('welcome')
  await expect(page.locator('.kv-editor')).toHaveCount(0)
  await expect(page.locator('.kv-text-value')).toHaveText('Hello, world')
  await page.getByRole('button', { name: 'Изменить ключ', exact: true }).click()
  await expect(page.getByRole('textbox', { name: 'Значение ключа', exact: true })).toHaveValue(
    'Hello, world',
  )
  await page
    .getByRole('textbox', { name: 'Значение ключа', exact: true })
    .fill('second draft for A')
  await page.goBack()
  await expect(page.locator('.kv-value-panel .panel-head h2')).toHaveText('session:42')
  await expect(page.locator('.kv-editor')).toHaveCount(0)
  await page.getByRole('button', { name: 'Изменить ключ', exact: true }).click()
  await expect(page.getByRole('textbox', { name: 'Значение ключа', exact: true })).toHaveValue(
    'B saved',
  )
  expect(api.mutations).toHaveLength(1)
})
