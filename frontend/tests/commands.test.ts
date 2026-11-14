import { test, afterEach } from 'node:test'
import assert from 'node:assert/strict'
import { runCommand, forgetCommand, $commands } from '../src/shared/api/commands'
const originalFetch = globalThis.fetch
afterEach(() => {
  globalThis.fetch = originalFetch
  forgetCommand('test')
})
test('one intent retains Idempotency-Key across a transport retry', async () => {
  const keys: (string | null)[] = []
  globalThis.fetch = async (_, init) => {
    keys.push(new Headers(init?.headers).get('Idempotency-Key'))
    if (keys.length === 1) throw new TypeError('offline')
    return Response.json({ accepted: true })
  }
  assert.equal(
    await runCommand('test', '/vps', { method: 'POST', body: { name: 'demo' } }, true),
    undefined,
  )
  assert.ok($commands.getState().test.error)
  assert.deepEqual(
    await runCommand('test', '/vps', { method: 'POST', body: { name: 'demo' } }, true),
    { accepted: true },
  )
  assert.ok(keys[0])
  assert.equal(keys[0], keys[1])
  assert.equal($commands.getState().test.error, undefined)
})
test('editing a failed intent replaces its key', async () => {
  const keys: (string | null)[] = []
  globalThis.fetch = async (_, init) => {
    keys.push(new Headers(init?.headers).get('Idempotency-Key'))
    return Response.json({ detail: 'Conflict' }, { status: 409 })
  }
  await runCommand('test', '/vps', { method: 'POST', body: { name: 'first' } }, true)
  await runCommand('test', '/vps', { method: 'POST', body: { name: 'second' } }, true)
  assert.notEqual(keys[0], keys[1])
})
test('a double submit is suppressed while its effect is pending', async () => {
  let resolve!: (r: Response) => void,
    calls = 0
  globalThis.fetch = () => {
    calls++
    return new Promise((r) => (resolve = r))
  }
  const first = runCommand('test', '/vps', { method: 'POST', body: {} }, true)
  assert.equal(await runCommand('test', '/vps', { method: 'POST', body: {} }, true), undefined)
  assert.equal(calls, 1)
  resolve(Response.json({ id: 'operation' }))
  await first
  assert.equal($commands.getState().test.busy, false)
})
test('unmounted form cannot be resurrected by a late successful write', async () => {
  let resolve!: (r: Response) => void
  globalThis.fetch = () => new Promise((r) => (resolve = r))
  const pending = runCommand('test', '/vps', { method: 'POST', body: {} }, true)
  forgetCommand('test')
  resolve(Response.json({ url: 'one-time-token' }))
  await pending
  assert.equal($commands.getState().test, undefined)
})

test('a delivery retry keeps its key after leaving and reopening the screen', async () => {
  const keys: (string | null)[] = []
  globalThis.fetch = async (_, init) => {
    keys.push(new Headers(init?.headers).get('Idempotency-Key'))
    if (keys.length === 1) throw new TypeError('connection lost after submission')
    return Response.json({ id: 'same-operation' })
  }
  const path = '/applications/app/builds'
  await runCommand('test', path, { method: 'POST' }, 'delivery:build:app')
  forgetCommand('test')
  await runCommand('new-screen', path, { method: 'POST' }, 'delivery:build:app')
  await runCommand('new-screen', path, { method: 'POST' }, 'delivery:build:app')
  forgetCommand('new-screen')
  assert.ok(keys[0])
  assert.equal(keys[0], keys[1])
  assert.notEqual(keys[1], keys[2])
})
