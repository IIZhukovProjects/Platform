import { PageBreadcrumb } from '../../shared/ui/PageBreadcrumb'
import { useState } from 'react'
import { Link, useNavigate } from 'react-router-dom'
import { useUnit } from 'effector-react'
import { Server, Plus } from 'lucide-react'
import { $session, allows } from '../../entities/session/model'
import { useResource } from '../../shared/api/model'
import {
  single,
  values,
  type Envelope,
  type MetricSeries,
  type Operation,
  type Vps,
} from '../../shared/api/types'
import {
  Heading,
  Panel,
  Status,
  Empty,
  Field,
  Submit,
  useCommand,
  CommandFeedback,
  validateJson,
  formData,
  ErrorNotice,
  Busy,
  bytes,
  percent,
  Refresh,
  date,
} from '../../shared/ui'

type HostMetricSeries = MetricSeries & { target: { type: 'vps'; id: string } }
type HostMetricsBatch = Envelope<HostMetricSeries> & {
  errors: Record<string, { code: string; message: string }>
}

function VpsRow({
  v,
  metrics,
  metricError,
}: {
  v: Vps
  metrics?: Map<string, number | null | undefined>
  metricError?: string
}) {
  const heads = ['Сервер', 'Статус', 'CPU', 'RAM', 'Диск', 'Наблюдение']
  const row = [
    <Link to={'/vps/' + v.id} className="cell-title">
      <span className="app-icon">
        <Server />
      </span>
      <span className="name">
        {v.name}
        <span className="secondary mono">
          {v.ssh.host} · {v.region?.name ?? v.os?.name ?? 'VPS'}
        </span>
      </span>
    </Link>,
    <Status value={v.preparationState === 'ready' ? v.availability : v.preparationState} />,
    <span title={metricError} aria-label={metricError}>
      {percent(metrics?.get('cpu_usage_ratio'))}
    </span>,
    <span title={metricError} aria-label={metricError}>
      {bytes(metrics?.get('memory_used_bytes'))}
    </span>,
    <span title={metricError} aria-label={metricError}>
      {bytes(metrics?.get('disk_used_bytes'))}
    </span>,
    <span>
      <Status value={v.observation.freshness} />
      <span className="secondary">{date(v.lastSeenAt)}</span>
    </span>,
  ]
  return (
    <tr>
      {row.map((cell, index) => (
        <td key={heads[index]} data-label={heads[index]}>
          {cell}
        </td>
      ))}
    </tr>
  )
}

