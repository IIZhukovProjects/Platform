import { useLayoutEffect, useRef, useState, type CSSProperties } from 'react'
import { Button, Drawer } from '@gravity-ui/uikit'
import { ListTree, Palette, X, RotateCcw } from 'lucide-react'
import { ThemeSettings } from '../appearance/ThemeSettings'
import { SidebarMenu, type SidebarEntry } from './SidebarMenu'
import { ScrollArea } from '../../shared/ui/ScrollArea'
import type { MenuPreference } from './preferences'
import './settings.css'
export type SettingsSection = 'themes' | 'menu'
export function SettingsDrawer({
  open,
  section,
  onSection,
  onClose,
  compact,
  entries,
  draft,
  onChange,
  onSave,
  onReset,
  dirty,
}: {
  open: boolean
  section: SettingsSection
  onSection: (section: SettingsSection) => void
  onClose: () => void
  compact: boolean
  entries: SidebarEntry[]
  draft: MenuPreference
  onChange: (value: MenuPreference) => void
  onSave: () => void
  onReset: () => void
  dirty: boolean
}) {
  const [geometry, setGeometry] = useState({ offset: 232, mobile: false })
  const [dragging, setDragging] = useState(false)
  const dragEndedAt = useRef(0)
  useLayoutEffect(() => {
    if (!open) return
    const sidebar = document.querySelector<HTMLElement>('.orange-shell [data-gn-aside-panel]')
    const update = () => {
      const mobile = window.matchMedia('(max-width:760px)').matches
      const next = {
        mobile,
        offset: mobile ? 0 : (sidebar?.getBoundingClientRect().right ?? (compact ? 56 : 232)),
      }
      setGeometry((old) => (old.mobile === next.mobile && old.offset === next.offset ? old : next))
    }
    const observer = new ResizeObserver(update)
    if (sidebar) observer.observe(sidebar)
    window.addEventListener('resize', update)
    update()
    return () => {
      observer.disconnect()
      window.removeEventListener('resize', update)
    }
  }, [open, compact])
  return (
    <Drawer
      open={open}
      onOpenChange={(value, _event, reason) => {
        if (!value && !(reason === 'escape-key' && performance.now() - dragEndedAt.current < 100))
          onClose()
      }}
      placement="left"
      size={1040}
      disableLayer={false}
      disableModal={!geometry.mobile}
      disableEscapeKeyDown={dragging}
      disableOutsideClick={dragging}
      aria-label="Настройки"
      style={
        {
          '--settings-offset': geometry.offset + 'px',
          left: geometry.offset,
          overflow: 'hidden',
        } as CSSProperties
      }
      className="settings-drawer"
    >
      <div className="settings-layout">
        <aside className="settings-navigation">
          <h2>Настройки</h2>
          <nav aria-label="Разделы настроек">
            <button
              type="button"
              aria-current={section === 'themes' ? 'page' : undefined}
              onClick={() => onSection('themes')}
            >
              <Palette size={18} />
              Темы
            </button>
            <button
              type="button"
              aria-current={section === 'menu' ? 'page' : undefined}
              onClick={() => onSection('menu')}
            >
              <ListTree size={18} />
              Настройки меню
            </button>
          </nav>
        </aside>
        <section
          className="settings-content"
          aria-label={section === 'themes' ? 'Темы' : 'Настройки меню'}
        >
          <header>
            <h2>{section === 'themes' ? 'Темы' : 'Настройки меню'}</h2>
            <Button view="flat-secondary" aria-label="Закрыть настройки" onClick={onClose}>
              <X size={20} />
            </Button>
          </header>
          <ScrollArea className="settings-content-scroll">
            {section === 'themes' ? (
              <ThemeSettings />
            ) : (
              <div className="settings-menu-editor">
                <SidebarMenu
                  entries={entries}
                  preference={draft}
                  onChange={onChange}
                  editing
                  onDraggingChange={(value) => {
                    setDragging(value)
                    if (!value) dragEndedAt.current = performance.now()
                  }}
                />
              </div>
            )}
          </ScrollArea>
          {section === 'menu' && (
            <footer className="settings-editor-footer">
              <Button view="action" disabled={!dirty} onClick={onSave}>
                Сохранить
              </Button>
              <Button view="flat-secondary" onClick={onClose}>
                Закрыть
              </Button>
              <Button view="flat-secondary" onClick={onReset}>
                <RotateCcw size={15} />
                Сбросить
              </Button>
              <span>{dirty ? 'Есть несохранённые изменения' : 'Изменения сохранены'}</span>
            </footer>
          )}
        </section>
      </div>
    </Drawer>
  )
}
