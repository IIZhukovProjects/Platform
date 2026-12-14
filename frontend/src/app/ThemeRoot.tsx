import { useEffect, type ReactNode } from 'react'
import { useUnit } from 'effector-react'
import { Provider } from '@gravity-ui/uikit'
import {
  $theme,
  themes,
  isTheme,
  themeSelected,
  themeStorageKey,
} from '../entities/appearance/model'

export function ThemeRoot({ children }: { children: ReactNode }) {
  const selected = useUnit($theme)
  const theme = themes.find((item) => item.id === selected)!
  useEffect(() => {
    const sync = (event: StorageEvent) => {
      if (event.key === themeStorageKey && isTheme(event.newValue)) themeSelected(event.newValue)
    }
    window.addEventListener('storage', sync)
    return () => window.removeEventListener('storage', sync)
  }, [])
  return (
    <Provider theme={theme.mode} lang="ru">
      {children}
    </Provider>
  )
}
