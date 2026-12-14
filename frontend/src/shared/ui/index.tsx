import { JsonCode } from './JsonCode'
import {
  Button,
  Card,
  Label,
  Loader,
  Skeleton,
  Tooltip,
  Tab,
  TabList,
  TabProvider,
} from '@gravity-ui/uikit'
import { DataTable } from './DataTable'
export { DataTable } from './DataTable'
import type { ColumnDef } from '@gravity-ui/table/tanstack'
import { ControlButton } from './controls'
import {
  useId,
  cloneElement,
  isValidElement,
  type ReactElement,
  type ReactNode,
  type FormEvent,
} from 'react'
import { useCommand } from '../api/commands'
export { useCommand } from '../api/commands'
import { Link, useLocation } from 'react-router-dom'
import { ArrowRight, RefreshCw } from 'lucide-react'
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
    <Card view="outlined" className={'panel ' + className}>
      {title && (
        <div className="panel-head">
          <h2>{title}</h2>
          {action}
        </div>
      )}
      {children}
    </Card>
  )
}
export function Empty({ children = 'Пока нет данных' }: { children?: ReactNode }) {
  return <div className="empty">{children}</div>
}
export function Busy({ page = false }: { page?: boolean }) {
  return page ? (
    <div role="status" aria-label="Загрузка страницы" className="page-loading">
      <Loader size="m" />
    </div>
  ) : (
    <div role="status" aria-label="Загрузка данных" className="content-skeleton">
      <div aria-hidden="true">
        <Skeleton animation="pulse" height={16} width="42%" />
        <Skeleton animation="pulse" height={12} width="85%" />
        <Skeleton animation="pulse" height={12} width="65%" />
      </div>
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
  const theme = ['failed', 'disabled', 'revoked'].includes(value ?? '')
    ? 'danger'
    : ['never', 'superseded', 'expired', 'archived', 'draft', 'stopped'].includes(value ?? '')
      ? 'normal'
      : ['queued', 'running', 'preparing'].includes(value ?? '')
        ? 'info'
        : [
              'unknown',
              'stale',
              'needs_attention',
              'cancel_requested',
              'missing',
              'degraded',
              'outcome-unknown',
            ].includes(value ?? '')
          ? 'warning'
          : 'success'
  return (
    <Label size="xs" theme={theme}>
      {value ? (labels[value] ?? value) : 'Нет данных'}
    </Label>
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
  const location = useLocation()
  return (
    <TabProvider value={location.pathname}>
      <TabList className="ui-tabs" contentOverflow="scroll" aria-label="Разделы страницы">
        {items.map(([to, label]) => (
          <Tab key={to} value={to} component={Link} to={to}>
            {label}
          </Tab>
        ))}
      </TabList>
    </TabProvider>
  )
}
// TanStack renders this function as a component. Keep its identity stable so
// rerendering a row does not remount its controls and operation subscriptions.
const renderTableCell: ColumnDef<ReactNode[]>['cell'] = (context) =>
  context.row.original[Number(context.column.id)]

export function Table({
  heads,
  rows,
  rowKeys,
}: {
  heads: string[]
  rows: ReactNode[][]
  rowKeys?: (string | number)[]
}) {
  const columns: ColumnDef<ReactNode[]>[] = heads.map((header, index) => ({
    id: String(index),
    header,
    cell: renderTableCell,
    enableSorting: false,
  }))
  return rows.length ? <DataTable columns={columns} data={rows} rowKeys={rowKeys} /> : <Empty />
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
  const generated = useId(),
    errorId = generated + '-error',
    hintId = generated + '-hint'
  const child = isValidElement(children)
    ? (children as ReactElement<{ id?: string; 'aria-describedby'?: string }>)
    : null
  const id = child?.props.id ?? generated
  const description = [child?.props['aria-describedby'], hint ? hintId : undefined, errorId]
    .filter(Boolean)
    .join(' ')
  return (
    <div className="field">
      <label htmlFor={id}>{label}</label>
      {child ? cloneElement(child, { id, 'aria-describedby': description }) : children}
      {hint && <small id={hintId}>{hint}</small>}
      <small id={errorId} className="field-error" data-field-error aria-live="polite" />
    </div>
  )
}
export function JsonView({ value }: { value: unknown }) {
  return <JsonCode value={value} />
}
export function ActionLink({ to, children }: { to: string; children: ReactNode }) {
  return (
    <Link className="text-link" to={to}>
      {children}
      <ArrowRight size={13} />
    </Link>
  )
}
export function Refresh({
  onClick,
  busy = false,
  iconOnly = true,
}: {
  onClick: () => void
  busy?: boolean
  iconOnly?: boolean
}) {
  return (
    <Tooltip content="Обновить" openDelay={150}>
      <span className="project-action-anchor">
        <ControlButton
          type="button"
          className="btn"
          onClick={onClick}
          disabled={busy}
          aria-busy={busy}
          aria-label={iconOnly ? 'Обновить' : undefined}
          title={iconOnly ? 'Обновить' : undefined}
        >
          <RefreshCw />
          {!iconOnly && 'Обновить'}
        </ControlButton>
      </span>
    </Tooltip>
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
    <Button className="ui-button" view="action" loading={busy} disabled={disabled} type="submit">
      {children}
    </Button>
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
