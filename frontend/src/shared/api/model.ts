import { createEffect, createEvent, createStore } from 'effector'
import { useUnit } from 'effector-react'
import { useEffect } from 'react'
import { ApiError, request, sessionExpired, type RequestOptions } from './client'

type Entry = { data?: unknown; error?: Error; loading: boolean }
export const invalidate = createEvent()
export const clearCache = createEvent()
export const discardResponse = createEvent<string>()
export const $version = createStore(0).on(invalidate, (v) => v + 1)
// Data is keyed by the complete request URL; responses from another route never replace it.
let epoch = 0,
  serial = 0
const latest = new Map<string, number>()
const failures = new WeakMap<Error, { epoch: number; stamp: number }>()
const controllers = new Map<string, AbortController>()
const resetRequests = () => {
  epoch++
  latest.clear()
  for (const c of controllers.values()) c.abort()
  controllers.clear()
}
clearCache.watch(resetRequests)
sessionExpired.watch(resetRequests)
discardResponse.watch((path) => {
  latest.delete(path)
  controllers.get(path)?.abort()
  controllers.delete(path)
})
export const loadFx = createEffect(async (path: string) => {
  controllers.get(path)?.abort()
  const controller = new AbortController(),
    requestEpoch = epoch,
    stamp = ++serial
  controllers.set(path, controller)
  latest.set(path, stamp)
  let data: unknown
  try {
    data = await request<unknown>(path, { signal: controller.signal })
  } catch (error) {
    if (error instanceof Error) failures.set(error, { epoch: requestEpoch, stamp })
    throw error
  }
  if (controllers.get(path) === controller) controllers.delete(path)
  return { data, epoch: requestEpoch, stamp }
})
export const $responses = createStore<Record<string, Entry>>({})
  .on(loadFx, (state, path) => ({
    ...state,
    [path]: { ...state[path], error: undefined, loading: true },
  }))
  .on(loadFx.done, (state, { params, result }) =>
    result.epoch !== epoch || latest.get(params) !== result.stamp
      ? state
      : { ...state, [params]: { data: result.data, loading: false } },
  )
  .on(loadFx.fail, (state, { params, error }) =>
    error.name === 'AbortError' ||
    failures.get(error)?.epoch !== epoch ||
    failures.get(error)?.stamp !== latest.get(params)
      ? state
      : {
          ...state,
          [params]: {
            ...(error instanceof ApiError && [401, 403, 404].includes(error.status)
              ? {}
              : state[params]),
            loading: false,
            error,
          },
        },
  )
  .on(discardResponse, (state, path) => {
    const next = { ...state }
    delete next[path]
    return next
  })
  .reset(clearCache, sessionExpired)
export const commandFx = createEffect(
  async ({ path, ...options }: RequestOptions & { path: string }) => request<any>(path, options),
)
// Only completed server writes invalidate reads. Failed commands never show a success.
commandFx.done.watch(() => invalidate())
export function useResource<T>(path: string | null, interval = 0) {
  const [entries, version] = useUnit([$responses, $version])
  useEffect(() => {
    if (path) void loadFx(path).catch(() => {})
  }, [path, version])
  useEffect(() => {
    if (!path || !interval) return
    const id = window.setInterval(() => {
      if (!document.hidden) void loadFx(path).catch(() => {})
    }, interval)
    return () => clearInterval(id)
  }, [path, interval])
  const entry = path ? entries[path] : undefined
  return {
    data: entry?.data as T | undefined,
    error: entry?.error,
    loading: !!path && (!entry || entry.loading),
    reload: () => path && loadFx(path).catch(() => {}),
  }
}
export function errorText(error: unknown) {
  return error instanceof Error ? error.message : 'Не удалось выполнить запрос'
}
export function isRevisionError(error: unknown) {
  return error instanceof ApiError && error.status === 412
}
