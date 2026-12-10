import { createEvent, createStore } from 'effector'

export type MenuPreference = { order: string[]; hidden: string[] }
const storageKey = 'platform.navigation.v1'
function read(): Record<string, MenuPreference> {
  try {
    const value = JSON.parse(localStorage.getItem(storageKey) || '{}')
    if (!value || typeof value !== 'object' || Array.isArray(value)) return {}
    const result: Record<string, MenuPreference> = {}
    for (const [user, candidate] of Object.entries(value)) {
      if (!candidate || typeof candidate !== 'object') continue
      const p = candidate as Partial<MenuPreference>
      if (
        Array.isArray(p.order) &&
        p.order.every((v) => typeof v === 'string') &&
        Array.isArray(p.hidden) &&
        p.hidden.every((v) => typeof v === 'string')
      ) {
        result[user] = { order: p.order, hidden: p.hidden }
      }
    }
    return result
  } catch {
    return {}
  }
}
export const menuSaved = createEvent<{ user: string; preference: MenuPreference }>()
export const $menuPreferences = createStore(read()).on(
  menuSaved,
  (state, { user, preference }) => ({ ...state, [user]: preference }),
)
menuSaved.watch(({ user, preference }) => {
  try {
    localStorage.setItem(
      storageKey,
      JSON.stringify({ ...$menuPreferences.getState(), [user]: preference }),
    )
  } catch {
    /* Preferences remain usable when browser storage is unavailable. */
  }
})
export const defaultMenuPreference: MenuPreference = { order: [], hidden: ['/deployments'] }
