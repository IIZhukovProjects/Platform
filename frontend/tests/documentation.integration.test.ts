import { test } from 'node:test'
import assert from 'node:assert/strict'
import {
  flattenPages,
  type DocumentationSource,
  type DocumentationBuild,
} from '../src/entities/documentation/types'
const base = process.env.TEST_API_URL

test('documentation navigation keeps manifest order and omits groups without pages', () => {
  assert.deepEqual(
    flattenPages([
      {
        id: 'group',
        name: 'Group',
        path: null,
        children: [{ id: 'group.a', name: 'A', path: 'a.md', children: [] }],
      },
      { id: 'b', name: 'B', path: 'b.md', children: [] },
    ]).map((p) => p.id),
    ['group.a', 'b'],
  )
})

test(
  'documentation UI contract: sources, private HTML, workflow, cache and project reader permissions',
  { skip: !base, timeout: 30000 },
  async () => {
    const check = await fetch(base + '/api/v1/bootstrap')
    assert.equal(check.headers.get('X-Platform-Mock'), 'true', 'Refusing real API mutations')
    let cookie = '',
      csrf = ''
    async function call<T = any>(path: string, method = 'GET', body?: unknown) {
      const response = await fetch(base + '/api/v1' + path, {
        method,
        headers: {
          Cookie: cookie,
          'X-CSRF-Token': csrf,
          ...(body === undefined ? {} : { 'Content-Type': 'application/json' }),
        },
        body: body === undefined ? undefined : JSON.stringify(body),
      })
      const set = response.headers.get('set-cookie')
      if (set) cookie = set.split(';')[0]
      const text = await response.text()
      return {
        status: response.status,
        data: (text ? JSON.parse(text) : undefined) as T,
        cache: response.headers.get('Cache-Control'),
      }
    }
    assert.equal((await call('/documentation/sources')).status, 401)
    const login = await call('/auth/login', 'POST', {
      login: 'admin',
      password: 'PlatformDemo2026!',
    })
    csrf = login.data.session.csrfToken
    const sources = await call<DocumentationSource[]>('/documentation/sources')
    assert.equal(sources.status, 200)
    assert.ok(sources.data.length > 0)
    const source = sources.data[0],
      path = '/documentation/sources/' + source.id
    const nav = await call<DocumentationBuild>(path + '/navigation')
    assert.equal(nav.status, 200)
    assert.equal(nav.data.status, 'published')
    const pages = flattenPages(nav.data.navigation)
    assert.ok(pages.length > 1)
    const page = await call<{ html: string }>(
      path + '/pages/' + pages[0].id + '?buildId=' + nav.data.id,
    )
    assert.equal(page.status, 200)
    assert.equal(page.cache, 'no-store')
    assert.ok(page.data.html.includes('<h1'))
    const workflow = await call<{ filename: string; content: string }>(path + '/workflow')
    assert.equal(workflow.data.filename, '.github/workflows/platform-docs.yml')
    assert.ok(workflow.data.content.includes('id-token: write'))
    assert.equal((await call(path + '/builds', 'POST')).status, 202)
    assert.equal((await call<DocumentationBuild[]>(path + '/builds')).data[0].status, 'unchanged')
    cookie = ''
    csrf = ''
    const viewer = await call('/auth/login', 'POST', {
      login: 'viewer',
      password: 'PlatformDemo2026!',
    })
    csrf = viewer.data.session.csrfToken
    assert.equal((await call(path + '/pages/' + pages[0].id)).status, 200)
    assert.equal((await call(path + '/builds', 'POST')).status, 403)
    assert.equal((await call(path + '/workflow')).status, 403)
  },
)
