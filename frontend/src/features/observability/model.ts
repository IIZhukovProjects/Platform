import { createEffect, createEvent, createStore } from 'effector'
import { request, sessionExpired } from '../../shared/api/client'
import { clearCache } from '../../shared/api/model'

export interface GrafanaCredentials {
  url: string
  username: string
  password: string
}
// Each mounted reveal owns its own non-serializable store. Plaintext bypasses
// shared request caches and command telemetry, including effect result payloads.
export function createGrafanaReveal() {
  const changed = createEvent<GrafanaCredentials | null>()
  const failed = createEvent<Error | null>()
  const $credentials = createStore<GrafanaCredentials | null>(null, { serialize: 'ignore' }).on(
    changed,
    (_, value) => value,
  )
  const $error = createStore<Error | null>(null).on(failed, (_, value) => value)
  let epoch = 0
  let controller: AbortController | undefined
  const clear = () => {
    epoch++
    controller?.abort()
    changed(null)
    failed(null)
  }
  const offCache = clearCache.watch(clear)
  const offSession = sessionExpired.watch(clear)
  const fetchFx = createEffect(async (path: string) => {
    clear()
    const current = epoch
    controller = new AbortController()
    try {
      const result = await request<GrafanaCredentials>(path, {
        method: 'POST',
        signal: controller.signal,
      })
      if (epoch === current) changed(result)
    } catch (error) {
      if (epoch === current && error instanceof Error && error.name !== 'AbortError') failed(error)
    }
  })
  return {
    $credentials,
    $error,
    $pending: fetchFx.pending,
    clear,
    reveal(path: string) {
      if (!fetchFx.pending.getState()) void fetchFx(path)
    },
    dispose() {
      clear()
      offCache()
      offSession()
    },
  }
}
export function logsInterval(start: string, end: string) {
  const from = Date.parse(start),
    to = Date.parse(end)
  if (
    !Number.isFinite(from) ||
    !Number.isFinite(to) ||
    from < 0 ||
    to <= from ||
    to - from > 3600000
  )
    throw new Error('Для логов выберите интервал до одного часа.')
  return { start: from * 1000000, end: to * 1000000 }
}
export function metricsInterval(start: string, end: string, step: number) {
  const from = Math.floor(Date.parse(start) / 1000),
    to = Math.floor(Date.parse(end) / 1000)
  if (
    !Number.isFinite(from) ||
    !Number.isFinite(to) ||
    from < 0 ||
    to <= from ||
    to - from > 86400 ||
    step < 1 ||
    step > 86400 ||
    Math.floor((to - from) / step) + 1 > 1000
  )
    throw new Error(
      'Для метрик допустимы 24 часа и до 1000 точек на ряд. Увеличьте шаг или сократите интервал.',
    )
  return { start: from, end: to, step }
}

export const backupRemembered = createEvent<{ zoneId: string; operationId: string }>()
export const $zoneBackups = createStore<{ zoneId: string; operationId: string }[]>([])
  .on(backupRemembered, (items, item) =>
    [item, ...items.filter((old) => old.operationId !== item.operationId)].slice(0, 40),
  )
  .reset(clearCache, sessionExpired)
