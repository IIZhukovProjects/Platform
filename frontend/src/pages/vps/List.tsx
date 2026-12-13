import { VpsStatus, usageLabel } from './status'
import type { ColumnDef } from '@gravity-ui/table/tanstack'
import { DataTable } from '../../shared/ui/DataTable'
import {
  ButtonLink,
  ControlButton,
  ControlInput,
  ControlSelect,
  ControlTextarea,
} from '../../shared/ui/controls'
import { PageBreadcrumb } from '../../shared/ui/PageBreadcrumb'
import { useState, useEffect } from 'react'
import { Link, useNavigate } from 'react-router-dom'
import { useUnit } from 'effector-react'
import { Server, Plus } from 'lucide-react'
import { $session, allows } from '../../entities/session/model'
import { ApiError } from '../../shared/api/client'
import { useResource } from '../../shared/api/model'
import {
  single,
  values,
  type Envelope,
  type Operation,
  type Vps,
  type MetricSeries,
} from '../../shared/api/types'
import {
  Heading,
  Panel,
  Empty,
  Field,
  Submit,
  useCommand,
  CommandFeedback,
  validateJson,
  formData,
  ErrorNotice,
  Busy,
  Refresh,
} from '../../shared/ui'

type HostMetricsBatch = Envelope<MetricSeries & { target: { type: 'vps'; id: string } }> & {
  errors: Record<string, { code: string; message: string }>
}
function VpsTable({ hosts }: { hosts: Vps[] }) {
  const session = useUnit($session),
    readMetrics = allows(session, 'vps.metrics.read')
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
    if (!ids.includes(series.target.id) || query.data?.errors?.[series.target.id]) continue
    const metrics = byHost.get(series.target.id) ?? new Map()
    metrics.set(series.metric, series.points.at(-1)?.[1])
    byHost.set(series.target.id, metrics)
  }
  const metric = (v: Vps, kind: 'cpu' | 'memory' | 'disk') => {
    const error = query.data?.errors?.[v.id],
      message =
        error?.code === 'FORBIDDEN'
          ? 'Нет доступа к метрикам сервера'
          : error || query.error
            ? 'Метрики временно недоступны'
            : undefined
    const measured = byHost
      .get(v.id)
      ?.get(
        kind === 'cpu'
          ? 'cpu_usage_ratio'
          : kind === 'memory'
            ? 'memory_used_bytes'
            : 'disk_used_bytes',
      )
    const fallback = v.usage
      ? kind === 'cpu'
        ? v.usage.cpuRatio
        : kind === 'memory'
          ? v.usage.memoryUsedBytes
          : v.usage.diskUsedBytes
      : undefined
    const value = readMetrics ? (measured ?? fallback) : undefined
    const hint =
      !readMetrics || error?.code === 'FORBIDDEN'
        ? 'Нет доступа к метрикам'
        : measured != null
          ? 'Измерение сборщика'
          : fallback != null
            ? v.observation.freshness === 'fresh'
              ? 'Наблюдения агента'
              : 'Последние наблюдения агента · устарели'
            : (message ?? 'Нет измерений')
    return (
      <span title={hint} aria-label={hint} className="vps-usage">
        <strong>{usageLabel(kind, value, v).split(' / ')[0]}</strong>
        <span> / {usageLabel(kind, value, v).split(' / ')[1]}</span>
      </span>
    )
  }

  const columns: ColumnDef<Vps>[] = [
    {
      id: 'name',
      header: 'Сервер',
      cell: ({ row: { original: v } }) => (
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
        </Link>
      ),
    },
    ...(['cpu', 'memory', 'disk'] as const).map((kind) => ({
      id: kind,
      header: kind === 'cpu' ? 'CPU' : kind === 'memory' ? 'RAM' : 'Диск',
      cell: ({ row: { original: v } }: { row: { original: Vps } }) => metric(v, kind),
    })),
    { id: 'status', header: 'Статус', cell: ({ row: { original: v } }) => <VpsStatus host={v} /> },
  ]
  return (
    <>
      <ErrorNotice error={query.error} retry={query.reload} stale={!!query.data} />
      {hosts.length ? (
        <DataTable
          className="vps-list-table"
          data={hosts}
          columns={columns}
          rowKeys={hosts.map((v) => v.id)}
        />
      ) : (
        <Empty />
      )}
    </>
  )
}
export function VpsListPage() {
  const session = useUnit($session),
    [q, setQ] = useState(''),
    [search, setSearch] = useState(''),
    [status, setStatus] = useState(''),
    [cursor, setCursor] = useState(''),
    [history, setHistory] = useState<string[]>([])
  useEffect(() => {
    const timer = setTimeout(() => {
      setQ(search.trim())
      setCursor('')
      setHistory([])
    }, 300)
    return () => clearTimeout(timer)
  }, [search])
  const params = new URLSearchParams({ limit: '25', sort: 'name' })
  if (q) params.set('q', q)
  if (status) params.set('preparationState', status)
  if (cursor) params.set('cursor', cursor)
  const query = useResource<Envelope<Vps>>(
    allows(session, 'vps.read') ? '/vps?' + params.toString() : null,
    15000,
  )
  const cursorRejected = !!cursor && query.error instanceof ApiError && query.error.status === 422
  useEffect(() => {
    if (!cursorRejected) return
    setCursor('')
    setHistory([])
  }, [cursorRejected])
  const hosts = values(query.data, 'vps')
  return (
    <>
      <Heading
        title="Серверы"
        actions={
          <>
            <Refresh onClick={query.reload} busy={query.loading} />
            {allows(session, 'vps.create', []) && (
              <ButtonLink className="btn primary desktop-control" to="/vps/new" iconOnly>
                <Plus />
                Добавить сервер
              </ButtonLink>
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
          <div className="section-filters vps-list-filters">
            <Field label="Поиск">
              <ControlInput
                type="search"
                name="q"
                value={search}
                onChange={(event) => setSearch(event.target.value)}
                aria-label="Поиск серверов"
                placeholder="Название или адрес"
              />
            </Field>
            <Field label="Состояние">
              <ControlSelect
                name="status"
                aria-label="Состояние подготовки"
                value={status}
                onChange={(event) => {
                  setStatus(event.target.value)
                  setCursor('')
                  setHistory([])
                }}
              >
                <option value="">Все состояния</option>
                <option value="ready">Готов</option>
                <option value="preparing">Подготовка</option>
                <option value="failed">Ошибка</option>
                <option value="unprepared">Не подготовлен</option>
              </ControlSelect>
            </Field>
          </div>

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
                <ControlButton
                  className="btn"
                  disabled={query.loading || !history.length}
                  onClick={() => {
                    setCursor(history.at(-1) ?? '')
                    setHistory(history.slice(0, -1))
                  }}
                >
                  Назад
                </ControlButton>
                <ControlButton
                  className="btn"
                  disabled={query.loading || !query.data?.page?.nextCursor}
                  onClick={() => {
                    setHistory([...history, cursor])
                    setCursor(query.data?.page?.nextCursor ?? '')
                  }}
                >
                  Далее
                </ControlButton>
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
      <PageBreadcrumb
        items={[
          { label: 'Серверы', to: '/vps' },
          { label: 'Добавить сервер', to: '/vps/new' },
        ]}
      />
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
              <ControlInput
                name="name"
                required
                pattern="[a-z][a-z0-9\-]{0,48}"
                placeholder="production-01"
              />
            </Field>
            <div className="form-row">
              <Field label="Адрес SSH">
                <ControlInput
                  name="host"
                  required
                  autoComplete="off"
                  pattern="[^\s\/?#@]+"
                  title="Введите IP или имя хоста без протокола и пути."
                />
              </Field>
              <Field label="Порт">
                <ControlInput
                  name="port"
                  type="number"
                  min={1}
                  max={65535}
                  defaultValue={22}
                  required
                />
              </Field>
            </div>
            <Field label="Пользователь SSH">
              <ControlInput name="username" defaultValue="root" required autoComplete="off" />
            </Field>
            <Field label="Авторизация">
              <ControlSelect value={auth} onChange={(e) => setAuth(e.target.value)}>
                <option value="password">Пароль</option>
                <option value="privateKey">Приватный ключ</option>
              </ControlSelect>
            </Field>
            <Field label={auth === 'password' ? 'Пароль SSH' : 'Приватный ключ'}>
              {auth === 'password' ? (
                <ControlInput
                  name="credential"
                  type="password"
                  required
                  autoComplete="new-password"
                />
              ) : (
                <ControlTextarea name="credential" required rows={5} spellCheck={false} />
              )}
            </Field>
            <Field
              label="Ожидаемый fingerprint"
              hint="Проверьте ключ по независимому каналу. Если ключ неизвестен, подтвердите его на странице SSH."
            >
              <ControlInput name="fingerprint" placeholder="SHA256:…" autoComplete="off" />
            </Field>
            <Field label="Метки (JSON, необязательно)">
              <ControlInput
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
