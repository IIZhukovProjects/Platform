import { createEffect, createEvent, createStore } from 'effector'
import { useStoreMap } from 'effector-react'
import { useCallback, useEffect, useId } from 'react'
import type { RequestOptions } from './client'
import { sessionExpired } from './client'
import { clearCache, commandFx } from './model'

type CommandState = { busy: boolean; error?: Error; result?: any }
const initial: CommandState = { busy: false }
type Intent = RequestOptions & { id: string; path: string; idempotent?: boolean | string }
const intents = new Map<string, { signature: string; key: string }>()
const active = new Map<string, number>()
let serial = 0
export const forgetCommand = createEvent<string>()
export const resetCommand = createEvent<string>()
export const intentFx = createEffect(async ({ id, path, idempotent, ...options }: Intent) => {
  const stamp = ++serial
  active.set(id, stamp)
  const scope = typeof idempotent === 'string' ? 'intent:' + idempotent : id
  const signature = JSON.stringify({ path, ...options })
  if (idempotent && intents.get(scope)?.signature !== signature)
    intents.set(scope, { signature, key: crypto.randomUUID() })
  const intent = idempotent ? intents.get(scope) : undefined
  const data = await commandFx({ path, ...options, idempotencyKey: intent?.key })
  if (intent && intents.get(scope) === intent) intents.delete(scope)
  return { stamp, data: data === undefined ? { completed: true } : data }
})
export const $commands = createStore<Record<string, CommandState>>({})
  .on(intentFx, (state, { id }) => ({ ...state, [id]: { busy: true } }))
  .on(intentFx.done, (state, { params, result }) =>
    active.get(params.id) !== result.stamp
      ? state
      : { ...state, [params.id]: { busy: false, result: result.data } },
  )
  .on(intentFx.fail, (state, { params, error }) =>
    !active.has(params.id) ? state : { ...state, [params.id]: { busy: false, error } },
  )
  .on(resetCommand, (state, id) => ({ ...state, [id]: initial }))
  .on(forgetCommand, (state, id) => {
    const next = { ...state }
    delete next[id]
    return next
  })
  .reset(clearCache, sessionExpired)
forgetCommand.watch((id) => {
  active.delete(id)
  intents.delete(id)
})
const clearIntents = () => {
  active.clear()
  intents.clear()
}
clearCache.watch(clearIntents)
sessionExpired.watch(clearIntents)
export async function runCommand(
  id: string,
  path: string,
  options: RequestOptions = {},
  idempotent: boolean | string = false,
) {
  if ($commands.getState()[id]?.busy) return undefined
  try {
    return (await intentFx({ id, path, ...options, idempotent })).data
  } catch {
    return undefined
  }
}
export function useCommand() {
  const id = useId()
  const state = useStoreMap({
    store: $commands,
    keys: [id],
    fn: (states, [key]) => states[key] ?? initial,
  })
  useEffect(
    () => () => {
      forgetCommand(id)
    },
    [id],
  )
  const run = useCallback(
    (path: string, options: RequestOptions = {}, idempotent: boolean | string = false) =>
      runCommand(id, path, options, idempotent),
    [id],
  )
  const reset = useCallback(() => resetCommand(id), [id])
  return { ...state, run, reset }
}
