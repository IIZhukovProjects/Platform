import { useEffect, useRef, useState } from 'react'
import { Link, NavLink, Outlet, useLocation } from 'react-router-dom'
import { useUnit } from 'effector-react'
import {
  BookOpen,
  LayoutDashboard,
  Layers,
  FolderKanban,
  Server,
  GitBranch,
  Database,
  Activity,
  ListChecks,
  KeyRound,
  SlidersHorizontal,
  Users,
  Menu,
  X,
  Bell,
  LogOut,
} from 'lucide-react'
import { $session, $mock, allows, logoutFx } from '../../entities/session/model'
import { Brand, ErrorNotice } from '../../shared/ui'
const navigation = [
  { to: '/', label: 'Обзор', Icon: LayoutDashboard },
  { to: '/documentation', label: 'Документация', Icon: BookOpen },
  { to: '/projects', label: 'Проекты', Icon: FolderKanban },
  { to: '/applications', label: 'Приложения', Icon: Layers },
  { to: '/vps', label: 'Серверы', Icon: Server },
  { to: '/deployments', label: 'Деплои', Icon: GitBranch, soon: true },
  { to: '/traffic', label: 'Публичный прокси', Icon: GitBranch },
  { to: '/data', label: 'Данные', Icon: Database },
  { to: '/observability', label: 'Наблюдаемость', Icon: Activity },
  { to: '/operations', label: 'Операции', Icon: ListChecks },
  {
    to: '/configurations',
    label: 'Конфигурации',
    Icon: SlidersHorizontal,
    permission: 'config.read',
  },
  { to: '/secrets', label: 'Секреты', Icon: KeyRound },
  { to: '/users', label: 'Пользователи', Icon: Users },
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
  const nav = (
    <nav aria-label="Основная навигация">
      {navigation
        .filter(({ permission }) => !permission || allows(session, permission))
        .map(({ to, label, Icon, soon }) => (
          <NavLink
            end={to === '/'}
            to={to}
            key={to}
            className={({ isActive }) => 'nav-link ' + (isActive ? 'active' : '')}
          >
            <Icon />
            {label}
            {soon && <span className="count">Скоро</span>}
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
                : ['/roles', '/memberships', '/invitations'].includes(location.pathname)
                  ? 'Пользователи'
                  : (navigation.find((n) => n.to !== '/' && location.pathname.startsWith(n.to))
                      ?.label ?? 'Обзор')}
            </span>
          </div>
          <div className="top-right">
            {mock && <span className="pill mock-badge">Mock API</span>}
            <button className="icon-button" popoverTarget="alerts" aria-label="Уведомления">
              <Bell />
            </button>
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
      <div id="alerts" popover="auto" className="alerts-popover">
        <div className="popover-head">
          <h2>Уведомления</h2>
          <button
            className="icon-button"
            popoverTarget="alerts"
            popoverTargetAction="hide"
            aria-label="Закрыть уведомления"
          >
            <X />
          </button>
        </div>
        <div className="empty">
          В разработке<span className="secondary">API алертов пока не поддерживается.</span>
        </div>
      </div>
    </>
  )
}
