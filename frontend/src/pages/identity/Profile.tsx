import './access.css'
import { ThemeSettings } from '../../widgets/appearance/ThemeSettings'
import { Avatar, Label } from '@gravity-ui/uikit'
import { ControlButton, ControlInput, ControlSelect } from '../../shared/ui/controls'
import { ChevronRight, LogOut, KeyRound, Laptop, Send, Palette } from 'lucide-react'
import { Link, useParams } from 'react-router-dom'
import { PageBreadcrumb } from '../../shared/ui/PageBreadcrumb'
import { useUnit } from 'effector-react'
import { useEffect, useRef, useState } from 'react'
import { $session, signedOut, bootstrapFx, logoutFx } from '../../entities/session/model'
import { useResource } from '../../shared/api/model'
import type { Session } from '../../shared/api/types'
import { AlertTelegramProfile } from '../observability/Alerts'
import {
  Heading,
  Panel,
  KV,
  date,
  Field,
  Submit,
  useCommand,
  CommandFeedback,
  Table,
  Status,
  formData,
  ErrorNotice,
  Busy,
  Empty,
} from '../../shared/ui'

export function ProfilePage() {
  const { view } = useParams()
  const logoutPending = useUnit(logoutFx.pending)
  const [logoutError, setLogoutError] = useState<unknown>()
  const session = useUnit($session)!,
    cmd = useCommand(),
    password = useCommand(),
    telegram = useCommand()
  const sessions = useResource<Session[]>(view === 'sessions' ? '/me/sessions' : null)
  const [sessionFilter, setSessionFilter] = useState('active')
  const [proof, setProof] = useState<Record<string, unknown> | null>(null)
  const widget = useRef<HTMLDivElement>(null)
  const [widgetError, setWidgetError] = useState<Error | null>(null)
  useEffect(() => {
    if (
      view !== 'telegram-login' ||
      !session.integrations?.telegramEnabled ||
      session.user.telegram ||
      !widget.current
    )
      return
    const bot = session.integrations.telegramBotName
    if (!bot) return
    const callback = (user: Record<string, unknown>) => setProof(user)
    const global = window as unknown as Record<string, unknown>
    global.platformTelegramAuth = callback
    const script = document.createElement('script')
    script.src = 'https://telegram.org/js/telegram-widget.js?22'
    script.async = true
    script.setAttribute('data-telegram-login', bot)
    script.setAttribute('data-size', 'medium')
    script.setAttribute('data-onauth', 'platformTelegramAuth(user)')
    script.onerror = () => setWidgetError(new Error('Не удалось загрузить вход через Telegram.'))
    widget.current.replaceChildren(script)
    return () => {
      if (global.platformTelegramAuth === callback) delete global.platformTelegramAuth
    }
  }, [
    view,
    session.integrations?.telegramEnabled,
    session.integrations?.telegramBotName,
    !!session.user.telegram,
  ])
  const viewLabel =
    view === 'appearance'
      ? 'Оформление'
      : view === 'sessions'
        ? 'Сессии'
        : view === 'password'
          ? 'Смена пароля'
          : view === 'telegram-login'
            ? 'Вход через Telegram'
            : view === 'telegram'
              ? 'Уведомления в Telegram'
              : 'Профиль'
  return (
    <>
      {view && (
        <PageBreadcrumb
          items={[
            { label: 'Профиль', to: '/profile' },
            {
              label: viewLabel,
              to: '/profile/' + view,
            },
          ]}
        />
      )}
      <Heading
        actions={
          !view && (
            <ControlButton
              className="btn"
              disabled={logoutPending}
              aria-busy={logoutPending}
              onClick={() => {
                setLogoutError(undefined)
                void logoutFx().catch(setLogoutError)
              }}
              iconOnly
            >
              <LogOut />
              Выйти
            </ControlButton>
          )
        }
        title={viewLabel}
      />
      <ErrorNotice error={logoutError} />
      {view === 'appearance' && <ThemeSettings />}
      {!view && (
        <div className="profile-overview">
          <Panel className="profile-account">
            <div className="profile-identity">
              <Avatar
                text={session.user.name || session.user.login || '?'}
                size="xl"
                theme="brand"
              />
              <div>
                <h2>{session.user.name || session.user.login}</h2>
                <span className="secondary">{session.user.email}</span>
                <Label size="xs" theme="normal">
                  {session.user.platformRole === 'administrator' ? 'Администратор' : 'Участник'}
                </Label>
              </div>
            </div>
            <dl className="profile-facts">
              <div>
                <dt>Логин</dt>
                <dd>{session.user.login}</dd>
              </div>
              <div>
                <dt>Email</dt>
                <dd>{session.user.email}</dd>
              </div>
              <div>
                <dt>Сессия действует до</dt>
                <dd>{date(session.session.expiresAt)}</dd>
              </div>
            </dl>
          </Panel>
          <Panel title="Настройки профиля" className="profile-navigation">
            <Link to="/profile/appearance">
              <Palette size={18} />
              <div>
                <strong>Оформление</strong>
                <span>Цветовая тема интерфейса</span>
              </div>
              <ChevronRight size={15} />
            </Link>
            <Link to="/profile/sessions">
              <Laptop size={18} />
              <div>
                <strong>Сессии</strong>
                <span>Устройства и активные входы</span>
              </div>
              <ChevronRight size={15} />
            </Link>
            <Link to="/profile/password">
              <KeyRound size={18} />
              <div>
                <strong>Пароль</strong>
                <span>Изменить пароль входа</span>
              </div>
              <ChevronRight size={15} />
            </Link>
            <Link to="/profile/telegram">
              <Send size={18} />
              <div>
                <strong>Уведомления в Telegram</strong>
                <span>Подключение бота и настройки по проектам</span>
              </div>
              <ChevronRight size={15} />
            </Link>
            {(session.integrations?.telegramEnabled || session.user.telegram) && (
              <Link to="/profile/telegram-login">
                <Send size={18} />
                <div>
                  <strong>Вход через Telegram</strong>
                </div>
                <ChevronRight size={15} />
              </Link>
            )}
          </Panel>
        </div>
      )}
      {view === 'password' && (
        <Panel>
          <form
            className="form"
            onSubmit={async (e) => {
              const data = formData(e)
              if (await password.run('/me/password', { method: 'POST', body: data })) signedOut()
            }}
          >
            <Field label="Текущий пароль">
              <ControlInput
                type="password"
                name="currentPassword"
                required
                autoComplete="current-password"
              />
            </Field>
            <Field label="Новый пароль">
              <ControlInput
                type="password"
                name="newPassword"
                minLength={12}
                maxLength={128}
                required
                autoComplete="new-password"
              />
            </Field>
            <p className="subtitle">После смены пароля все сессии завершатся.</p>
            <CommandFeedback command={password} />
            <Submit busy={password.busy}>Изменить пароль</Submit>
          </form>
        </Panel>
      )}
      {!view && (
        <Panel title="Мои права">
          {session.session.permissions.includes('*') ? (
            <KV label="Доступ">Администратор платформы</KV>
          ) : (
            <Table
              heads={['Роль', 'Область', 'Разрешения']}
              rows={session.memberships.map((m) => {
                const role = session.roles.find((r) => r.id === m.roleId)
                return [
                  role?.name ?? m.roleId,
                  m.scope.type === 'platform' ? 'Платформа' : m.scope.projectId,
                  <details>
                    <summary>Разрешения</summary>
                    <ul>
                      {role?.permissions.map((p) => (
                        <li className="mono" key={p}>
                          {p}
                        </li>
                      ))}
                    </ul>
                  </details>,
                ]
              })}
            />
          )}
        </Panel>
      )}
      {view === 'sessions' && (
        <Panel>
          <div className="section-filters">
            <Field label="Статус">
              <ControlSelect
                aria-label="Статус сессии"
                value={sessionFilter}
                onChange={(event) => setSessionFilter(event.target.value)}
              >
                <option value="active">Активные</option>
                <option value="inactive">Завершённые</option>
                <option value="all">Все сессии</option>
              </ControlSelect>
            </Field>
          </div>
          <ErrorNotice error={sessions.error} retry={sessions.reload} />
          {sessions.loading && !sessions.data ? (
            <Busy />
          ) : (
            <Table
              heads={['Создана', 'Последняя активность', 'Действует до', 'Статус', '']}
              rows={(sessions.data ?? [])
                .filter((s) => {
                  const active = !s.revoked && new Date(s.expiresAt).getTime() > Date.now()
                  return sessionFilter === 'all' || (sessionFilter === 'active' ? active : !active)
                })
                .map((s) => [
                  <span>
                    {date(s.createdAt)}
                    {s.current && <span className="secondary">Текущая сессия</span>}
                  </span>,
                  date(s.lastSeenAt),
                  date(s.expiresAt),
                  <Status
                    value={
                      s.revoked
                        ? 'revoked'
                        : new Date(s.expiresAt).getTime() <= Date.now()
                          ? 'expired'
                          : 'active'
                    }
                  />,
                  !s.revoked && new Date(s.expiresAt).getTime() > Date.now() && (
                    <ControlButton
                      className="btn"
                      disabled={cmd.busy}
                      onClick={async () => {
                        if (await cmd.run('/me/sessions/' + s.id, { method: 'DELETE' })) {
                          if (s.current) signedOut()
                        }
                      }}
                    >
                      Завершить
                    </ControlButton>
                  ),
                ])}
            />
          )}
          <CommandFeedback command={cmd} />
        </Panel>
      )}
      {view === 'telegram' && <AlertTelegramProfile />}
      {view === 'telegram-login' && (
        <Panel title="Привязка аккаунта для входа">
          <KV label="Профиль">{session.user.telegram?.username ?? 'Не привязан'}</KV>
          {!session.integrations?.telegramEnabled ? (
            <div className="empty">Привязка Telegram не настроена на сервере.</div>
          ) : (
            <form
              className="form"
              onSubmit={async (e) => {
                const form = e.currentTarget
                const d = formData(e)
                if (session.user.telegram) {
                  if (
                    await telegram.run('/me/telegram', {
                      method: 'DELETE',
                      body: { currentPassword: d.currentPassword },
                    })
                  ) {
                    form.reset()
                    setProof(null)
                    void bootstrapFx().catch(() => {})
                  }
                } else {
                  if (!proof) return
                  if (
                    await telegram.run('/me/telegram', {
                      method: 'POST',
                      body: { currentPassword: d.currentPassword, telegram: proof },
                    })
                  ) {
                    form.reset()
                    setProof(null)
                    void bootstrapFx().catch(() => {})
                  }
                }
              }}
            >
              <Field label="Текущий пароль">
                <ControlInput
                  name="currentPassword"
                  type="password"
                  autoComplete="current-password"
                  required
                />
              </Field>
              {!session.user.telegram && (
                <div>
                  <div ref={widget} />
                  {proof && (
                    <p className="subtitle">
                      Telegram: {String(proof.username ?? proof.first_name ?? proof.id)}
                    </p>
                  )}
                  <ErrorNotice error={widgetError} />
                </div>
              )}
              <CommandFeedback command={telegram} />
              <ControlButton
                className="btn primary"
                disabled={telegram.busy || (!session.user.telegram && !proof)}
              >
                {session.user.telegram ? 'Отвязать Telegram' : 'Привязать Telegram'}
              </ControlButton>
            </form>
          )}
        </Panel>
      )}
      {view &&
        !['sessions', 'password', 'telegram', 'telegram-login', 'appearance'].includes(view) && (
          <Empty>Раздел не найден.</Empty>
        )}
    </>
  )
}
