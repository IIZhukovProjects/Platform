import { test, afterEach } from 'node:test'
import assert from 'node:assert/strict'
import { request, setCsrf, ApiError, sessionExpired } from '../src/shared/api/client'
import { allows } from '../src/entities/session/model'
import { values, single, type Bootstrap } from '../src/shared/api/types'
const originalFetch = globalThis.fetch
afterEach(() => {
  globalThis.fetch = originalFetch
  setCsrf()
})

test('mutations include cookie credentials, CSRF, quoted revision and stable intent key', async () => {
  let url = '',
    init: RequestInit | undefined
  globalThis.fetch = async (input, options) => {
    url = String(input)
    init = options
    return Response.json({ id: 'x' })
  }
  setCsrf('csrf-test')
  await request('/vps/x', {
    method: 'PATCH',
    body: { name: 'new' },
    revision: 7,
    idempotencyKey: 'intent-1',
  })
  const headers = new Headers(init!.headers)
  assert.equal(url, '/api/v1/vps/x')
  assert.equal(init!.credentials, 'same-origin')
  assert.equal(init!.cache, 'no-store')
  assert.equal(headers.get('X-CSRF-Token'), 'csrf-test')
  assert.equal(headers.get('If-Match'), '"7"')
  assert.equal(headers.get('Idempotency-Key'), 'intent-1')
})
test('204 is a successful empty result, never parsed as JSON', async () => {
  globalThis.fetch = async () => new Response(null, { status: 204 })
  assert.equal(await request('/session', { method: 'DELETE' }), undefined)
})
test('normalized entity collections follow refs and handle missing entities', () => {
  const data = {
    data: [
      { type: 'vps', id: 'b' },
      { type: 'vps', id: 'missing' },
      { type: 'vps', id: 'a' },
    ],
    entities: { vps: { a: { id: 'a' }, b: { id: 'b' } } },
  }
  assert.deepEqual(values(data, 'vps'), [{ id: 'b' }, { id: 'a' }])
  assert.equal(single(data, 'vps')?.id, 'b')
})
test('412 preserves code, field errors and request ID', async () => {
  globalThis.fetch = async () =>
    Response.json(
      {
        error: {
          code: 'REVISION_MISMATCH',
          message: 'Changed',
          fieldErrors: [{ path: 'name', message: 'invalid' }],
        },
        meta: { requestId: 'req-1' },
      },
      { status: 412 },
    )
  await assert.rejects(
    request('/vps/x'),
    (e: unknown) =>
      e instanceof ApiError &&
      e.status === 412 &&
      e.fields[0].path === 'name' &&
      e.requestId === 'req-1',
  )
})
test('FastAPI validation errors and plain detail errors are readable', async () => {
  globalThis.fetch = async () =>
    Response.json({ detail: [{ loc: ['body', 'port'], msg: 'Invalid port' }] }, { status: 422 })
  await assert.rejects(
    request('/vps'),
    (e: unknown) => e instanceof ApiError && e.fields[0].path === 'body.port',
  )
  globalThis.fetch = async () => Response.json({ detail: 'Forbidden' }, { status: 403 })
  await assert.rejects(request('/vps'), /Forbidden/)
})
test('expired protected session emits expiry; a bad login does not', async () => {
  let n = 0
  const sub = sessionExpired.watch(() => n++)
  globalThis.fetch = async () =>
    Response.json({ error: { message: 'Invalid credentials' } }, { status: 401 })
  await request('/auth/login', { method: 'POST' }).catch(() => {})
  assert.equal(n, 0)
  await request('/session').catch(() => {})
  assert.equal(n, 1)
  sub.unsubscribe()
})
test('network and non-JSON server responses never report success', async () => {
  globalThis.fetch = async () => {
    throw new TypeError('offline')
  }
  await assert.rejects(
    request('/vps'),
    (e: unknown) => e instanceof ApiError && e.code === 'NETWORK_ERROR',
  )
  globalThis.fetch = async () => new Response('<html>gateway error</html>', { status: 502 })
  await assert.rejects(request('/vps'), (e: unknown) => e instanceof ApiError && e.status === 502)
  globalThis.fetch = async () => new Response('<html>not the API</html>')
  await assert.rejects(
    request('/vps'),
    (e: unknown) => e instanceof ApiError && e.code === 'INVALID_RESPONSE',
  )
})
test('invitation list normalizes snake_case and Unix dates', async () => {
  globalThis.fetch = async () =>
    Response.json([
      { id: 'i', user_id: 'u', expires_at: 1700000000, consumed_at: null, revoked: false },
    ])
  const data = await request<any[]>('/invitations')
  assert.equal(data[0].userId, 'u')
  assert.equal(data[0].expiresAt, '2023-11-14T22:13:20.000Z')
  assert.equal(data[0].consumedAt, null)
})
test('project permission never grants a platform-only action', () => {
  const session = {
    session: { permissions: [] },
    scopedPermissions: [
      { scope: 'project', projectId: 'demo', permissions: ['vps.read', 'vps.metrics.read'] },
    ],
  } as unknown as Bootstrap
  assert.equal(allows(session, 'vps.read', ['demo']), true)
  assert.equal(allows(session, 'vps.read', ['other']), false)
  assert.equal(allows(session, 'vps.read', []), false)
  assert.equal(allows(session, 'vps.command'), false)
  assert.equal(
    allows({ ...session, session: { ...session.session, permissions: ['*'] } }, 'vps.command', []),
    true,
  )
})

test('a late 401 from the previous login cannot expire the new session', async () => {
  let resolve!: (r: Response) => void,
    expired = 0
  const sub = sessionExpired.watch(() => expired++)
  globalThis.fetch = () => new Promise((r) => (resolve = r))
  setCsrf('old-session')
  const pending = request('/session').catch(() => {})
  setCsrf('new-session')
  resolve(Response.json({ detail: 'Old session expired' }, { status: 401 }))
  await pending
  assert.equal(expired, 0)
  sub.unsubscribe()
})

test('API transport refuses redirects and paths outside the API boundary', async () => {
  let calls = 0
  globalThis.fetch = async (_url, options) => {
    calls++
    assert.equal(options?.redirect, 'error')
    return Response.json({})
  }
  await request('/projects')
  for (const path of [
    '//outside.test',
    '/../../outside',
    '/%2e%2e/%2e%2e/outside',
    '/projects#fragment',
    '/projects\\outside',
  ])
    await assert.rejects(request(path))
  assert.equal(calls, 1)
})

test('decommission conflict keeps the blocking infrastructure job ID', async () => {
  const operationId = 'dij_' + '1'.repeat(32)
  globalThis.fetch = async () =>
    Response.json({ error: { code: 'CONFLICT', message: 'Blocked', operationId } }, { status: 409 })
  await assert.rejects(
    request('/data-clusters/one/decommission', { method: 'POST' }),
    (error: unknown) => error instanceof ApiError && error.operationId === operationId,
  )
})
