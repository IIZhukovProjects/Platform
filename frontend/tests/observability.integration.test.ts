import { test } from 'node:test'
import assert from 'node:assert/strict'
import type {
  Zone,
  Deployment,
  BackupStatus,
  BackupSchedule,
  Identity,
} from '../src/entities/observability/types'
const base = process.env.TEST_API_URL
class Client {
  cookie = ''
  csrf = ''
  userId = ''
  async call<T = any>(
    path: string,
    method = 'GET',
    body?: unknown,
    key?: string,
    csrf = this.csrf,
  ) {
    const r = await fetch(base + '/api/v1' + path, {
      method,
      headers: {
        Cookie: this.cookie,
        'X-CSRF-Token': csrf,
        ...(body === undefined ? {} : { 'Content-Type': 'application/json' }),
        ...(key ? { 'Idempotency-Key': key } : {}),
      },
      body: body === undefined ? undefined : JSON.stringify(body),
    })
    const cookie = r.headers.get('set-cookie')
    if (cookie) this.cookie = cookie.split(';')[0]
    const text = await r.text()
    return {
      status: r.status,
      data: (text ? JSON.parse(text) : undefined) as T,
      headers: r.headers,
    }
  }
  async login(login: string) {
    const r = await this.call('/auth/login', 'POST', { login, password: 'PlatformDemo2026!' })
    assert.equal(r.status, 200)
    this.csrf = r.data.session.csrfToken
    this.userId = r.data.user.id
  }
  async read<T>(path: string) {
    const r = await this.call<T>(path)
    assert.equal(r.status, 200)
    return r.data
  }
  async operation(id: string) {
    for (let n = 0; n < 50; n++) {
      const r = await this.read<any>('/operations/' + id)
      const op = r.entities.operations[id]
      if (!['queued', 'running'].includes(op.status)) return op
      await new Promise((done) => setTimeout(done, 75))
    }
    throw new Error('operation timeout')
  }
}
test(
  'observability mock: placement, assignment isolation, queries, collector generations, journal/history, credentials and revoke',
  { skip: !base, timeout: 60000 },
  async () => {
    const safety = await fetch(base + '/api/v1/bootstrap')
    assert.equal(safety.headers.get('X-Platform-Mock'), 'true', 'Refusing real API mutations')
    const a = new Client(),
      v = new Client()
    await a.login('admin')
    await v.login('viewer')
    const root = '/observability/zones'
    assert.equal((await v.call(root)).status, 403)
    assert.equal(
      (
        await a.call(
          root,
          'POST',
          { name: 'csrf', primary: { vpsId: 'vps_hub', failureDomain: 'dc-a' } },
          undefined,
          '',
        )
      ).status,
      403,
    )
    assert.equal(
      (
        await a.call(root, 'POST', {
          name: 'invalid',
          primary: { vpsId: 'vps_hub', failureDomain: 'dc-a' },
          recovery: { vpsId: 'vps_lectify', failureDomain: 'dc-a' },
        })
      ).status,
      422,
    )
    const created = await a.call<Zone>(root, 'POST', {
      name: 'Frontend observability ' + Date.now(),
      primary: { vpsId: 'vps_hub', failureDomain: 'dc-a' },
    })
    assert.equal(created.status, 201)
    const zone = created.data,
      path = root + '/' + zone.id
    const sites = await a.read<Deployment[]>(path + '/deployments')
    assert.equal(sites.length, 1)
    assert.equal((await a.operation(sites[0].operationId)).status, 'succeeded')
    const deployed = await a.read<Deployment[]>(path + '/deployments')
    assert.ok(deployed[0].grafanaUrl)
    const credentials = await a.call(path + '/deployments/primary/grafana-credentials', 'POST')
    assert.equal(credentials.status, 200)
    assert.equal(credentials.headers.get('Cache-Control'), 'no-store')
    assert.equal(credentials.data.username, 'admin')
    assert.ok(credentials.data.password)
    assert.ok(!JSON.stringify(await a.read(root)).includes(credentials.data.password))
    const retried = await a.call<Deployment[]>(path + '/deployments/primary/retry', 'POST')
    assert.equal(retried.status, 409)
    const project = await a.call('/projects', 'POST', { name: 'Observability smoke ' + Date.now() })
    assert.equal(project.status, 201)
    const projectId = project.data.id,
      assignment = '/projects/' + projectId + '/observability-zone'
    assert.equal((await a.call(assignment, 'PUT', { zoneId: zone.id })).status, 200)
    const other = await a.call<Zone>(root, 'POST', {
      name: 'Other UI zone ' + Date.now(),
      primary: { vpsId: 'vps_lectify', failureDomain: 'dc-b' },
    })
    assert.equal(other.status, 201)
    assert.equal((await a.call(assignment, 'PUT', { zoneId: other.data.id })).status, 409)
    assert.equal((await v.call(assignment)).status, 403)
    const role = await a.call('/roles', 'POST', {
      name: 'Observability UI reader',
      key: 'obs-ui-' + Date.now(),
      permissions: ['observability.read'],
      scopeTypes: ['project'],
    })
    assert.equal(role.status, 201)
    const member = await a.call('/memberships', 'POST', {
      userId: v.userId,
      roleId: role.data.id,
      scope: { type: 'project', projectId },
    })
    assert.equal(member.status, 201)
    assert.equal((await v.call(assignment)).status, 200)
    assert.equal((await v.call('/projects/lectify/observability-zone')).status, 403)
    const q = '/projects/' + projectId + '/observability'
    for (const [endpoint, body] of [
      ['metrics', { query: 'up' }],
      ['metrics/range', { query: 'up', start: 100, end: 200, step: 10 }],
      ['logs', { query: '{service_name="api"}', start: 1000000000, end: 2000000000, limit: 50 }],
    ] as const) {
      const r = await v.call(q + '/' + endpoint, 'POST', body)
      assert.equal(r.status, 200)
      assert.deepEqual(r.data.data.result, [])
    }
    assert.equal(
      (await v.call(q + '/logs', 'POST', { query: '{}', start: 1, end: 7200000000000, limit: 50 }))
        .status,
      422,
    )
    assert.equal((await v.call(q + '/traces/' + 'a'.repeat(32))).status, 404)
    assert.equal(
      (await v.call(path + '/deployments/primary/grafana-credentials', 'POST')).status,
      403,
    )
    // A standalone collector uses a separate ready VPS, never a zone-site collector.
    const added = await a.call(
      '/vps',
      'POST',
      {
        name: 'obs-ui-' + Date.now().toString(36),
        ssh: { host: '192.0.2.97', password: 'synthetic-only' },
      },
      crypto.randomUUID(),
    )
    assert.equal(added.status, 202)
    const onboardId = added.data.data.id,
      host = (await a.operation(onboardId)).target.id
    const collector = await a.call(path + '/collectors/' + host, 'PUT', {
      enabled: true,
      generation: 0,
    })
    assert.equal(collector.status, 200)
    assert.equal(collector.data.generation, 1)
    assert.equal((await a.operation(collector.data.operationId)).status, 'succeeded')
    assert.equal(
      (await a.call(path + '/collectors/' + host, 'PUT', { enabled: false, generation: 0 })).status,
      412,
    )
    const disabled = await a.call(path + '/collectors/' + host, 'PUT', {
      enabled: false,
      generation: 1,
    })
    assert.equal(disabled.status, 200)
    assert.equal((await a.operation(disabled.data.operationId)).status, 'succeeded')
    const target = { vpsId: host, failureDomain: 'dc-c' }
    assert.equal(
      (await a.call(path + '/journal-backups', 'POST', { site: 'primary', target })).status,
      422,
    )
    for (const includeHistory of [false, true]) {
      const accepted = await a.call(
        path + '/journal-backups',
        'POST',
        { site: 'primary', target, includeHistory },
        crypto.randomUUID(),
      )
      assert.equal(accepted.status, 202)
      assert.equal((await a.operation(accepted.data.operationId)).status, 'succeeded')
      const backupPath = path + '/journal-backups/' + accepted.data.operationId,
        backup = await a.read<BackupStatus>(backupPath)
      assert.equal(backup.scope, includeHistory ? 'history' : 'journal')
      assert.equal(backup.availability, 'available')
      if (includeHistory)
        assert.equal(
          (await a.call(backupPath + '/restore', 'POST', { site: 'primary' }, crypto.randomUUID()))
            .status,
          409,
        )
      const restore = await a.call(
        backupPath + '/restore',
        'POST',
        { site: 'primary', replaceHistory: includeHistory },
        crypto.randomUUID(),
      )
      assert.equal(restore.status, 202)
      assert.equal((await a.operation(restore.data.operationId)).status, 'succeeded')
    }
    const configured = await a.call<BackupSchedule>(path + '/journal-backup-schedule', 'PUT', {
      site: 'primary',
      target,
      enabled: true,
    })
    assert.equal(configured.status, 200)
    let schedule = await a.read<BackupSchedule>(path + '/journal-backup-schedule')
    if (schedule.operationId) await a.operation(schedule.operationId)
    schedule = await a.read<BackupSchedule>(path + '/journal-backup-schedule')
    assert.equal(schedule.freshness, 'fresh')
    assert.ok(schedule.lastSuccessId)
    assert.ok(schedule.ageSeconds !== null)
    assert.equal(
      (
        await a.call(path + '/journal-backup-schedule', 'PUT', {
          site: 'primary',
          target,
          enabled: false,
        })
      ).status,
      200,
    )
    const app = await a.call('/projects/' + projectId + '/applications', 'POST', {
      name: 'Observability app',
      repository: { provider: 'github', url: 'https://github.com/example/obs-ui-' + Date.now() },
      environments: ['prod'],
    })
    assert.equal(app.status, 201)
    const env = (await a.read<any[]>('/applications/' + app.data.id + '/environments'))[0]
    // Synchronization produces services on the same mock workers.
    for (let n = 0; n < 10; n++) {
      const services = await a.read<any[]>('/applications/' + app.data.id + '/services')
      if (services.length) break
      await new Promise((done) => setTimeout(done, 75))
    }
    const service = (await a.read<any[]>('/applications/' + app.data.id + '/services'))[0]
    assert.ok(service)
    const identities = '/applications/' + app.data.id + '/observability-identities'
    assert.equal((await v.call(identities)).status, 403)
    const issued = await a.call(
      '/applications/' +
        app.data.id +
        '/environments/' +
        env.id +
        '/services/' +
        service.id +
        '/observability-identities',
      'POST',
    )
    assert.equal(issued.status, 201)
    const listed = await a.read<Identity[]>(identities)
    assert.equal(listed.length, 1)
    assert.equal('runtime' in listed[0], false)
    assert.equal('secret' in listed[0], false)
    assert.equal((await a.call(identities + '/' + listed[0].id, 'DELETE')).status, 204)
    assert.equal((await a.read<Identity[]>(identities))[0].revoked, true)
    const dual = await a.call<Zone>(root, 'POST', {
      name: 'Dual UI ' + Date.now(),
      primary: { vpsId: 'vps_hub', failureDomain: 'dc-a' },
      recovery: { vpsId: 'vps_lectify', failureDomain: 'dc-b' },
    })
    assert.equal(dual.status, 201)
    const dualSites = await a.read<Deployment[]>(root + '/' + dual.data.id + '/deployments')
    assert.equal(dualSites.length, 2)
    for (const site of dualSites)
      assert.equal((await a.operation(site.operationId)).status, 'succeeded')
    assert.equal(
      (await a.call(path + '/collectors/vps_hub', 'PUT', { enabled: true, generation: 0 })).status,
      409,
    )
    assert.equal(
      (
        await a.call(
          path + '/journal-backups',
          'POST',
          { site: 'primary', target: { vpsId: 'vps_lectify', failureDomain: 'dc-a' } },
          crypto.randomUUID(),
        )
      ).status,
      422,
    )
    // Revoke the synthetic reader grant; catalog/zone fixtures reset on mock shutdown.
    assert.equal((await a.call('/memberships/' + member.data.id, 'DELETE')).status, 204)
  },
)
