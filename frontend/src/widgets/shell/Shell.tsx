import { useEffect, useRef, useState, type ReactNode } from 'react'
import { Link, Outlet, useLocation, useNavigate } from 'react-router-dom'
import { useUnit } from 'effector-react'
import { AsideHeader, type AsideHeaderItem } from '@gravity-ui/navigation'
import { Avatar, Button, Dialog, Icon, Label } from '@gravity-ui/uikit'
import {
  House,
  BookOpen,
  Folders,
  Server,
  Rocket,
  NodesRight,
  Database,
  Pulse,
  ListCheck,
  Key,
  Sliders,
  Persons,
  Bars,
  ChevronLeft,
  ChevronRight,
} from '@gravity-ui/icons'
import { usePageMotion } from '../../shared/ui/usePageMotion'
import { Settings } from 'lucide-react'
import { PlatformMark } from './PlatformMark'
import { SettingsDrawer, type SettingsSection } from './SettingsDrawer'
import { SidebarMenu } from './SidebarMenu'
import { $theme } from '../../entities/appearance/model'
import { getTheme } from '../../entities/appearance/catalog'
import { WinterDecorations } from '../appearance/WinterDecorations'
import { $session, $mock, allows } from '../../entities/session/model'

import {
  $menuPreferences,
  menuSaved,
  defaultMenuPreference,
  type MenuPreference,
} from './preferences'

const navigation = [
  { to: '/', label: 'Обзор', icon: House },
  { to: '/projects', label: 'Проекты', icon: Folders, permission: ['project.read'] },
  { to: '/deployments', label: 'Деплои', icon: Rocket, permission: ['application.read'] },
  { to: '/vps', label: 'Серверы', icon: Server, permission: ['vps.read'] },
  { to: '/data', label: 'Данные', icon: Database, permission: ['data.cluster.read'] },
  { to: '/traffic', label: 'Публичный прокси', icon: NodesRight, permission: ['traffic.read'] },
  {
    to: '/observability',
    label: 'Наблюдаемость',
    icon: Pulse,
    permission: [
      'observability.read',
      'observability.zone.read',
      'observability.zone.manage',
      'observability.alerts.manage',
      'observability.alerts.receive',
      'observability.alerts.channels.manage',
    ],
  },
  { to: '/secrets', label: 'Секреты', icon: Key, permission: ['secret.read'] },
  { to: '/operations', label: 'Операции', icon: ListCheck, permission: ['vps.operations.read'] },
  { to: '/configurations', label: 'Конфигурации', icon: Sliders, permission: ['config.read'] },
  {
    to: '/documentation',
    label: 'Документация',
    icon: BookOpen,
    permission: ['documentation.read'],
  },
]

