import { useEffect, useRef } from 'react'
import { createEvent, createStore } from 'effector'
import { useUnit } from 'effector-react'
import { AlertCircle, X } from 'lucide-react'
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
          <button className="text-link" type="button" onClick={retry}>
            Обновить данные
          </button>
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
        <button className="text-link" type="button" onClick={retry}>
          Повторить
        </button>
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
    <div className="error-toast">
      <AlertCircle size={18} aria-hidden="true" />
      <div>
        <strong>{errorText(error)}</strong>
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
        {error instanceof ApiError && error.requestId && <small>Запрос: {error.requestId}</small>}
      </div>
      <button
        type="button"
        aria-label="Закрыть уведомление"
        onClick={() => dismissError(notification)}
      >
        <X size={16} />
      </button>
    </div>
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
