import { Button, Drawer } from '@gravity-ui/uikit'
import { ListTree, Palette, X, ArrowRight } from 'lucide-react'
import { ThemeSettings } from '../appearance/ThemeSettings'
import './settings.css'
export type SettingsSection = 'themes' | 'menu'
export function SettingsDrawer({
  open,
  section,
  onSection,
  onClose,
  onEditMenu,
  compact,
}: {
  open: boolean
  section: SettingsSection
  onSection: (section: SettingsSection) => void
  onClose: () => void
  onEditMenu: () => void
  compact: boolean
}) {
  return (
    <Drawer
      open={open}
      onOpenChange={(value) => {
        if (!value) onClose()
      }}
      placement="left"
      size={1040}
      disableLayer={false}
      aria-label="Настройки"
      className={'settings-drawer' + (compact ? ' settings-drawer_compact' : '')}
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
          <div className="settings-content-scroll">
            {section === 'themes' ? (
              <ThemeSettings />
            ) : (
              <div className="settings-menu-intro">
                <ListTree size={28} aria-hidden="true" />
                <h3>Ваше рабочее меню</h3>
                <p>
                  Меняйте порядок страниц прямо в сайдбаре. Собирайте их в папки, переносите между
                  папками и скрывайте ненужные разделы.
                </p>
                <p className="secondary">
                  Настройки сохраняются для вашего профиля в этом браузере.
                </p>
                <Button view="action" size="l" onClick={onEditMenu}>
                  Редактировать сайдбар
                  <ArrowRight size={17} />
                </Button>
              </div>
            )}
          </div>
        </section>
      </div>
    </Drawer>
  )
}