export function Shell({ notificationCenter }: { notificationCenter: ReactNode }) {
  const session = useUnit($session)!,
    mock = useUnit($mock)
  const preferences = useUnit($menuPreferences)
  const userKey = String(session.user.id ?? session.user.login)
  const preference = preferences[userKey] ?? defaultMenuPreference
  const [settingsOpen, setSettingsOpen] = useState(false)
  const [settingsSection, setSettingsSection] = useState<SettingsSection>('themes')
  const [editingMenu, setEditingMenu] = useState(false)
  const chosenTheme = useUnit($theme)
  const themeDefinition = getTheme(chosenTheme)
  const [draft, setDraft] = useState<MenuPreference>(preference)
  const openSettings = () => {
    setMenuOpen(false)
    setSettingsOpen(true)
  }
  const content = useRef<HTMLElement>(null)
  usePageMotion(content)
  const location = useLocation(),
    navigate = useNavigate()
  const [compact, setCompact] = useState(false),
    [menuOpen, setMenuOpen] = useState(false)
  useEffect(() => {
    setMenuOpen(false)
    window.scrollTo({ top: 0, behavior: 'instant' })
  }, [location.pathname])
  useEffect(() => {
    const params = new URLSearchParams(location.search)
    if (params.get('settings') === 'themes' || location.pathname === '/profile/appearance') {
      setSettingsSection('themes')
      setSettingsOpen(true)
      params.delete('settings')
      navigate(
        {
          pathname: location.pathname === '/profile/appearance' ? '/profile' : location.pathname,
          search: params.toString(),
        },
        { replace: true, preventScrollReset: true },
      )
    }
  }, [location.pathname, location.search, navigate])
  const path = location.pathname
  const sectionPath = /^\/projects\/[^/]+\/observability(?:\/|$)/.test(path)
    ? '/observability'
    : /^\/(?:projects\/[^/]+\/deployments|applications\/[^/]+\/delivery)(?:\/|$)/.test(path)
      ? '/deployments'
      : path
  const access = (
    [
      ['/users', 'identity.users.read'],
      ['/invitations', 'identity.invitations.read'],
      ['/roles', 'identity.roles.read'],
      ['/memberships', 'identity.memberships.manage'],
    ] as const
  ).find(([, permission]) => allows(session, permission, []))
  const available = navigation.filter(
    (item) => !item.permission || item.permission.some((p) => allows(session, p)),
  )
  const entries = access
    ? [...available, { to: access[0], label: 'Пользователи', icon: Persons }]
    : available
  const sortedEntries = [...entries].sort((a, b) => {
    const rank = (id: string) =>
      preference.order.indexOf(id) < 0
        ? preference.order.length + entries.findIndex((item) => item.to === id)
        : preference.order.indexOf(id)
    return rank(a.to) - rank(b.to)
  })
  const items: AsideHeaderItem[] = sortedEntries.map(({ to, label, icon }) => ({
    id: to,
    title: label,
    tooltipText: label,
    enableTooltip: true,
    icon,
    href: to,
    current:
      to === '/'
        ? sectionPath === '/'
        : sectionPath === to ||
          sectionPath.startsWith(to + '/') ||
          (to === '/projects' && sectionPath.startsWith('/applications/')) ||
          (access &&
            to === access[0] &&
            ['/users', '/invitations', '/roles', '/memberships', '/oidc-clients'].some((path) =>
              location.pathname.startsWith(path),
            )),
    onItemClick: (_, __, event) => {
      if (!event.metaKey && !event.ctrlKey) {
        event.preventDefault()
        navigate(to)
      }
    },
  }))
  const profile = (small: boolean) => (
    <Link
      to="/profile"
      className={'orange-profile' + (small ? ' is-compact' : '')}
      aria-label="Профиль"
    >
      <Avatar text={session.user.name || session.user.login || 'U'} size="m" theme="brand" />
      {!small && (
        <span>
          {session.user.name || session.user.login}
          <small>
            {session.user.platformRole === 'administrator' ? 'Администратор' : 'Участник'}
          </small>
        </span>
      )}
    </Link>
  )
  return (
    <>
      <a className="skip-link" href="#main">
        К содержимому
      </a>
      <div hidden className="mobile-dock-surface" aria-hidden="true" />
      <Button
        className="mobile-menu-toggle"
        view="action"
        size="l"
        aria-label="Открыть меню"
        onClick={() => setMenuOpen(true)}
      >
        <Icon data={Bars} size={20} />
        <span hidden className="mobile-dock-label">
          Меню
        </span>
      </Button>
      <Dialog
        open={menuOpen}
        onOpenChange={(value) => {
          setMenuOpen(value)
          if (!value) setEditingMenu(false)
        }}
        disableEscapeKeyDown={editingMenu}
        className="ui-navigation-dialog"
        aria-labelledby="navigation-title"
        maxWidth="s"
        fullWidth
      >
        <Dialog.Header
          caption={editingMenu ? 'Редактирование меню' : 'PLATFORM'}
          id="navigation-title"
        />
        <Dialog.Body>
          <SidebarMenu
            entries={items.map((item) => ({
              to: item.id,
              label: String(item.title),
              icon: item.icon!,
              current: item.current,
            }))}
            preference={editingMenu ? draft : preference}
            onChange={setDraft}
            editing={editingMenu}
            onNavigate={() => setMenuOpen(false)}
          />
          {editingMenu ? (
            <div className="sidebar-edit-actions">
              <Button
                view="action"
                onClick={() => {
                  menuSaved({ user: userKey, preference: draft })
                  setEditingMenu(false)
                  setMenuOpen(false)
                }}
              >
                Сохранить
              </Button>
              <Button
                view="flat"
                onClick={() => {
                  setEditingMenu(false)
                  setMenuOpen(false)
                }}
              >
                Отмена
              </Button>
              <Button view="flat-secondary" onClick={() => setDraft(defaultMenuPreference)}>
                Сбросить
              </Button>
            </div>
          ) : (
            <>
              <button className="shell-settings-button" onClick={openSettings}>
                <Settings size={18} />
                Настройки
              </button>
              {profile(false)}
            </>
          )}
        </Dialog.Body>
      </Dialog>
      <SettingsDrawer
        open={settingsOpen}
        section={settingsSection}
        onSection={setSettingsSection}
        compact={compact}
        onClose={() => setSettingsOpen(false)}
        onEditMenu={() => {
          setSettingsOpen(false)
          if (!editingMenu) setDraft(preference)
          setEditingMenu(true)
          setCompact(false)
          if (window.matchMedia('(max-width:760px)').matches) setMenuOpen(true)
        }}
      />
      {notificationCenter}
      <AsideHeader
        className="orange-shell"
        compact={compact}
        onChangeCompact={setCompact}
        menuOverflow="scroll"
        hideSectionDividers
        hideCollapseButton
        collapseTitle="Свернуть меню"
        expandTitle="Развернуть меню"
        logo={{
          text: () => (
            <span className="orange-wordmark">
              PLAT<span>FO</span>RM
            </span>
          ),
          href: '/',
          icon: PlatformMark,
          iconSize: 24,
          onClick: (event) => {
            event.preventDefault()
            navigate('/')
          },
        }}
        menuItems={[]}
        aboveMenuContent={
          <div className="orange-custom-navigation">
            <div className={'orange-nav-heading' + (compact ? ' is-compact' : '')}>
              {!compact && (
                <span className="orange-nav-caption">
                  {editingMenu ? 'РЕДАКТИРОВАНИЕ МЕНЮ' : 'РАБОЧЕЕ ПРОСТРАНСТВО'}
                </span>
              )}
            </div>
            {editingMenu && (
              <p className="sidebar-edit-caption">
                Перетаскивайте пункты и папки. Пробел и стрелки — перемещение с клавиатуры.
              </p>
            )}
            <div className="shell-navigation-scroll">
              <SidebarMenu
                entries={items.map((item) => ({
                  to: item.id,
                  label: String(item.title),
                  icon: item.icon!,
                  current: item.current,
                }))}
                preference={editingMenu ? draft : preference}
                onChange={setDraft}
                editing={editingMenu}
                compact={compact}
              />
            </div>
            {editingMenu && (
              <div className="sidebar-edit-actions">
                <Button
                  view="action"
                  onClick={() => {
                    menuSaved({ user: userKey, preference: draft })
                    setEditingMenu(false)
                  }}
                >
                  Сохранить
                </Button>
                <Button view="flat" onClick={() => setEditingMenu(false)}>
                  Отмена
                </Button>
                <Button
                  view="flat-secondary"
                  size="s"
                  onClick={() => setDraft(defaultMenuPreference)}
                >
                  Сбросить
                </Button>
              </div>
            )}
          </div>
        }
        renderFooter={() => (
          <div className={'orange-footer' + (compact ? ' is-compact' : '')}>
            {mock && !compact && (
              <div className="orange-mock">
                <Label size="xs">Mock API</Label>
              </div>
            )}
            <button
              type="button"
              className="shell-settings-button"
              aria-label="Настройки"
              aria-expanded={settingsOpen}
              onClick={openSettings}
              title={compact ? 'Настройки' : undefined}
            >
              <Settings size={18} />
              <span>Настройки</span>
            </button>
            <div className="orange-account-row">
              {profile(compact)}

              <Button
                className="orange-collapse"
                view="flat-secondary"
                aria-label={compact ? 'Развернуть меню' : 'Свернуть меню'}
                title={compact ? 'Развернуть меню' : 'Свернуть меню'}
                aria-expanded={!compact}
                onClick={() => setCompact(!compact)}
              >
                <Icon data={compact ? ChevronRight : ChevronLeft} size={14} />
              </Button>
            </div>
          </div>
        )}
        renderContent={() => (
          <div className="orange-main">
            {'decoration' in themeDefinition && themeDefinition.decoration === 'winter' && (
              <WinterDecorations />
            )}
            <main ref={content} id="main" className="orange-content">
              <Outlet />
            </main>
          </div>
        )}
      />
    </>
  )
}
