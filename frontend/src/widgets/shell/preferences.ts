import { createEvent, createStore } from 'effector'

export type MenuFolder = { id: string; name: string; items: string[] }
export type MenuPreference = { order: string[]; hidden: string[]; folders?: MenuFolder[] }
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
        const assigned = new Set<string>()
        const ids = new Set<string>()
        const folders: MenuFolder[] = []
        if (Array.isArray(p.folders)) {
          for (const value of p.folders) {
            if (!value || typeof value !== 'object') continue
            const folder = value as Partial<MenuFolder>
            if (
              typeof folder.id !== 'string' ||
              !/^folder:[a-zA-Z0-9-]+$/.test(folder.id) ||
              ids.has(folder.id) ||
              typeof folder.name !== 'string' ||
              !folder.name.trim() ||
              !Array.isArray(folder.items)
            )
              continue
            ids.add(folder.id)
            const items = folder.items.filter((item): item is string => {
              if (typeof item !== 'string' || !item.startsWith('/') || assigned.has(item))
                return false
              assigned.add(item)
              return true
            })
            folders.push({ id: folder.id, name: folder.name.trim().slice(0, 60), items })
          }
        }
        result[user] = {
          order: [...new Set(p.order)],
          hidden: [...new Set(p.hidden)],
          ...(folders.length ? { folders } : {}),
        }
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
