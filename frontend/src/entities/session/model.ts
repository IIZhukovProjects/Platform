import { createEffect, createEvent, createStore, sample } from 'effector'
import {
  request,
  setCsrf,
  sessionExpired,
  permissionsChanged,
  mockDetected,
} from '../../shared/api/client'
import { commandFx, clearCache } from '../../shared/api/model'
import type { Bootstrap } from '../../shared/api/types'
let authEpoch = 0
let bootstrapController: AbortController | undefined
export const bootstrapFx = createEffect(async () => {
  bootstrapController?.abort()
  const controller = new AbortController(),
    epoch = authEpoch
  bootstrapController = controller
  const value = await request<Bootstrap>('/bootstrap', { signal: controller.signal })
  if (epoch !== authEpoch) throw new DOMException('Session changed', 'AbortError')
  return value
})
export const loginFx = createEffect((body: { login: string; password: string }) =>
  request<Bootstrap>('/auth/login', { method: 'POST', body }),
)
export const logoutFx = createEffect(() => request<void>('/session', { method: 'DELETE' }))
export const signedOut = createEvent()
export const $session = createStore<Bootstrap | null>(null)
  .on([bootstrapFx.doneData, loginFx.doneData], (_, value) => value)
  .reset(sessionExpired, signedOut, logoutFx.done)
export const $initialized = createStore(false)
  .on(bootstrapFx.finally, () => true)
  .on(loginFx.done, () => true)
export const $mock = createStore(false).on(mockDetected, (_, mock) => mock)
$session.watch((value) => setCsrf(value?.session.csrfToken))
sample({ clock: permissionsChanged, target: bootstrapFx })
sample({ clock: [signedOut, logoutFx.done], target: clearCache })
export function allows(session: Bootstrap | null, permission: string, projects?: string[]) {
  if (!session) return false
  if (session.session.permissions.includes('*') || session.session.permissions.includes(permission))
    return true
  return session.scopedPermissions.some(
    (grant) =>
      grant.permissions.includes(permission) &&
      (grant.scope === 'platform' ||
        projects === undefined ||
        projects.includes(grant.projectId ?? '')),
  )
}

sample({ clock: loginFx, target: clearCache })
sample({
  clock: commandFx.done,
  filter: ({ params }) => /^\/(users|roles|memberships)(?:\/|$)/.test(params.path),
  target: bootstrapFx,
})

const abandonBootstrap = () => {
  authEpoch++
  bootstrapController?.abort()
}
loginFx.watch(abandonBootstrap)
logoutFx.watch(abandonBootstrap)
signedOut.watch(abandonBootstrap)
sessionExpired.watch(abandonBootstrap)
