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
  Gear,
  ChevronLeft,
  ChevronRight,
} from '@gravity-ui/icons'
import { usePageMotion } from '../../shared/ui/usePageMotion'
import { Palette } from 'lucide-react'
import { PlatformMark } from './PlatformMark'
import { MenuSettings } from './MenuSettings'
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
  const [draft, setDraft] = useState<MenuPreference>(preference)
  const openSettings = () => {
    setDraft(preference)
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
  const draftEntries = [...entries].sort((a, b) => {
    const rank = (id: string) =>
      draft.order.indexOf(id) < 0
        ? draft.order.length + entries.findIndex((item) => item.to === id)
        : draft.order.indexOf(id)
    return rank(a.to) - rank(b.to)
  })
  const items: AsideHeaderItem[] = sortedEntries
    .filter((item) => !preference.hidden.includes(item.to))
    .map(({ to, label, icon }) => ({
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
        onOpenChange={setMenuOpen}
        className="ui-navigation-dialog"
        aria-labelledby="navigation-title"
        maxWidth="s"
        fullWidth
      >
        <Dialog.Header caption="PLATFORM" id="navigation-title" />
        <Dialog.Body>
          <nav aria-label="Основная навигация">
            {items.map((item) => (
              <Link
                key={item.id}
                to={item.href!}
                className={'orange-mobile-link' + (item.current ? ' current' : '')}
                aria-current={item.current ? 'page' : undefined}
              >
                <Icon data={item.icon!} />
                {item.title}
              </Link>
            ))}
          </nav>
          <Button view="flat-secondary" onClick={openSettings}>
            <Icon data={Gear} />
            Настроить меню
          </Button>
          <Link
            className="orange-mobile-link"
            to="/profile/appearance"
            onClick={() => setMenuOpen(false)}
          >
            <Palette size={18} />
            Оформление
          </Link>
          {profile(false)}
        </Dialog.Body>
      </Dialog>
      <MenuSettings
        open={settingsOpen}
        entries={draftEntries}
        draft={draft}
        onChange={setDraft}
        onClose={() => setSettingsOpen(false)}
        onSave={() => {
          menuSaved({ user: userKey, preference: draft })
          setSettingsOpen(false)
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
        menuItems={items}
        aboveMenuContent={
          <div className={'orange-nav-heading' + (compact ? ' is-compact' : '')}>
            {!compact && <span className="orange-nav-caption">РАБОЧЕЕ ПРОСТРАНСТВО</span>}
            <Link
              className="theme-shortcut"
              to="/profile/appearance"
              aria-label="Оформление"
              title="Оформление"
            >
              <Palette size={16} />
            </Link>
            <Button
              view="flat-secondary"
              size="s"
              aria-label="Настроить меню"
              title="Настроить меню"
              onClick={openSettings}
            >
              <Icon data={Gear} size={14} />
            </Button>
          </div>
        }
        renderFooter={() => (
          <div className={'orange-footer' + (compact ? ' is-compact' : '')}>
            {mock && !compact && (
              <div className="orange-mock">
                <Label size="xs">Mock API</Label>
              </div>
            )}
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
            <main ref={content} id="main" className="orange-content">
              <Outlet />
            </main>
          </div>
        )}
      />
    </>
  )
}
