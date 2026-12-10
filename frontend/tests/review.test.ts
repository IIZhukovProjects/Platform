import { afterEach, test } from 'node:test'
import assert from 'node:assert/strict'
import { request, setCsrf } from '../src/shared/api/client'
import { clearCache, commandFx, $version } from '../src/shared/api/model'
// Register the actual role-write and permission-denial bootstrap observers.
import { signedOut } from '../src/entities/session/model'

const original = globalThis.fetch
const bootstrap = () =>
  Response.json({
    session: { csrfToken: 'review-csrf', permissions: [] },
    scopedPermissions: [],
  })
const settled = () => new Promise<void>((done) => setImmediate(done))
afterEach(() => {
  globalThis.fetch = original
  signedOut()
  clearCache()
  setCsrf()
})

test('read-job invalidation option stays client-only and preserves CSRF/cookie/intent headers', async () => {
  let captured: RequestInit | undefined
  globalThis.fetch = async (_, options) => {
    captured = options
    return Response.json({ id: 'read-job' }, { status: 202 })
  }
  setCsrf('review-csrf')
  await request('/data-resources/db/introspections', {
    method: 'POST',
    body: { schema: 'public' },
    invalidate: false,
    revision: 3,
    idempotencyKey: 'review-intent',
  })
  assert.deepEqual(JSON.parse(captured!.body as string), { schema: 'public' })
  assert.equal('invalidate' in captured!, false)
  assert.equal(captured!.credentials, 'same-origin')
  assert.equal(captured!.cache, 'no-store')
  const headers = new Headers(captured!.headers)
  assert.equal(headers.get('X-CSRF-Token'), 'review-csrf')
  assert.equal(headers.get('If-Match'), '"3"')
  assert.equal(headers.get('Idempotency-Key'), 'review-intent')
})

test('successful role writes still invalidate metadata and refresh current session permissions', async () => {
  let bootstraps = 0
  globalThis.fetch = async (input) => {
    if (String(input).endsWith('/bootstrap')) {
      bootstraps++
      return bootstrap()
    }
    return Response.json({ id: 'role' })
  }
  const before = $version.getState()
  await commandFx({ path: '/roles/role', method: 'PUT', body: { permissions: ['vps.read'] } })
  await settled()
  assert.equal($version.getState(), before + 1)
  assert.equal(bootstraps, 1)
})

test('a forbidden read job remains an error and refreshes permissions despite metadata opt-out', async () => {
  let bootstraps = 0
  globalThis.fetch = async (input) => {
    if (String(input).endsWith('/bootstrap')) {
      bootstraps++
      return bootstrap()
    }
    return Response.json(
      { error: { code: 'FORBIDDEN', message: 'Access revoked' } },
      { status: 403 },
    )
  }
  const before = $version.getState()
  await assert.rejects(
    commandFx({
      path: '/data-resources/db/introspections',
      method: 'POST',
      body: {},
      invalidate: false,
    }),
    (error: unknown) => error instanceof Error && error.message === 'Access revoked',
  )
  await settled()
  assert.equal($version.getState(), before)
  assert.equal(bootstraps, 1)
})
