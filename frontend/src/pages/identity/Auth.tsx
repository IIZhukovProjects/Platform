import { ButtonLink, ControlInput } from '../../shared/ui/controls'
import { useEffect, useState, useRef } from 'react'
import { useUnit } from 'effector-react'
import { Link, Navigate, useLocation } from 'react-router-dom'
import { loginFx, $session } from '../../entities/session/model'
import {
  Brand,
  Field,
  Submit,
  ErrorNotice,
  useCommand,
  CommandFeedback,
  formData,
} from '../../shared/ui'

export function AuthPage({ invite = false }: { invite?: boolean }) {
  const session = useUnit($session),
    pending = useUnit(loginFx.pending)
  const [error, setError] = useState<unknown>(),
    [accepted, setAccepted] = useState(false)
  const location = useLocation()
  const params = new URLSearchParams(location.search)
  const grafanaResume = params.get('grafanaResume')
  const oidcResume = params.get('oidcResume')
  const resume =
    grafanaResume === '/api/v1/grafana/oauth/launch' ||
    grafanaResume?.startsWith('/api/v1/grafana/oauth/authorize?')
      ? grafanaResume
      : oidcResume?.startsWith('/api/v1/oidc/authorize?')
        ? oidcResume
        : null
  useEffect(() => {
    if (session && !invite && resume) window.location.replace(resume)
  }, [session, invite, resume])
  const token = useRef<string | null>(null)
  // Consume only once; never persist the token or put it in query strings.
  if (invite && token.current === null) {
    token.current = new URLSearchParams(window.location.hash.slice(1)).get('token') ?? ''
    if (window.location.hash)
      window.history.replaceState(
        window.history.state,
        '',
        window.location.pathname + window.location.search,
      )
  }
  const cmd = useCommand()
  if (session && !invite && resume) return null
  if (session && !invite)
    return (
      <Navigate replace to={typeof location.state?.from === 'string' ? location.state.from : '/'} />
    )
  return (
    <main className="auth-page">
      <div className="auth-card">
        <Link to="/" className="brand">
          <Brand />
        </Link>
        <h1>
          {invite ? (accepted ? 'Приглашение принято' : 'Принять приглашение') : 'Вход в платформу'}
        </h1>
        <p className="subtitle">
          {invite
            ? accepted
              ? 'Аккаунт готов. Войдите с выбранным паролем.'
              : 'Заполните профиль и задайте пароль.'
            : 'Ваши серверы, доступы и операции.'}
        </p>
        {accepted ? (
          <ButtonLink className="btn primary" to="/login">
            Перейти ко входу
          </ButtonLink>
        ) : (
          <form
            className="form"
            onSubmit={async (event) => {
              const data = formData(event)
              if (invite) {
                if (
                  await cmd.run('/auth/invitations/accept', {
                    method: 'POST',
                    body: { ...data, token: token.current },
                  })
                ) {
                  token.current = ''
                  setAccepted(true)
                }
              } else {
                setError(undefined)
                try {
                  await loginFx({ login: data.login, password: data.password })
                } catch (e) {
                  setError(e)
                }
              }
            }}
          >
            {invite && (
              <>
                <Field label="Имя">
                  <ControlInput name="name" required maxLength={100} autoComplete="name" />
                </Field>
                <Field label="Email">
                  <ControlInput name="email" type="email" required autoComplete="email" />
                </Field>
              </>
            )}
            <Field
              label="Логин"
              hint={
                invite ? '3–64 символа: латиница, цифры, точка, дефис, подчёркивание.' : undefined
              }
            >
              <ControlInput
                name="login"
                required
                autoComplete="username"
                pattern={invite ? '[a-zA-Z0-9][a-zA-Z0-9_.\\-]{2,63}' : undefined}
              />
            </Field>
            <Field label="Пароль" hint={invite ? 'От 12 до 128 символов.' : undefined}>
              <ControlInput
                name="password"
                type="password"
                required
                minLength={invite ? 12 : 1}
                maxLength={128}
                autoComplete={invite ? 'new-password' : 'current-password'}
              />
            </Field>
            {invite && !token.current && (
              <div className="widget-unavailable">Откройте полную ссылку из приглашения.</div>
            )}
            <ErrorNotice error={error} />
            <CommandFeedback command={cmd} />
            <Submit busy={pending || cmd.busy} disabled={invite && !token.current}>
              {invite ? 'Активировать аккаунт' : 'Войти'}
            </Submit>
          </form>
        )}
      </div>
    </main>
  )
}
