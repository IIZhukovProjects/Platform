import { useId, type ReactNode, type FormEvent } from 'react'
import { useCommand } from '../api/commands'
export { useCommand } from '../api/commands'
import { Link, NavLink } from 'react-router-dom'
import { ArrowRight, RefreshCw, LoaderCircle } from 'lucide-react'
import { ErrorNotice } from './feedback'
export { ErrorNotice, Notifications } from './feedback'
export { FormValidation } from './validation'

export function Brand() {
  return (
    <>
      PLAT<span>FO</span>RM
    </>
  )
}
export function Heading({
  title,
  subtitle,
  actions,
}: {
  title: string
  subtitle?: string
  actions?: ReactNode
}) {
  return (
    <div className="page-heading">
      <div>
        <h1>{title}</h1>
        {subtitle && <p className="subtitle">{subtitle}</p>}
      </div>
      {actions && <div className="actions">{actions}</div>}
    </div>
  )
}
export function Panel({
  title,
  children,
  action,
  className = '',
}: {
  title?: string
  children: ReactNode
  action?: ReactNode
  className?: string
}) {
  return (
    <section className={'panel ' + className}>
      {title && (
        <div className="panel-head">
          <h2>{title}</h2>
          {action}
        </div>
      )}
      {children}
    </section>
  )
}
export function Empty({ children = 'Пока нет данных' }: { children?: ReactNode }) {
  return <div className="empty">{children}</div>
}
export function Busy() {
  return (
    <div role="status" className="empty">
      <LoaderCircle size={18} className="spin" /> Загрузка…
    </div>
  )
}
export function Status({ value }: { value?: string | null }) {
  const labels: Record<string, string> = {
    pending: 'Ожидает установки',
    deploying: 'Устанавливается',
    deployed: 'Установлена',
    available: 'Доступна',
    unavailable: 'Недоступна',
    archived: 'В архиве',
    expired: 'Истёк',
    degraded: 'Частично доступен',
    'outcome-unknown': 'Исход неизвестен',
    draft: 'Черновик',
    registered: 'Зарегистрирован',
    stopped: 'Остановлен',
    provisioning: 'Подготовка',
    'best-effort': 'Best effort',
    idle: 'Не подключён',
    never: 'Не синхронизирован',
    present: 'В каталоге',
    missing: 'Missing',
    superseded: 'Заменена',
    offline: 'Нет связи',
    ready: 'Готов',
    reachable: 'Доступен',
    unknown: 'Неизвестно',
    preparing: 'Подготовка',
    unprepared: 'Не подготовлен',
    failed: 'Ошибка',
    running: 'Выполняется',
    queued: 'В очереди',
    succeeded: 'Завершено',
    cancelled: 'Отменено',
    cancel_requested: 'Запрошена отмена',
    needs_attention: 'Требует внимания',
    active: 'Активен',
    invited: 'Приглашён',
    disabled: 'Отключён',
    revoked: 'Отозван',
    fresh: 'Актуально',
    stale: 'Устарело',
    verified: 'Подтверждён',
    connected: 'Подключён',
    closed: 'Закрыт',
  }
  return (
    <span
      className={
        'badge ' +
        (['failed', 'disabled', 'revoked'].includes(value ?? '')
          ? 'red'
          : ['never', 'superseded', 'expired', 'archived', 'draft', 'stopped'].includes(value ?? '')
            ? 'gray'
            : ['queued', 'running', 'preparing'].includes(value ?? '')
              ? 'blue'
              : [
                    'unknown',
                    'stale',
                    'needs_attention',
                    'cancel_requested',
                    'missing',
                    'degraded',
                    'outcome-unknown',
                  ].includes(value ?? '')
                ? 'amber'
                : '')
      }
    >
      <i className="dot" />
      {value ? (labels[value] ?? value) : 'Нет данных'}
    </span>
  )
}
export function KV({ label, children }: { label: string; children: ReactNode }) {
  return (
    <div className="kv">
      <span>{label}</span>
      <span>{children ?? '—'}</span>
    </div>
  )
}
export function Tabs({ items }: { items: [string, string][] }) {
  return (
    <nav className="tabs" aria-label="Разделы страницы">
      {items.map(([to, label]) => (
        <NavLink
          key={to}
          to={to}
          end
          className={({ isActive }) => 'tab ' + (isActive ? 'active' : '')}
        >
          {label}
        </NavLink>
      ))}
    </nav>
  )
}
export function Table({
  heads,
  rows,
  rowKeys,
}: {
  heads: string[]
  rows: ReactNode[][]
  rowKeys?: (string | number)[]
}) {
  return rows.length ? (
    <div className="table-wrap responsive-table">
      <table>
        <thead>
          <tr>
            {heads.map((h) => (
              <th key={h} scope="col">
                {h}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {rows.map((cells, i) => (
            <tr key={rowKeys?.[i] ?? i}>
              {cells.map((cell, j) => (
                <td key={j} data-label={heads[j]}>
                  {cell}
                </td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  ) : (
    <Empty />
  )
}
export function Field({
  label,
  children,
  hint,
}: {
  label: string
  children: ReactNode
  hint?: string
}) {
  const errorId = useId()
  return (
    <label className="field">
      <span>{label}</span>
      {children}
      {hint && <small>{hint}</small>}
      <small id={errorId} className="field-error" data-field-error aria-live="polite" />
    </label>
  )
}
export function JsonView({ value }: { value: unknown }) {
  return <pre className="log">{JSON.stringify(value, null, 2)}</pre>
}
export function ActionLink({ to, children }: { to: string; children: ReactNode }) {
  return (
    <Link className="text-link" to={to}>
      {children}
      <ArrowRight size={13} />
    </Link>
  )
}
export function Refresh({ onClick, busy = false }: { onClick: () => void; busy?: boolean }) {
  return (
    <button type="button" className="btn" onClick={onClick} disabled={busy} aria-busy={busy}>
      <RefreshCw className={busy ? 'spin' : undefined} aria-hidden="true" />
      Обновить
    </button>
  )
}
export const date = (v?: string | number | null) =>
  v == null
    ? '—'
    : new Date(typeof v === 'number' ? v * 1000 : v).toLocaleString('ru-RU', {
        dateStyle: 'short',
        timeStyle: 'short',
      })
export const bytes = (n?: number | null) =>
  n == null
    ? '—'
    : n >= 1073741824
      ? `${(n / 1073741824).toFixed(1)} ГБ`
      : `${Math.round(n / 1048576)} МБ`
export const percent = (n?: number | null) => (n == null ? '—' : `${Math.round(n * 100)}%`)

export function CommandFeedback({ command }: { command: ReturnType<typeof useCommand> }) {
  return <ErrorNotice error={command.error} />
}
export function Submit({
  busy,
  disabled = false,
  children = 'Сохранить',
}: {
  busy: boolean
  disabled?: boolean
  children?: ReactNode
}) {
  return (
    <button
      className="btn primary submit-button"
      disabled={busy || disabled}
      aria-busy={busy}
      type="submit"
    >
      <LoaderCircle size={14} className="spin submit-spinner" aria-hidden="true" />
      {children}
    </button>
  )
}
export function formData(event: FormEvent<HTMLFormElement>) {
  event.preventDefault()
  return Object.fromEntries(new FormData(event.currentTarget)) as Record<string, string>
}

export function validateJson(
  event: import('react').FormEvent<HTMLInputElement | HTMLTextAreaElement>,
  kind: 'object' | 'arguments' = 'object',
) {
  const input = event.currentTarget
  if (!input.value.trim()) {
    input.setCustomValidity('')
    return
  }
  try {
    const value = JSON.parse(input.value)
    const valid =
      kind === 'arguments'
        ? Array.isArray(value) &&
          value.length > 0 &&
          value.every((item) => typeof item === 'string')
        : value &&
          !Array.isArray(value) &&
          typeof value === 'object' &&
          Object.values(value).every((item) => typeof item === 'string')
    if (!valid) throw new Error()
    input.setCustomValidity('')
  } catch {
    input.setCustomValidity(
      kind === 'arguments'
        ? 'Укажите команду и аргументы в виде JSON-массива строк.'
        : 'Введите корректный JSON-объект со строковыми значениями.',
    )
  }
}
