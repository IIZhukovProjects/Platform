import { test } from 'node:test'
import assert from 'node:assert/strict'
import { createSecretValue } from '../src/features/secret-value/model'
import { $responses, clearCache } from '../src/shared/api/model'
import { $commands } from '../src/shared/api/commands'
import { sessionExpired, setCsrf } from '../src/shared/api/client'

test('reveal is transient; late response cannot restore a closed card; no shared cache plaintext', async () => {
  const original = globalThis.fetch
  const vault = createSecretValue()
  let resolve!: (response: Response) => void
  try {
    globalThis.fetch = async () =>
      new Promise<Response>((done) => {
        resolve = done
      })
    const pending = vault.reveal('/secrets/test')
    vault.clear()
    resolve(new Response(JSON.stringify({ value: 'synthetic-late', version: 1 })))
    await pending
    assert.equal(vault.$value.getState(), null)
    globalThis.fetch = async () =>
      new Response(JSON.stringify({ value: 'synthetic-current', version: 2 }))
    await vault.reveal('/secrets/test', 2)
    assert.equal(vault.$value.getState()?.value, 'synthetic-current')
    assert.ok(
      !JSON.stringify([$responses.getState(), $commands.getState()]).includes('synthetic-current'),
    )
    sessionExpired()
    assert.equal(vault.$value.getState(), null)
    await vault.reveal('/secrets/test')
    clearCache()
    assert.equal(vault.$value.getState(), null)
    await vault.reveal('/secrets/test')
    vault.dispose()
    assert.equal(vault.$value.getState(), null)
  } finally {
    vault.dispose()
    globalThis.fetch = original
  }
})
test('sensitive writes use CSRF/revision and preserve an honest error without shared command body', async () => {
  const original = globalThis.fetch,
    vault = createSecretValue()
  setCsrf('csrf-test')
  try {
    globalThis.fetch = async (_url, opts) => {
      const headers = new Headers(opts?.headers)
      assert.equal(headers.get('X-CSRF-Token'), 'csrf-test')
      assert.equal(headers.get('If-Match'), '"3"')
      assert.equal(opts?.credentials, 'same-origin')
      assert.deepEqual(JSON.parse(String(opts?.body)), { value: 'synthetic-write' })
      return new Response(JSON.stringify({ detail: 'Secret changed; reload before editing' }), {
        status: 412,
      })
    }
    assert.equal(await vault.save('/secrets/test', 'PATCH', { value: 'synthetic-write' }, 3), false)
    assert.equal(vault.$value.getState(), null)
    assert.ok(vault.$error.getState())
    assert.ok(
      !JSON.stringify([$responses.getState(), $commands.getState()]).includes('synthetic-write'),
    )
  } finally {
    vault.dispose()
    globalThis.fetch = original
    setCsrf(undefined)
  }
})
