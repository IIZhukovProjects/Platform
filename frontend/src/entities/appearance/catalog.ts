import { Leaf, Moon, Gift, type LucideIcon } from 'lucide-react'

const olive = {
  bg: '#f7f8f5',
  surface: '#ffffff',
  'surface-secondary': '#f5f6f2',
  'surface-hover': '#eef0e9',
  text: '#292d26',
  muted: '#6d7468',
  line: '#e2e5dd',
  'accent-fill': '#65752d',
  accent: '#566425',
  'accent-hover': '#536224',
  'accent-strong': '#45531b',
  'accent-soft': '#f0f3e7',
  'accent-selection': '#e9eedb',
  'accent-selection-hover': '#dfe7ca',
  'accent-focus': '#9da978',
  'accent-ring': '#65752d20',
  'accent-mark': '#65752d38',
  'surface-border-hover': '#bbc5a2',
  green: '#23845b',
  red: '#bd4549',
  amber: '#946914',
  'success-surface': '#eff8f2',
  'warning-surface': '#fff8eb',
  'danger-surface': '#fdf1f1',
  'syntax-key': '#765297',
  'syntax-string': '#287353',
  'syntax-number': '#8c572a',
  'syntax-comment': '#687365',
} as const
type Palette = Record<keyof typeof olive, string>
export type ThemeDefinition = {
  id: string
  name: string
  mode: 'light' | 'dark'
  description: string
  icon: LucideIcon
  palette: Palette
  preview: { bg: string; surface: string; accent: string; line: string }
  decoration?: 'winter'
}
// Add a theme here. The picker, persistence, palette and preview read this catalog.
export const themes = [
  {
    id: 'olive',
    name: 'Оливковая',
    mode: 'light',
    description: 'Светлая · глубокий оливковый',
    icon: Leaf,
    palette: olive,
    preview: {
      bg: olive.bg,
      surface: olive.surface,
      accent: olive['accent-fill'],
      line: olive.line,
    },
  },
  {
    id: 'plum',
    name: 'Слива',
    mode: 'dark',
    description: 'Тёмная · фиолетовый акцент',
    icon: Moon,
    palette: {
      ...olive,
      ...{
        bg: '#19191d',
        surface: '#222226',
        'surface-secondary': '#28282d',
        'surface-hover': '#303037',
        text: '#eeeaf0',
        muted: '#b0a9b5',
        line: '#3a3740',
        'accent-fill': '#76556f',
        accent: '#d1acd2',
        'accent-hover': '#8a6684',
        'accent-strong': '#e5c6e5',
        'accent-soft': '#302733',
        'accent-selection': '#3d3040',
        'accent-selection-hover': '#49364c',
        'accent-focus': '#a583a8',
        'accent-ring': '#b78fc52a',
        'accent-mark': '#b78fc540',
        'surface-border-hover': '#76617d',
        green: '#84c8a4',
        red: '#f29ba0',
        amber: '#dcc07b',
        'success-surface': '#20362b',
        'warning-surface': '#3a3222',
        'danger-surface': '#3d262d',
        'syntax-key': '#c8a9e3',
        'syntax-string': '#94c8ab',
        'syntax-number': '#e1bc8a',
        'syntax-comment': '#9996a3',
      },
    },
    preview: { bg: '#19191d', surface: '#28282d', accent: '#b18bb6', line: '#3a3740' },
  },
  {
    id: 'holiday',
    name: 'Новый год',
    mode: 'light',
    description: 'Зимняя · клюква, огни и подарки',
    icon: Gift,
    decoration: 'winter',
    palette: {
      ...olive,
      bg: '#f5efed',
      surface: '#fffdfb',
      'surface-secondary': '#f8f0ed',
      'surface-hover': '#f1e4e0',
      text: '#382e2d',
      muted: '#806e69',
      line: '#e8d8d2',
      'accent-fill': '#a33f4a',
      accent: '#923542',
      'accent-hover': '#8c303b',
      'accent-strong': '#782630',
      'accent-soft': '#f9eaec',
      'accent-selection': '#f3dfe2',
      'accent-selection-hover': '#ebcbd1',
      'accent-focus': '#cd9298',
      'accent-ring': '#a33f4a20',
      'accent-mark': '#a33f4a38',
      'surface-border-hover': '#c69798',
    },
    preview: { bg: '#f5efed', surface: '#fffdfb', accent: '#a33f4a', line: '#e8d8d2' },
  },
] as const satisfies readonly ThemeDefinition[]
export type ThemeId = (typeof themes)[number]['id']
export const getTheme = (id: ThemeId) => themes.find((theme) => theme.id === id)!
