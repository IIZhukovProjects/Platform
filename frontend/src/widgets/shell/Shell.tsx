import { useEffect, useState } from 'react'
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
  ArrowRightFromSquare,
  Layers,
  ChevronLeft,
  ChevronRight,
} from '@gravity-ui/icons'
import { $session, $mock, allows, logoutFx } from '../../entities/session/model'
import { ErrorNotice } from '../../shared/ui'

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

export function Shell() {
  const session = useUnit($session)!,
    mock = useUnit($mock),
    pending = useUnit(logoutFx.pending)
  const location = useLocation(),
    navigate = useNavigate()
  const [compact, setCompact] = useState(false),
    [menuOpen, setMenuOpen] = useState(false),
    [error, setError] = useState<unknown>()
  useEffect(() => {
    setMenuOpen(false)
    window.scrollTo({ top: 0, behavior: 'instant' })
  }, [location.pathname])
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
  const items: AsideHeaderItem[] = entries.map(({ to, label, icon }) => ({
    id: to,
    title: label,
    icon,
    href: to,
    current:
      to === '/'
        ? location.pathname === '/'
        : location.pathname.startsWith(to) ||
          (to === '/projects' && location.pathname.startsWith('/applications/')),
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
      <Button
        className="mobile-menu-toggle"
        view="action"
        size="l"
        aria-label="Открыть меню"
        onClick={() => setMenuOpen(true)}
      >
        <Icon data={Bars} size={20} />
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
          {profile(false)}
          <Button
            view="flat-secondary"
            loading={pending}
            onClick={() => {
              setError(undefined)
              void logoutFx().catch(setError)
            }}
          >
            <Icon data={ArrowRightFromSquare} />
            Выйти
          </Button>
        </Dialog.Body>
      </Dialog>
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
          icon: compact ? Layers : undefined,
          iconSize: 24,
          onClick: (event) => {
            event.preventDefault()
            navigate('/')
          },
        }}
        menuItems={items}
        aboveMenuContent={
          !compact ? <div className="orange-nav-caption">РАБОЧЕЕ ПРОСТРАНСТВО</div> : undefined
        }
        renderFooter={() => (
          <div className="orange-footer">
            {mock && !compact && (
              <div className="orange-mock">
                <Label size="xs">Mock API</Label>
              </div>
            )}
            {profile(compact)}
            <Button
              view="flat-secondary"
              width="max"
              loading={pending}
              aria-label="Выйти"
              onClick={() => {
                setError(undefined)
                void logoutFx().catch(setError)
              }}
            >
              <Icon data={ArrowRightFromSquare} />
              {!compact && 'Выйти'}
            </Button>
            <Button
              view="flat-secondary"
              width="max"
              aria-label={compact ? 'Развернуть меню' : 'Свернуть меню'}
              onClick={() => setCompact(!compact)}
            >
              <Icon data={compact ? ChevronRight : ChevronLeft} size={16} />
              {!compact && 'Свернуть меню'}
            </Button>
          </div>
        )}
        renderContent={() => (
          <div className="orange-main">
            <main id="main" className="orange-content">
              <ErrorNotice error={error} />
              <Outlet />
            </main>
          </div>
        )}
      />
    </>
  )
}
