import { test } from 'node:test'
import assert from 'node:assert/strict'
import {
  createGrafanaReveal,
  logsInterval,
  metricsInterval,
} from '../src/features/observability/model'
import { $responses, clearCache } from '../src/shared/api/model'
import { $commands } from '../src/shared/api/commands'

test('query intervals enforce API units and bounds', () => {
  const start = '2026-11-12T00:00:00Z',
    end = '2026-11-12T01:00:00Z'
  assert.equal(logsInterval(start, end).end - logsInterval(start, end).start, 3600000000000)
  assert.equal(metricsInterval(start, end, 60).end - metricsInterval(start, end, 60).start, 3600)
  assert.throws(() => logsInterval(start, '2026-11-12T02:00:00Z'))
  assert.throws(() => metricsInterval(start, end, 1))
  assert.throws(() => metricsInterval(start, '2026-11-14T00:00:00Z', 3600))
})
test('Grafana plaintext never enters shared command/cache state and late response cannot reopen a closed reveal', async () => {
  const original = globalThis.fetch,
    model = createGrafanaReveal()
  let resolve!: (r: Response) => void
  try {
    globalThis.fetch = async () =>
      new Promise<Response>((done) => {
        resolve = done
      })
    model.reveal('/test-grafana')
    model.clear()
    resolve(
      new Response(
        JSON.stringify({ url: 'http://10.0.0.1', username: 'admin', password: 'synthetic-late' }),
      ),
    )
    await new Promise((done) => setTimeout(done, 0))
    assert.equal(model.$credentials.getState(), null)
    globalThis.fetch = async () =>
      new Response(
        JSON.stringify({
          url: 'http://10.0.0.1',
          username: 'admin',
          password: 'synthetic-current',
        }),
      )
    model.reveal('/test-grafana')
    await new Promise((done) => setTimeout(done, 0))
    assert.equal(model.$credentials.getState()?.username, 'admin')
    assert.ok(
      !JSON.stringify([$responses.getState(), $commands.getState()]).includes('synthetic-current'),
    )
    clearCache()
    assert.equal(model.$credentials.getState(), null)
  } finally {
    model.dispose()
    globalThis.fetch = original
  }
})

// Telegram channel rendering and controls are exercised in browser/gravity.spec.ts.