function VpsTable({ hosts }: { hosts: Vps[] }) {
  const session = useUnit($session)
  const readMetrics = allows(session, 'vps.metrics.read')
  const ids = hosts
    .filter((v) => readMetrics && v.preparationState === 'ready')
    .map((v) => v.id)
    .sort()
  const query = useResource<HostMetricsBatch>(
    ids.length ? '/vps/metrics/latest?ids=' + encodeURIComponent(ids.join(',')) : null,
    30000,
  )
  const byHost = new Map<string, Map<string, number | null | undefined>>()
  for (const series of values(query.data, 'metricSeries')) {
    if (!ids.includes(series.target.id) || query.data?.errors[series.target.id]) continue
    const metrics = byHost.get(series.target.id) ?? new Map()
    metrics.set(series.metric, series.points.at(-1)?.[1])
    byHost.set(series.target.id, metrics)
  }
  if (!hosts.length) return <Empty />
  return (
    <>
      <ErrorNotice error={query.error} retry={query.reload} stale={!!query.data} />
      <div className="table-wrap responsive-table">
        <table>
          <thead>
            <tr>
              {['Сервер', 'Статус', 'CPU', 'RAM', 'Диск', 'Наблюдение'].map((column) => (
                <th key={column} scope="col">
                  {column}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {hosts.map((v) => {
              const error = query.data?.errors[v.id]
              return (
                <VpsRow
                  key={v.id}
                  v={v}
                  metrics={byHost.get(v.id)}
                  metricError={
                    error?.code === 'FORBIDDEN'
                      ? 'Нет доступа к метрикам сервера'
                      : error || query.error
                        ? 'Метрики временно недоступны'
                        : undefined
                  }
                />
              )
            })}
          </tbody>
        </table>
      </div>
    </>
  )
}
export function VpsListPage() {
  const session = useUnit($session),
    [q, setQ] = useState(''),
    [status, setStatus] = useState(''),
    [cursor, setCursor] = useState(''),
    [history, setHistory] = useState<string[]>([])
  const params = new URLSearchParams({ limit: '25' })
  if (q) params.set('q', q)
  if (status) params.set('preparationState', status)
  if (cursor) params.set('cursor', cursor)
  const query = useResource<Envelope<Vps>>(
    allows(session, 'vps.read') ? '/vps?' + params.toString() : null,
    15000,
  )
  const hosts = values(query.data, 'vps')
  return (
    <>
      <Heading
        title="Серверы"
        actions={
          <>
            <Refresh onClick={query.reload} busy={query.loading} />
            {allows(session, 'vps.create', []) && (
              <Link className="btn primary desktop-control" to="/vps/new">
                <Plus />
                Добавить сервер
              </Link>
            )}
          </>
        }
      />
      <ErrorNotice error={query.error} retry={query.reload} stale={!!query.data} />
      {!allows(session, 'vps.read') ? (
        <Panel>
          <div className="empty">Нет доступа к VPS. Назначения доступны в профиле.</div>
        </Panel>
      ) : (
        <Panel>
          <form
            className="section-filters vps-list-filters"
            onSubmit={(e) => {
              e.preventDefault()
              const d = new FormData(e.currentTarget)
              setQ(String(d.get('q') ?? ''))
              setStatus(String(d.get('status') ?? ''))
              setCursor('')
              setHistory([])
            }}
          >
            <Field label="Поиск">
              <input
                type="search"
                name="q"
                aria-label="Поиск серверов"
                placeholder="Название или адрес"
              />
            </Field>
            <Field label="Состояние">
              <select name="status" aria-label="Состояние подготовки">
                <option value="">Все состояния</option>
                <option value="ready">Готов</option>
                <option value="preparing">Подготовка</option>
                <option value="failed">Ошибка</option>
                <option value="unprepared">Не подготовлен</option>
              </select>
            </Field>
            <button className="btn">Найти</button>
          </form>

          {(!query.error || query.data) &&
            (query.loading && !query.data ? <Busy /> : <VpsTable hosts={hosts} />)}
          {query.data && (query.data.page?.hasMore || history.length > 0) && (
            <div className="panel-footer">
              <span>
                {query.data?.page?.total != null
                  ? `Всего: ${query.data.page.total}`
                  : `В выборке: ${hosts.length}`}
              </span>
              <span className="row-actions">
                <button
                  className="btn"
                  disabled={query.loading || !history.length}
                  onClick={() => {
                    setCursor(history.at(-1) ?? '')
                    setHistory(history.slice(0, -1))
                  }}
                >
                  Назад
                </button>
                <button
                  className="btn"
                  disabled={query.loading || !query.data?.page?.nextCursor}
                  onClick={() => {
                    setHistory([...history, cursor])
                    setCursor(query.data?.page?.nextCursor ?? '')
                  }}
                >
                  Далее
                </button>
              </span>
            </div>
          )}
        </Panel>
      )}
    </>
  )
}
export function AddVpsPage() {
  const cmd = useCommand(),
    navigate = useNavigate(),
    session = useUnit($session),
    [auth, setAuth] = useState('password')
  if (!allows(session, 'vps.create', []))
    return <ErrorNotice error={new Error('Недостаточно прав для добавления VPS.')} />
  return (
    <>
      <PageBreadcrumb items={[{ label: 'Серверы', to: '/vps' }]} />
      <Heading title="Добавить сервер" />
      <div className="mobile-only notice">Добавление сервера доступно в полной версии.</div>
      <div className="desktop-control">
        <Panel title="Подключение">
          <form
            className="form"
            onSubmit={async (e) => {
              const d = formData(e)
              const response = (await cmd.run(
                '/vps',
                {
                  method: 'POST',
                  body: {
                    name: d.name,
                    ssh: {
                      host: d.host,
                      port: Number(d.port),
                      username: d.username,
                      [auth]: d.credential,
                      expectedFingerprint: d.fingerprint || undefined,
                    },
                    labels: d.labels ? JSON.parse(d.labels) : {},
                  },
                },
                true,
              )) as Envelope<Operation> | undefined
              const op = single(response, 'operations')
              if (op) navigate('/operations/' + op.id)
            }}
          >
            <Field label="Название">
              <input
                name="name"
                required
                pattern="[a-z][a-z0-9\-]{0,48}"
                placeholder="production-01"
              />
            </Field>
            <div className="form-row">
              <Field label="Адрес SSH">
                <input
                  name="host"
                  required
                  autoComplete="off"
                  pattern="[^\s\/?#@]+"
                  title="Введите IP или имя хоста без протокола и пути."
                />
              </Field>
              <Field label="Порт">
                <input name="port" type="number" min={1} max={65535} defaultValue={22} required />
              </Field>
            </div>
            <Field label="Пользователь SSH">
              <input name="username" defaultValue="root" required autoComplete="off" />
            </Field>
            <Field label="Авторизация">
              <select value={auth} onChange={(e) => setAuth(e.target.value)}>
                <option value="password">Пароль</option>
                <option value="privateKey">Приватный ключ</option>
              </select>
            </Field>
            <Field label={auth === 'password' ? 'Пароль SSH' : 'Приватный ключ'}>
              {auth === 'password' ? (
                <input name="credential" type="password" required autoComplete="new-password" />
              ) : (
                <textarea name="credential" required rows={5} spellCheck={false} />
              )}
            </Field>
            <Field
              label="Ожидаемый fingerprint"
              hint="Проверьте ключ по независимому каналу. Если ключ неизвестен, подтвердите его на странице SSH."
            >
              <input name="fingerprint" placeholder="SHA256:…" autoComplete="off" />
            </Field>
            <Field label="Метки (JSON, необязательно)">
              <input
                name="labels"
                onInput={validateJson}
                placeholder={'{"environment":"production"}'}
              />
            </Field>
            <CommandFeedback command={cmd} />
            <Submit busy={cmd.busy}>Добавить сервер</Submit>
          </form>
        </Panel>
      </div>
    </>
  )
}
