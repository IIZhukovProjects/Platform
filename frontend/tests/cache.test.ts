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

import { PollingReads } from '../src/shared/api/polling'
class TestClock {
  at = 0
  visibleNow = true
  sequence = 0
  jobs = new Map<number, { at: number; run: () => void }>()
  now = () => this.at
  visible = () => this.visibleNow
  schedule = (run: () => void, delay: number) => {
    const id = ++this.sequence
    this.jobs.set(id, { at: this.at + delay, run })
    return () => {
      this.jobs.delete(id)
    }
  }
  tick(ms: number) {
    const end = this.at + ms
    for (;;) {
      const next = [...this.jobs]
        .filter(([, job]) => job.at <= end)
        .sort((a, b) => a[1].at - b[1].at)[0]
      if (!next) break
      this.jobs.delete(next[0])
      this.at = next[1].at
      next[1].run()
    }
    this.at = end
  }
}
const settle = async () => {
  for (let i = 0; i < 6; i++) await Promise.resolve()
}

test('subscribers share one URL timer and the remaining interval after unmount', async () => {
  const clock = new TestClock(),
    calls: string[] = []
  const reads = new PollingReads(async (path) => {
    calls.push(path)
  }, clock)
  const slow = reads.subscribe('/alerts', 30000)
  const fast = reads.subscribe('/alerts', 5000)
  await settle()
  assert.equal(calls.length, 1)
  assert.equal(clock.jobs.size, 1)
  clock.tick(5000)
  await settle()
  assert.equal(calls.length, 2)
  fast.close()
  clock.tick(29999)
  await settle()
  assert.equal(calls.length, 2)
  clock.tick(1)
  await settle()
  assert.equal(calls.length, 3)
  slow.close()
  assert.equal(clock.jobs.size, 0)
  clock.tick(60000)
  assert.equal(calls.length, 3)
})
test('changing a poll interval does not refetch immediately and slow reads do not overlap', async () => {
  const clock = new TestClock(),
    pending: (() => void)[] = []
  const reads = new PollingReads(() => new Promise<void>((resolve) => pending.push(resolve)), clock)
  const consumer = reads.subscribe('/delivery', 30000)
  consumer.interval(5000)
  clock.tick(60000)
  assert.equal(pending.length, 1)
  pending[0]()
  await settle()
  clock.tick(4999)
  assert.equal(pending.length, 1)
  clock.tick(1)
  assert.equal(pending.length, 2)
  consumer.close()
  pending[1]()
  await settle()
  assert.equal(clock.jobs.size, 0)
})
test('background documents skip polling and resume without a tight timer loop', async () => {
  const clock = new TestClock()
  let calls = 0
  const reads = new PollingReads(async () => {
    calls++
  }, clock)
  const consumer = reads.subscribe('/status', 5000)
  await settle()
  clock.visibleNow = false
  clock.tick(15000)
  await settle()
  assert.equal(calls, 1)
  assert.equal(clock.jobs.size, 1)
  clock.visibleNow = true
  clock.tick(5000)
  await settle()
  assert.equal(calls, 2)
  consumer.close()
})
test('invalidation supersedes a pending poll; session clear never revives old timers', async () => {
  const clock = new TestClock(),
    pending: (() => void)[] = []
  const reads = new PollingReads(() => new Promise<void>((resolve) => pending.push(resolve)), clock)
  const old = reads.subscribe('/protected', 5000)
  reads.refreshAll()
  assert.equal(pending.length, 2)
  pending[1]()
  await settle()
  assert.equal(clock.jobs.size, 1)
  pending[0]()
  await settle()
  assert.equal(clock.jobs.size, 1)
  reads.clear()
  assert.equal(clock.jobs.size, 0)
  const current = reads.subscribe('/protected', 5000)
  old.close()
  pending[2]()
  await settle()
  assert.equal(clock.jobs.size, 1)
  current.close()
})
test('a remounted resource rechecks the server instead of reusing an old authorized read', async () => {
  const clock = new TestClock()
  let calls = 0
  const reads = new PollingReads(async () => {
    calls++
  }, clock)
  const first = reads.subscribe('/protected', 0)
  await settle()
  first.close()
  const second = reads.subscribe('/protected', 0)
  await settle()
  assert.equal(calls, 2)
  second.close()
})

test('pure browser read jobs keep metadata stable; writes still invalidate by default', async () => {
  const before = $version.getState()
  globalThis.fetch = async () =>
    Response.json({ id: 'read-job', status: 'queued' }, { status: 202 })
  await commandFx({
    path: '/data-resources/db/introspections',
    method: 'POST',
    body: {},
    invalidate: false,
  })
  assert.equal($version.getState(), before)
  await commandFx({ path: '/data-resources/db/row-mutations', method: 'POST', body: {} })
  assert.equal($version.getState(), before + 1)
})

test('background retries keep the previous error and data visible until recovery', async () => {
  globalThis.fetch = async () => Response.json({ revision: 1 })
  await loadResource('/stable-widget')
  globalThis.fetch = async () => Response.json({ detail: 'Unavailable' }, { status: 503 })
  await loadResource('/stable-widget').catch(() => {})
  const previous = $responses.getState()['/stable-widget']
  let recover!: (response: Response) => void
  globalThis.fetch = () =>
    new Promise((resolve) => {
      recover = resolve
    })
  const retry = loadResource('/stable-widget')
  const pending = $responses.getState()['/stable-widget']
  assert.equal(pending.error, previous.error)
  assert.deepEqual(pending.data, { revision: 1 })
  assert.equal(pending.loading, true)
  recover(Response.json({ revision: 2 }))
  await retry
  assert.equal($responses.getState()['/stable-widget'].error, undefined)
  assert.deepEqual($responses.getState()['/stable-widget'].data, { revision: 2 })
})
