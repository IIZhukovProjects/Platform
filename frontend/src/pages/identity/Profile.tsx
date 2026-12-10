import { ControlButton, ControlInput } from '../../shared/ui/controls'
import { ChevronRight, KeyRound, Laptop, Send } from 'lucide-react'
import { Link, useParams } from 'react-router-dom'
import { PageBreadcrumb } from '../../shared/ui/PageBreadcrumb'
import { useUnit } from 'effector-react'
import { useEffect, useRef, useState } from 'react'
import { $session, signedOut, bootstrapFx } from '../../entities/session/model'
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
  const session = useUnit($session)!,
    cmd = useCommand(),
    password = useCommand(),
    telegram = useCommand()
  const sessions = useResource<Session[]>(view === 'sessions' ? '/me/sessions' : null)
  const [proof, setProof] = useState<Record<string, unknown> | null>(null)
  const widget = useRef<HTMLDivElement>(null)
  const [widgetError, setWidgetError] = useState<Error | null>(null)
  useEffect(() => {
    if (
      view !== 'telegram' ||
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
  return (
    <>
      {view && <PageBreadcrumb items={[{ label: 'Профиль', to: '/profile' }]} />}
      <Heading
        title={
          view === 'sessions'
            ? 'Сессии'
            : view === 'password'
              ? 'Смена пароля'
              : view === 'telegram'
                ? 'Telegram'
                : 'Профиль'
        }
      />
      {!view && (
        <div className="section-columns">
          <Panel title="Учётная запись">
            <KV label="Имя">{session.user.name}</KV>
            <KV label="Логин">{session.user.login}</KV>
            <KV label="Email">{session.user.email}</KV>
            <KV label="Доступ">
              {session.user.platformRole === 'administrator' ? 'Администратор' : 'Участник'}
            </KV>
            <KV label="Сессия действует до">{date(session.session.expiresAt)}</KV>
          </Panel>
          <Panel>
            <Link className="access-user-link" to="/profile/sessions">
              <Laptop size={16} aria-hidden="true" /> Сессии{' '}
              <ChevronRight size={14} aria-hidden="true" />
            </Link>
            <Link className="access-user-link" to="/profile/password">
              <KeyRound size={16} aria-hidden="true" /> Сменить пароль{' '}
              <ChevronRight size={14} aria-hidden="true" />
            </Link>
            <Link className="access-user-link" to="/profile/telegram">
              <Send size={16} aria-hidden="true" /> Telegram{' '}
              <ChevronRight size={14} aria-hidden="true" />
            </Link>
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
          <ErrorNotice error={sessions.error} retry={sessions.reload} />
          {sessions.loading && !sessions.data ? (
            <Busy />
          ) : (
            <Table
              heads={['Создана', 'Последняя активность', 'Действует до', 'Статус', '']}
              rows={(sessions.data ?? []).map((s) => [
                <span>
                  {date(s.createdAt)}
                  {s.current && <span className="secondary">Текущая сессия</span>}
                </span>,
                date(s.lastSeenAt),
                date(s.expiresAt),
                <Status value={s.revoked ? 'revoked' : 'active'} />,
                !s.revoked && (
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
      {view === 'telegram' && (
        <>
          <AlertTelegramProfile />
          <Panel title="Привязка Telegram">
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
        </>
      )}
      {view && !['sessions', 'password', 'telegram'].includes(view) && (
        <Empty>Раздел не найден.</Empty>
      )}
    </>
  )
}
