import { createEffect, createEvent, createStore } from 'effector'
import { request, sessionExpired } from '../../shared/api/client'
import { clearCache, invalidate } from '../../shared/api/model'

// One transient instance per mounted card/form. Plaintext never enters shared
// command/cache effects, their parameters/results, persistence or diagnostics.
export function createSecretValue() {
  const changed = createEvent<{ value: string; version: number } | null>()
  const failed = createEvent<Error | null>()
  const $value = createStore<{ value: string; version: number } | null>(null, {
    serialize: 'ignore',
  }).on(changed, (_, value) => value)
  const $error = createStore<Error | null>(null).on(failed, (_, error) => error)
  let epoch = 0
  let controller: AbortController | undefined
  const clear = () => {
    epoch++
    controller?.abort()
    controller = undefined
    changed(null)
    failed(null)
  }
  const offCache = clearCache.watch(clear),
    offSession = sessionExpired.watch(clear)
  // Closure holds the request only until completion. Effect telemetry contains void.
  const runFx = createEffect(async (task: () => Promise<void>) => {
    await task()
  })
  async function reveal(path: string, version?: number) {
    if (runFx.pending.getState()) return
    clear()
    const stamp = epoch,
      current = new AbortController()
    controller = current
    try {
      await runFx(async () => {
        const result = await request<{ value: string; version: number }>(path + '/reveal', {
          method: 'POST',
          body: { version },
          signal: current.signal,
        })
        if (epoch === stamp) {
          changed(result)
          invalidate()
        }
      })
    } catch (e) {
      if (epoch === stamp && e instanceof Error && e.name !== 'AbortError') failed(e)
    }
  }
  async function save(path: string, method: string, body: unknown, revision?: number) {
    if (runFx.pending.getState()) return false
    clear()
    const stamp = epoch,
      current = new AbortController()
    controller = current
    let ok = false
    try {
      await runFx(async () => {
        await request(path, { method, body, revision, signal: current.signal })
        if (epoch === stamp) {
          ok = true
          invalidate()
        }
      })
    } catch (e) {
      if (epoch === stamp && e instanceof Error && e.name !== 'AbortError') failed(e)
    }
    // A cancelled HTTP write may already have reached the server. Re-read metadata.
    if (epoch !== stamp) invalidate()
    return ok
  }
  return {
    $value,
    $error,
    $pending: runFx.pending,
    clear,
    reveal,
    save,
    dispose() {
      clear()
      offCache()
      offSession()
    },
  }
}
