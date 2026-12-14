import { createEvent, createStore } from 'effector'

export const themes = [
  { id: 'olive', name: 'Оливковая', mode: 'light', description: 'Светлая · оливковый акцент' },
  { id: 'plum', name: 'Слива', mode: 'dark', description: 'Тёмная · фиолетовый акцент' },
  {
    id: 'holiday',
    name: 'Новый год',
    mode: 'light',
    description: 'Светлая · хвоя и зимние детали',
  },
] as const
export type ThemeId = (typeof themes)[number]['id']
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
    document.documentElement.dataset.theme = theme
    document.documentElement.style.colorScheme = theme === 'plum' ? 'dark' : 'light'
  }
})
themeSelected.watch((theme) => {
  try {
    localStorage.setItem(themeStorageKey, theme)
  } catch {
    /* The choice still works for this tab. */
  }
})
