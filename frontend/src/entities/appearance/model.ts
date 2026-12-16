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
    // Browser chrome follows the page surface, never the action accent.
    document
      .querySelector('meta[name="theme-color"]')
      ?.setAttribute('content', definition.palette.bg)
    const favicon = document.querySelector<HTMLLinkElement>('link[rel="icon"]')
    if (favicon) {
      const svg = `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none"><path d="M4 3h7v8H3V4a1 1 0 0 1 1-1ZM3 13h8v8H4a1 1 0 0 1-1-1v-7Z" fill="${definition.palette.text}"/><path d="M13 3h7a1 1 0 0 1 1 1v6a1 1 0 0 1-1 1h-7V3Z" fill="${definition.palette['accent-fill']}"/></svg>`
      favicon.href = 'data:image/svg+xml,' + encodeURIComponent(svg)
    }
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
