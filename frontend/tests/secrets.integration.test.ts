import { test } from 'node:test'
import assert from 'node:assert/strict'
import type { ManagedSecret, SecretVersion, SecretAudit } from '../src/entities/secret/types'
const base = process.env.TEST_API_URL
class Client {
  cookie = ''
  csrf = ''
  async call(path: string, method = 'GET', body?: unknown, revision?: number, csrf = this.csrf) {
    const r = await fetch(base + '/api/v1' + path, {
      method,
      headers: {
        Cookie: this.cookie,
        'X-CSRF-Token': csrf,
        ...(body === undefined ? {} : { 'Content-Type': 'application/json' }),
        ...(revision === undefined ? {} : { 'If-Match': `"${revision}"` }),
      },
      body: body === undefined ? undefined : JSON.stringify(body),
    })
    const cookie = r.headers.get('set-cookie')
    if (cookie) this.cookie = cookie.split(';')[0]
    const text = await r.text()
    return { status: r.status, data: text ? JSON.parse(text) : undefined, headers: r.headers }
  }
  async login(login: string) {
    const r = await this.call('/auth/login', 'POST', { login, password: 'PlatformDemo2026!' })
    assert.equal(r.status, 200)
    this.csrf = r.data.session.csrfToken
  }
  async read<T>(path: string) {
    const r = await this.call(path)
    assert.equal(r.status, 200)
    return r.data as T
  }
}
test(
  'secrets mock: shared rules, metadata/value isolation, versions, reveal, audit, CSRF, scopes, revisions and archive',
  { skip: !base, timeout: 30000 },
  async () => {
    // Probe the same /api proxy used by the browser; Vite does not proxy /openapi.json.
    const safety = await fetch(base + '/api/v1/bootstrap')
    assert.equal(safety.headers.get('X-Platform-Mock'), 'true', 'Refusing real API mutations')
    assert.equal(safety.status, 401)
    const admin = new Client(),
      viewer = new Client()
    await admin.login('admin')
    await viewer.login('viewer')
    const seed = await viewer.read<ManagedSecret[]>('/secrets')
    assert.ok(seed.length > 0)
    assert.ok(seed.every((s) => s.bindings.every((b) => b.projectId === 'lectify')))
    assert.ok(seed.every((s) => !('value' in s)))
    assert.equal((await viewer.call('/secrets/' + seed[0].id + '/reveal', 'POST', {})).status, 403)
    assert.equal((await viewer.call('/secrets/' + seed[0].id + '/audit-events')).status, 403)
    assert.equal(
      (await viewer.call('/secrets', 'POST', { name: 'Forbidden', value: 'synthetic' })).status,
      403,
    )
    assert.equal(
      (await admin.call('/secrets', 'POST', { name: 'CSRF', value: 'synthetic' }, undefined, ''))
        .status,
      403,
    )
    const apps = await admin.read<any[]>('/projects/lectify/applications'),
      app = apps.find((a) => a.name === 'Lectify')
    const envs = await admin.read<any[]>('/applications/' + app.id + '/environments'),
      services = await admin.read<any[]>('/applications/' + app.id + '/services')
    const bindings = [
      {
        projectId: 'lectify',
        applicationId: app.id,
        environmentId: envs[0].id,
        serviceId: services[0].id,
      },
      { projectId: 'prj_empty' },
    ]
    let created = await admin.call('/secrets', 'POST', {
      name: 'Frontend secrets ' + Date.now(),
      description: 'Synthetic verification',
      value: 'synthetic-version-one',
      bindings,
    })
    assert.equal(created.status, 201)
    let s = created.data as ManagedSecret
    const path = '/secrets/' + s.id
    try {
      assert.equal(s.bindings.length, 2)
      assert.equal(s.currentVersion, 1)
      assert.equal('value' in s, false)
      assert.equal((await viewer.read<ManagedSecret>(path)).bindings.length, 1)
      assert.equal((await admin.call(path, 'PATCH', { name: 'No revision' })).status, 422)
      assert.equal((await admin.call(path, 'PATCH', { description: 'Stale' }, 999)).status, 412)
      let result = await admin.call(path, 'PATCH', { description: 'Metadata only' }, s.revision)
      assert.equal(result.status, 200)
      s = result.data
      assert.equal(s.currentVersion, 1)
      result = await admin.call(path, 'PATCH', { bindings: [{ projectId: 'lectify' }] }, s.revision)
      assert.equal(result.status, 200)
      s = result.data
      assert.equal(s.currentVersion, 1)
      const stale = s.revision
      result = await admin.call(path, 'PATCH', { value: 'synthetic-version-two' }, s.revision)
      assert.equal(result.status, 200)
      s = result.data
      assert.equal(s.currentVersion, 2)
      assert.equal(
        (await admin.call(path, 'PATCH', { value: 'synthetic-stale' }, stale)).status,
        412,
      )
      const current = await admin.call(path + '/reveal', 'POST', {})
      assert.equal(current.status, 200)
      assert.equal(current.data.value, 'synthetic-version-two')
      assert.equal(current.headers.get('Cache-Control'), 'no-store')
      const old = await admin.call(path + '/reveal', 'POST', { version: 1 })
      assert.equal(old.data.value, 'synthetic-version-one')
      assert.equal(old.data.version, 1)
      const versions = await admin.read<SecretVersion[]>(path + '/versions')
      assert.equal(versions.length, 2)
      assert.ok(versions.every((v) => !('value' in v)))
      const audit = await admin.read<SecretAudit[]>(path + '/audit-events')
      assert.ok(audit.some((a) => a.action === 'update-value'))
      assert.ok(audit.filter((a) => a.action === 'reveal').length === 2)
      assert.ok(!JSON.stringify([s, versions, audit]).includes('synthetic-version-'))
      assert.equal(
        (
          await admin.call(
            path,
            'PATCH',
            { bindings: [{ projectId: 'prj_empty', applicationId: app.id }] },
            s.revision,
          )
        ).status,
        422,
      )
      assert.equal(
        (await viewer.call(path, 'PATCH', { description: 'Forbidden' }, s.revision)).status,
        403,
      )
      assert.equal((await admin.call(path, 'DELETE', undefined, stale)).status, 412)
    } finally {
      s = await admin.read<ManagedSecret>(path)
      assert.equal((await admin.call(path, 'DELETE', undefined, s.revision)).status, 204)
    }
    const archived = await admin.read<ManagedSecret>(path)
    assert.equal(archived.status, 'archived')
    assert.equal((await admin.call(path + '/reveal', 'POST', {})).status, 409)
    assert.equal(
      (await admin.call(path, 'PATCH', { description: 'Archived' }, archived.revision)).status,
      409,
    )
    assert.equal((await admin.read<SecretVersion[]>(path + '/versions')).length, 2)
    assert.ok(
      (await admin.read<SecretAudit[]>(path + '/audit-events')).some((a) => a.action === 'archive'),
    )
  },
)
