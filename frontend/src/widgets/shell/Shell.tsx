import { useEffect, useRef, useState } from 'react'
import { Link, NavLink, Outlet, useLocation } from 'react-router-dom'
import { useUnit } from 'effector-react'
import {
  BookOpen,
  LayoutDashboard,
  FolderKanban,
  Server,
  Rocket,
  Network,
  Database,
  Activity,
  ListChecks,
  KeyRound,
  SlidersHorizontal,
  Users,
  Menu,
  X,
  LogOut,
} from 'lucide-react'
import { $session, $mock, allows, logoutFx } from '../../entities/session/model'
import { Brand, ErrorNotice } from '../../shared/ui'
const navigation = [
  { to: '/', label: 'Обзор', Icon: LayoutDashboard },
  { to: '/documentation', permission: 'documentation.read', label: 'Документация', Icon: BookOpen },
  { to: '/projects', permission: 'project.read', label: 'Проекты', Icon: FolderKanban },
  { to: '/vps', permission: 'vps.read', label: 'Серверы', Icon: Server },
  { to: '/deployments', permission: 'application.read', label: 'Деплои', Icon: Rocket },
  { to: '/traffic', permission: 'traffic.read', label: 'Публичный прокси', Icon: Network },
  { to: '/data', permission: 'data.cluster.read', label: 'Данные', Icon: Database },
  {
    to: '/observability',
    permission: [
      'observability.read',
      'observability.zone.read',
      'observability.zone.manage',
      'observability.alerts.manage',
      'observability.alerts.receive',
      'observability.alerts.channels.manage',
    ],
    label: 'Наблюдаемость',
    Icon: Activity,
  },
  { to: '/operations', permission: 'vps.operations.read', label: 'Операции', Icon: ListChecks },
  {
    to: '/configurations',
    label: 'Конфигурации',
    Icon: SlidersHorizontal,
    permission: 'config.read',
  },
  { to: '/secrets', permission: 'secret.read', label: 'Секреты', Icon: KeyRound },
]
export function Shell() {
  const session = useUnit($session)!,
    mock = useUnit($mock),
    location = useLocation(),
    drawer = useRef<HTMLDialogElement>(null),
    [error, setError] = useState<unknown>()
  useEffect(() => {
    drawer.current?.close()
    window.scrollTo({ top: 0, behavior: 'auto' })
  }, [location.pathname])
  const access = (
    [
      ['/users', 'identity.users.read'],
      ['/invitations', 'identity.invitations.read'],
      ['/roles', 'identity.roles.read'],
      ['/memberships', 'identity.memberships.manage'],
    ] as const
  ).find(([, permission]) => allows(session, permission, []))
  const entries = access
    ? [...navigation, { to: access[0], label: 'Пользователи', Icon: Users }]
    : navigation
  const nav = (
    <nav aria-label="Основная навигация">
      {entries
        .filter(({ permission }) =>
          Array.isArray(permission)
            ? permission.some((item) => allows(session, item))
            : !permission || allows(session, permission),
        )
        .map(({ to, label, Icon }) => (
          <NavLink
            end={to === '/'}
            to={to}
            key={to}
            className={({ isActive }) =>
              'nav-link ' +
              (isActive || (to === '/projects' && location.pathname.startsWith('/applications/'))
                ? 'active'
                : '')
            }
          >
            <Icon />
            {label}
          </NavLink>
        ))}
    </nav>
  )
  const pending = useUnit(logoutFx.pending)
  const profile = (
    <Link to="/profile" className="profile">
      <span className="avatar">
        {(session.user.name || session.user.login || '').slice(0, 2).toUpperCase()}
      </span>
      <span>
        {session.user.name || session.user.login}
        <small>
          {session.user.platformRole === 'administrator' ? 'Администратор' : 'Участник'}
        </small>
      </span>
    </Link>
  )
  return (
    <>
      <a className="skip-link" href="#main">
        К содержимому
      </a>
      <aside className="sidebar">
        <Link className="brand" to="/">
          <Brand />
        </Link>
        <div className="nav-label">ПЛАТФОРМА</div>
        {nav}
        <div className="sidebar-bottom">{profile}</div>
      </aside>
      <dialog
        ref={drawer}
        className="navigation-dialog"
        onClick={(e) => {
          if (e.target === drawer.current) drawer.current?.close()
        }}
      >
        <div className="drawer-head">
          <Link className="brand" to="/">
            <Brand />
          </Link>
          <button
            className="icon-button"
            aria-label="Закрыть меню"
            onClick={() => drawer.current?.close()}
          >
            <X />
          </button>
        </div>
        {nav}
        {profile}
      </dialog>
      <div className="app">
        <header className="topbar">
          <button
            className="icon-button menu-toggle"
            aria-label="Открыть меню"
            onClick={() => drawer.current?.showModal()}
          >
            <Menu />
          </button>
          <Link to="/" className="mobile-brand">
            <Brand />
          </Link>
          <div className="breadcrumb">
            <Link to="/">Platform</Link>
            <span className="sep">/</span>
            <span>
              {location.pathname.startsWith('/profile')
                ? 'Профиль'
                : location.pathname.startsWith('/applications')
                  ? 'Проекты'
                  : ['/users', '/roles', '/memberships', '/invitations', '/oidc-clients'].some(
                        (path) =>
                          location.pathname === path || location.pathname.startsWith(path + '/'),
                      )
                    ? 'Пользователи'
                    : (navigation.find((n) => n.to !== '/' && location.pathname.startsWith(n.to))
                        ?.label ?? 'Обзор')}
            </span>
          </div>
          <div className="top-right">
            {mock && <span className="pill mock-badge">Mock API</span>}
            <button
              className="icon-button"
              aria-label="Выйти"
              disabled={pending}
              onClick={() => {
                setError(undefined)
                void logoutFx().catch(setError)
              }}
            >
              <LogOut />
            </button>
          </div>
        </header>
        <main className="content" id="main">
          <ErrorNotice error={error} />
          <Outlet />
        </main>
      </div>
    </>
  )
}
