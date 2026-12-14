import { createEvent, createStore } from 'effector'

import { themes, getTheme, type ThemeId } from './catalog'
export { themes, type ThemeId } from './catalog'

export const themeStorageKey = 'platform.appearance'
export function isTheme(value: unknown): value is ThemeId {
  return themes.some((theme) => theme.id === value)
}
function initialTheme(): ThemeId {
  try {
    const saved = localStorage.getItem(themeStorageKey)
    if (isTheme(saved)) return saved
  } catch {
    /* Storage can be unavailable in private or embedded browsers. */
  }
  return 'olive'
}
export const themeSelected = createEvent<ThemeId>()
export const $theme = createStore<ThemeId>(initialTheme()).on(themeSelected, (_, theme) => theme)
$theme.watch((theme) => {
  if (typeof document !== 'undefined') {
    const definition = getTheme(theme)
    const root = document.documentElement
    root.dataset.theme = theme
    root.dataset.colorScheme = definition.mode
    root.dataset.themeDecoration = 'decoration' in definition ? definition.decoration : ''
    root.style.colorScheme = definition.mode
    for (const [token, value] of Object.entries(definition.palette))
      root.style.setProperty('--' + token, value)
  }
})
themeSelected.watch((theme) => {
  try {
    localStorage.setItem(themeStorageKey, theme)
  } catch {
    /* The choice still works for this tab. */
  }
})
