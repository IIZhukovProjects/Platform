// Opt-in contract smoke suite. Refuses to mutate a non-mock server.
import { test } from 'node:test'
import assert from 'node:assert/strict'
const base = process.env.TEST_API_URL
const password = 'PlatformDemo2026!'
class Client {
  cookie = ''
  csrf = ''
  async call(path: string, method = 'GET', body?: unknown, headers: Record<string, string> = {}) {
    const response = await fetch(base + '/api/v1' + path, {
      method,
      headers: {
        ...(body === undefined ? {} : { 'Content-Type': 'application/json' }),
        Cookie: this.cookie,
        'X-CSRF-Token': this.csrf,
        ...headers,
      },
      body: body === undefined ? undefined : JSON.stringify(body),
    })
    const raw = await response.text()
    const data = raw ? JSON.parse(raw) : undefined
    const cookie = response.headers.get('set-cookie')
    if (cookie) this.cookie = cookie.split(';')[0]
    return { response, data }
  }
  async login(login: string) {
    const { response, data } = await this.call('/auth/login', 'POST', { login, password })
    assert.equal(response.status, 200)
    this.csrf = data.session.csrfToken
    return data
  }
  async operation(response: any) {
    const id = response.data.id
    for (let n = 0; n < 30; n++) {
      const { data } = await this.call('/operations/' + id)
      const op = data.entities.operations[id]
      if (!['queued', 'running'].includes(op.status)) return op
      await new Promise((r) => setTimeout(r, 500))
    }
    throw new Error('Operation polling timed out')
  }
}
test(
  'current mock contract: identity, scoped access, VPS concurrency, lifecycle, logs, terminal grant and detach',
  { skip: !base, timeout: 60000 },
  async () => {
    const safety = await fetch(base + '/api/v1/bootstrap')
    assert.equal(safety.headers.get('X-Platform-Mock'), 'true', 'Refusing to test a real API')
    assert.equal(safety.status, 401)
    const admin = new Client(),
      viewer = new Client(),
      recipient = new Client(),
      suffix = Date.now().toString(36)
    await admin.login('admin')
    const account = await viewer.login('viewer')
    assert.ok(account.scopedPermissions.length)
    assert.equal((await admin.call('/bootstrap')).response.status, 200)
    assert.equal((await viewer.call('/users')).response.status, 403)
    const list = (await viewer.call('/vps')).data
    const viewerIds = list.data.map((v: any) => v.id).sort()
    assert.ok(viewerIds.includes('vps_lectify'))
    assert.ok(!viewerIds.includes('vps_hub') && !viewerIds.includes('vps_offline'))
    for (const id of viewerIds) {
      const bindings = (await admin.call('/vps/' + id + '/project-bindings')).data
      assert.ok(bindings.projectIds.includes('lectify'))
    }
    assert.equal((await viewer.call('/vps/vps_hub')).response.status, 403)
    assert.equal((await viewer.call('/vps/vps_lectify/metrics')).response.status, 200)
    const priorCsrf = admin.csrf
    admin.csrf = ''
    assert.equal(
      (await admin.call('/users', 'POST', { email: 'csrf-test@example.test' })).response.status,
      403,
    )
    admin.csrf = priorCsrf
    const role = (
      await admin.call('/roles', 'POST', {
        key: 'front-test-' + suffix,
        name: 'Frontend test',
        permissions: ['vps.read', 'vps.metrics.read'],
        scopeTypes: ['project'],
      })
    ).data
    const user = (
      await admin.call('/users', 'POST', {
        name: 'Frontend test',
        email: 'front-' + suffix + '@example.test',
      })
    ).data
    const invitation = (
      await admin.call('/invitations', 'POST', {
        userId: user.id,
        memberships: [{ roleId: role.id, scope: { type: 'project', projectId: 'lectify' } }],
      })
    ).data
    const token = new URL(invitation.url).hash.slice(7)
    assert.equal(
      (
        await recipient.call('/auth/invitations/accept', 'POST', {
          token,
          password,
          name: 'Frontend test',
          login: 'front-' + suffix,
          email: user.email,
        })
      ).response.status,
      201,
    )
    await recipient.login('front-' + suffix)
    assert.deepEqual(
      (await recipient.call('/vps')).data.data.map((v: any) => v.id).sort(),
      viewerIds,
    )
    assert.equal(
      (
        await recipient.call('/auth/invitations/accept', 'POST', {
          token,
          password,
          name: 'Frontend test',
          login: 'front-' + suffix,
          email: user.email,
        })
      ).response.status,
      422,
    )
    const grant = (
      await admin.call('/memberships', 'POST', {
        userId: user.id,
        roleId: role.id,
        scope: { type: 'project', projectId: 'other' },
      })
    ).data
    assert.equal(
      (
        await admin.call('/memberships/' + grant.id, 'PUT', {
          userId: user.id,
          roleId: role.id,
          scope: { type: 'project', projectId: 'lectify' },
        })
      ).response.status,
      200,
    )
    // Create only a synthetic VPS; no real SSH or command is executed by mock.
    const added = await admin.call(
      '/vps',
      'POST',
      { name: 'front-' + suffix, ssh: { host: '192.0.2.90', password: 'synthetic-only' } },
      { 'Idempotency-Key': 'front-add-' + suffix },
    )
    assert.equal(added.response.status, 202)
    const onboard = await admin.operation(added.data)
    assert.equal(onboard.status, 'succeeded')
    const id = onboard.target.id
    let host = (await admin.call('/vps/' + id)).data.entities.vps[id]
    assert.equal(
      (await admin.call('/vps/' + id, 'PATCH', { maintenance: true }, { 'If-Match': '"999"' }))
        .response.status,
      412,
    )
    assert.equal(
      (
        await admin.call(
          '/vps/' + id,
          'PATCH',
          { maintenance: true },
          { 'If-Match': '"' + host.revision + '"' },
        )
      ).response.status,
      200,
    )
    assert.equal(
      (
        await admin.call(
          '/vps/' + id + '/connection',
          'PATCH',
          { username: 'root' },
          { 'If-Match': '"999"' },
        )
      ).response.status,
      412,
    )
    const cfg = (await admin.call('/vps/' + id + '/configuration')).data
    const configured = await admin.call(
      '/vps/' + id + '/configuration',
      'PUT',
      {
        packages: cfg.desired.spec.packages,
        ingress: cfg.desired.spec.ingress,
        terminalEnabled: true,
      },
      { 'If-Match': '"' + cfg.revision + '"', 'Idempotency-Key': 'front-config-' + suffix },
    )
    assert.equal(configured.response.status, 202)
    assert.equal((await admin.operation(configured.data)).status, 'succeeded')
    const ssh = await admin.call(
      '/vps/' + id + '/connection-checks',
      'POST',
      {},
      { 'Idempotency-Key': 'front-ssh-' + suffix },
    )
    const check = await admin.operation(ssh.data)
    assert.equal(
      (
        await admin.call('/vps/' + id + '/host-key-confirmations', 'POST', {
          challengeId: check.result.challengeId,
          fingerprint: check.result.presentedFingerprint,
        })
      ).response.status,
      200,
    )
    const agent = (await admin.call('/vps/' + id + '/agent')).data
    const checked = await admin.call(
      '/vps/' + id + '/agent/check',
      'POST',
      { version: agent.desiredVersion },
      { 'If-Match': '"' + agent.revision + '"', 'Idempotency-Key': 'front-agent-' + suffix },
    )
    assert.equal((await admin.operation(checked.data)).status, 'succeeded')
    const failed = await admin.call(
      '/vps/' + id + '/commands',
      'POST',
      { argv: ['mock-fail'] },
      { 'Idempotency-Key': 'front-fail-' + suffix },
    )
    const failure = await admin.operation(failed.data)
    assert.equal(failure.status, 'failed')
    assert.equal((await admin.call('/operations/' + failure.id + '/logs')).response.status, 200)
    const terminal = await admin.call('/terminal-sessions', 'POST', {
      vpsId: id,
      columns: 80,
      rows: 24,
    })
    assert.equal(terminal.response.status, 201)
    assert.ok(terminal.data.connectToken)
    assert.equal(
      (await admin.call('/terminal-sessions/' + terminal.data.data.id, 'DELETE')).response.status,
      204,
    )
    assert.equal(
      (await admin.call('/vps/' + id + '/project-bindings', 'PUT', { projectIds: ['lectify'] }))
        .response.status,
      200,
    )
    const plan = (await admin.call('/vps/' + id + '/detach-plans', 'POST', {})).data
    const detach = await admin.call(
      '/vps/' + id + '/detach',
      'POST',
      { planId: plan.planId, confirmName: 'front-' + suffix, instanceDisposition: 'retain' },
      { 'Idempotency-Key': 'front-detach-' + suffix },
    )
    assert.equal((await admin.operation(detach.data)).status, 'succeeded')
    assert.equal(
      (await admin.call('/vps/' + id)).data.entities.vps[id].preparationState,
      'unprepared',
    )
    assert.equal(
      (await admin.call('/vps/' + id + '/project-bindings', 'PUT', { projectIds: [] })).response
        .status,
      200,
    )
    assert.equal(
      (
        await recipient.call('/me/password', 'POST', {
          currentPassword: password,
          newPassword: 'ReplacementMock2026!',
        })
      ).response.status,
      204,
    )
    assert.equal((await recipient.call('/session')).response.status, 401)
    assert.equal((await viewer.call('/session', 'DELETE')).response.status, 204)
    assert.equal((await viewer.call('/session')).response.status, 401)
  },
)
