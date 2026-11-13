import { test } from 'node:test'
import assert from 'node:assert/strict'
import type { ProxyPool, Deployment, Certificates } from '../src/entities/traffic/types'
const base = process.env.TEST_API_URL

test(
  'public proxy mock: create, import, apply, certificates, health, permissions and delete',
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
      const setCookie = response.headers.get('set-cookie')
      if (setCookie) cookie = setCookie.split(';')[0]
      const text = await response.text()
      return { status: response.status, data: (text ? JSON.parse(text) : undefined) as T }
    }
    const login = await call('/auth/login', 'POST', {
      login: 'admin',
      password: 'PlatformDemo2026!',
    })
    assert.equal(login.status, 200)
    csrf = login.data.session.csrfToken
    assert.equal((await call('/traffic/hosts')).status, 200)
    const spec = {
      name: 'Frontend public proxy test',
      acmeEmail: 'admin@example.test',
      nodes: [{ vpsId: 'vps_hub', bindAddress: '192.0.2.10' }],
      backends: [],
      routes: [],
    }
    const created = await call<ProxyPool>('/traffic/pools', 'POST', spec)
    assert.equal(created.status, 201)
    const path = '/traffic/pools/' + created.data.id
    const imported = await call<ProxyPool>(path + '/import', 'POST', {
      revision: 1,
      content: JSON.stringify(spec),
    })
    assert.equal(imported.status, 200)
    assert.equal(imported.data.revision, 2)
    assert.equal((await call(path, 'PUT', { revision: 1, spec })).status, 412)
    assert.equal(
      (
        await call(path + '/import', 'POST', {
          revision: 1,
          content: JSON.stringify({ ...spec, name: 'Stale import' }),
        })
      ).status,
      412,
    )
    assert.equal((await call<ProxyPool>(path)).data.spec.name, spec.name)
    const savedCsrf = csrf
    csrf = 'invalid-csrf'
    assert.equal((await call(path + '/reconcile', 'POST')).status, 403)
    csrf = savedCsrf
    let deployment: Deployment[] = []
    for (let i = 0; i < 60; i++) {
      deployment = (await call<Deployment[]>(path + '/deployments')).data
      if (deployment.every((d) => d.status === 'succeeded')) break
      await new Promise((r) => setTimeout(r, 50))
    }
    assert.equal(deployment[0].appliedRevision, 2)
    assert.equal((await call<Certificates>(path + '/certificates')).status, 200)
    assert.equal((await call(path, 'DELETE', { revision: 2 })).status, 202)
    for (let i = 0; i < 60; i++) {
      if ((await call(path)).status === 404) break
      await new Promise((r) => setTimeout(r, 50))
    }
    assert.equal((await call(path)).status, 404)
    cookie = ''
    csrf = ''
    const viewer = await call('/auth/login', 'POST', {
      login: 'viewer',
      password: 'PlatformDemo2026!',
    })
    csrf = viewer.data.session.csrfToken
    assert.equal((await call('/traffic/pools')).status, 403)
    assert.equal((await call('/traffic/pools', 'POST', spec)).status, 403)
  },
)
