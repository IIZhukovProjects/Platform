import { Alert } from '@gravity-ui/uikit'
import { ControlButton } from './controls'
import { SwipeDismiss } from './SwipeDismiss'
import { useEffect, useRef } from 'react'
import { createEvent, createStore } from 'effector'
import { useUnit } from 'effector-react'
import { ApiError } from '../api/client'
import { clearCache, errorText, isRevisionError } from '../api/model'
import { showServerErrors } from './validation'

type Notification = { error: unknown; key: string; at: number }
const reportError = createEvent<unknown>()
const dismissError = createEvent<Notification>()
const recent = new Map<string, number>()
const $errors = createStore<Notification[]>([])
  .on(reportError, (errors, error) => {
    const key = JSON.stringify([
      errorText(error),
      error instanceof ApiError ? [error.status, error.code, error.fields] : null,
    ])
    const at = Date.now()
    for (const [fingerprint, timestamp] of recent) {
      if (at - timestamp >= 15000) recent.delete(fingerprint)
    }
    if (recent.has(key)) return errors
    recent.set(key, at)
    return [...errors.filter((notice) => notice.key !== key).slice(-3), { error, key, at }]
  })
  .on(dismissError, (errors, notification) => errors.filter((error) => error !== notification))
  .reset(clearCache)

export type SessionNotification = {
  id: string
  title: string
  at: number
  path: string
  message: string
  status?: number
  code?: string
  requestId?: string
  traceId?: string
  clientStack?: string
}
// Diagnostics remain in memory. Never retain response bodies, headers or query strings.
function diagnosticText(text: string) {
  return text
    .replace(/https?:\/\/[^\s)]+/g, (value) => {
      try {
        const url = new URL(value)
        return url.origin + url.pathname
      } catch {
        return '[URL]'
      }
    })
    .replace(/(bearer\s+)[^\s]+/gi, '$1[скрыто]')
    .replace(/((?:password|token|secret|authorization|cookie)\s*[=:]\s*)[^\s,;]+/gi, '$1[скрыто]')
    .slice(0, 8000)
}
export const activityReported = createEvent<{
  id: string
  title: string
  message: string
  path: string
}>()
export const notificationDismissed = createEvent<string>()
export const notificationsCleared = createEvent()
export const notificationsSeen = createEvent()
export const $notificationSeenAt = createStore(0)
  .on(notificationsSeen, () => Date.now())
  .reset(clearCache)
export const $notificationHistory = createStore<SessionNotification[]>([])
  .on(reportError, (history, error) => {
    const at = Date.now(),
      path = window.location.pathname
    const title = error instanceof ApiError ? `Ошибка API (${error.status})` : 'Ошибка интерфейса'
    if (history.some((item) => item.title === title && item.path === path && at - item.at < 15000))
      return history
    const api = error instanceof ApiError ? error : undefined
    return [
      {
        id: crypto.randomUUID(),
        title,
        at,
        path,
        message: diagnosticText(error instanceof Error ? error.message : 'Неизвестная ошибка'),
        status: api?.status,
        code: api?.code,
        requestId: api?.requestId,
        traceId: api?.traceId,
        clientStack: !api && error instanceof Error ? diagnosticText(error.stack ?? '') : undefined,
      },
      ...history,
    ].slice(0, 40)
  })
  .on(activityReported, (history, item) =>
    [{ ...item, at: Date.now() }, ...history.filter((row) => row.id !== item.id)].slice(0, 40),
  )
  .on(notificationDismissed, (history, id) => history.filter((item) => item.id !== id))
  .reset(clearCache, notificationsCleared)

clearCache.watch(() => recent.clear())

export function ErrorNotice({
  error,
  retry,
  widget = Boolean(retry),
  stale = false,
}: {
  error: unknown
  retry?: () => void
  widget?: boolean
  stale?: boolean
}) {
  const anchor = useRef<HTMLSpanElement>(null)
  useEffect(() => {
    if (!error) return
    reportError(error)
    if (!widget && error instanceof ApiError) {
      showServerErrors(anchor.current?.closest('form'), error.fields)
    }
  }, [error, widget])

  if (!error) return null
  if (!widget)
    return (
      <>
        <span ref={anchor} hidden />
        {retry && isRevisionError(error) && (
          <ControlButton className="text-link" type="button" onClick={retry}>
            Обновить данные
          </ControlButton>
        )}
      </>
    )
  return (
    <div className="widget-unavailable" role="status">
      <span>
        {stale
          ? 'Не удалось обновить. Показаны последние загруженные данные.'
          : 'Не удалось загрузить данные'}
      </span>
      {retry && (
        <ControlButton className="text-link" type="button" onClick={retry}>
          Повторить
        </ControlButton>
      )}
    </div>
  )
}

function ErrorToast({ notification }: { notification: Notification }) {
  const { error } = notification
  useEffect(() => {
    const timer = setTimeout(() => dismissError(notification), 15000)
    return () => clearTimeout(timer)
  }, [notification])
  return (
    <SwipeDismiss
      label={errorText(error)}
      onDismiss={() => dismissError(notification)}
      showClose={false}
    >
      <Alert
        className="ui-error-toast"
        theme="danger"
        title={errorText(error)}
        onClose={() => dismissError(notification)}
        message={
          <>
            {isRevisionError(error) && <p>Обновите данные перед повторным сохранением.</p>}
            {error instanceof ApiError && error.fields.length > 0 && (
              <ul>
                {error.fields.map((field, i) => (
                  <li key={i}>
                    {field.path ? field.path + ': ' : ''}
                    {field.message}
                  </li>
                ))}
              </ul>
            )}
            {error instanceof ApiError && error.requestId && (
              <small>Запрос: {error.requestId}</small>
            )}
          </>
        }
      />
    </SwipeDismiss>
  )
}

export function Notifications() {
  const errors = useUnit($errors)
  return (
    <div
      className="error-toasts"
      role="region"
      aria-label="Ошибки"
      aria-live="polite"
      aria-relevant="additions"
    >
      {errors.map((notice) => (
        <ErrorToast key={notice.key + notice.at} notification={notice} />
      ))}
    </div>
  )
}
