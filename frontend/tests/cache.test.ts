import { test, afterEach } from 'node:test'
import assert from 'node:assert/strict'
import {
  clearCache,
  loadFx,
  $responses,
  commandFx,
  $version,
  discardResponse,
  loadResource,
  invalidate,
} from '../src/shared/api/model'
const originalFetch = globalThis.fetch
afterEach(() => {
  globalThis.fetch = originalFetch
  clearCache()
})
test('responses from an old signed-out session cannot repopulate cache', async () => {
  let resolve!: (r: Response) => void
  globalThis.fetch = () =>
    new Promise((r) => {
      resolve = r
    })
  const pending = loadFx('/vps')
  clearCache()
  resolve(Response.json({ secret: 'old user' }))
  await pending
  assert.deepEqual($responses.getState(), {})
})
test('late older response cannot replace the latest request', async () => {
  const resolvers: ((r: Response) => void)[] = []
  globalThis.fetch = () => new Promise((r) => resolvers.push(r))
  const first = loadFx('/vps'),
    second = loadFx('/vps')
  resolvers[1](Response.json({ revision: 2 }))
  await second
  resolvers[0](Response.json({ revision: 1 }))
  await first
  assert.deepEqual($responses.getState()['/vps'].data, { revision: 2 })
})
test('failed mutation does not invalidate data as a successful write', async () => {
  const before = $version.getState()
  globalThis.fetch = async () => Response.json({ detail: 'Conflict' }, { status: 409 })
  await commandFx({ path: '/invitations', method: 'POST', body: {} }).catch(() => {})
  assert.equal($version.getState(), before)
  globalThis.fetch = async () => new Response(null, { status: 204 })
  await commandFx({ path: '/invitations/i', method: 'DELETE' })
  assert.equal($version.getState(), before + 1)
})

test('late failed request cannot flag a newer successful read as failed', async () => {
  let reject!: (reason: unknown) => void,
    resolve!: (r: Response) => void,
    calls = 0
  globalThis.fetch = () =>
    ++calls === 1 ? new Promise((_, no) => (reject = no)) : new Promise((ok) => (resolve = ok))
  const old = loadFx('/vps').catch(() => {}),
    fresh = loadFx('/vps')
  resolve(Response.json({ revision: 3 }))
  await fresh
  reject(new TypeError('old connection failed'))
  await old
  assert.equal($responses.getState()['/vps'].error, undefined)
  assert.deepEqual($responses.getState()['/vps'].data, { revision: 3 })
})

test('consumed log pages are removed and cannot be repopulated by a late read', async () => {
  let resolve!: (r: Response) => void
  globalThis.fetch = () => new Promise((r) => (resolve = r))
  const pending = loadFx('/operations/x/logs?cursor=0')
  discardResponse('/operations/x/logs?cursor=0')
  resolve(Response.json({ data: 'old chunk', nextCursor: 9 }))
  await pending
  assert.equal($responses.getState()['/operations/x/logs?cursor=0'], undefined)
})

test('revoked access and deleted resources remove previously cached records', async () => {
  for (const status of [403, 404]) {
    clearCache()
    globalThis.fetch = async () => Response.json({ name: 'previously authorized' })
    await loadFx('/projects/protected')
    globalThis.fetch = async () => Response.json({ detail: 'Access unavailable' }, { status })
    await loadFx('/projects/protected').catch(() => {})
    assert.equal($responses.getState()['/projects/protected'].data, undefined)
    assert.ok($responses.getState()['/projects/protected'].error)
  }
})

test('mounted consumers share the same in-flight resource read', async () => {
  let resolve!: (response: Response) => void
  let calls = 0
  globalThis.fetch = () => {
    calls++
    return new Promise((ok) => (resolve = ok))
  }
  const first = loadResource('/vps')
  const second = loadResource('/vps')
  assert.equal(first, second)
  assert.equal(calls, 1)
  resolve(Response.json({ revision: 1 }))
  await Promise.all([first, second])
  assert.deepEqual($responses.getState()['/vps'].data, { revision: 1 })
})

test('invalidation supersedes a shared read made before a write', async () => {
  const resolvers: ((response: Response) => void)[] = []
  globalThis.fetch = () => new Promise((ok) => resolvers.push(ok))
  const old = loadResource('/vps')
  invalidate()
  const fresh = loadResource('/vps')
  assert.notEqual(old, fresh)
  resolvers[1](Response.json({ revision: 2 }))
  await fresh
  resolvers[0](Response.json({ revision: 1 }))
  await old
  assert.deepEqual($responses.getState()['/vps'].data, { revision: 2 })
})

test('session reset never shares an earlier session resource read', async () => {
  const resolvers: ((response: Response) => void)[] = []
  globalThis.fetch = () => new Promise((ok) => resolvers.push(ok))
  const old = loadResource('/vps')
  clearCache()
  const fresh = loadResource('/vps')
  assert.notEqual(old, fresh)
  resolvers[1](Response.json({ name: 'new session' }))
  await fresh
  resolvers[0](Response.json({ name: 'old session' }))
  await old
  assert.deepEqual($responses.getState()['/vps'].data, { name: 'new session' })
})

test('a transient refresh error retains data and a retry starts a new read', async () => {
  let calls = 0
  globalThis.fetch = async () => {
    calls++
    return calls === 2
      ? Response.json({ detail: 'Temporarily unavailable' }, { status: 503 })
      : Response.json({ revision: calls })
  }
  await loadResource('/vps')
  await loadResource('/vps').catch(() => {})
  assert.deepEqual($responses.getState()['/vps'].data, { revision: 1 })
  assert.ok($responses.getState()['/vps'].error)
  await loadResource('/vps')
  assert.deepEqual($responses.getState()['/vps'].data, { revision: 3 })
  assert.equal($responses.getState()['/vps'].error, undefined)
})
