import { useState } from 'react'
import { Link, useNavigate } from 'react-router-dom'
import { useUnit } from 'effector-react'
import { Server, Plus, Cpu, HardDrive, Activity } from 'lucide-react'
import { $session, allows } from '../../entities/session/model'
import { useResource } from '../../shared/api/model'
import { useHostMetrics } from '../../entities/observability/host'
import { single, values, type Envelope, type Operation, type Vps } from '../../shared/api/types'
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

function VpsRow({ v, readMetrics }: { v: Vps; readMetrics: boolean }) {
  const metrics = useHostMetrics(readMetrics && v.preparationState === 'ready' ? v.id : undefined)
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
    percent(metrics.latest.get('cpu_usage_ratio')),
    bytes(metrics.latest.get('memory_used_bytes')),
    bytes(metrics.latest.get('disk_used_bytes')),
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
  if (!hosts.length) return <Empty />
  return (
    <div className="table-wrap responsive-table">
      <table>
        <thead>
          <tr>
            {['Сервер', 'Статус', 'CPU', 'RAM', 'Диск', 'Наблюдение'].map((column) => (
              <th key={column}>{column}</th>
            ))}
          </tr>
        </thead>
        <tbody>
          {hosts.map((v) => (
            <VpsRow key={v.id} v={v} readMetrics={readMetrics} />
          ))}
        </tbody>
      </table>
    </div>
  )
}
export function VpsListPage({ overview = false }: { overview?: boolean }) {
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
        title={overview ? 'Обзор' : 'Серверы'}
        subtitle={overview ? 'Состояние инфраструктуры' : 'VPS и состояние окружения'}
        actions={
          <>
            <Refresh onClick={query.reload} />
            {allows(session, 'vps.create', []) && (
              <Link className="btn primary desktop-control" to="/vps/new">
                <Plus />
                Добавить сервер
              </Link>
            )}
          </>
        }
      />
      {overview && (
        <div className="stats">
          {[
            [Server, 'Серверы', String(hosts.length)],
            [
              Activity,
              'Готовы',
              String(hosts.filter((v) => v.preparationState === 'ready').length),
            ],
            [
              Cpu,
              'Требуют внимания',
              String(
                hosts.filter(
                  (v) => v.preparationState === 'failed' || v.availability !== 'reachable',
                ).length,
              ),
            ],
            [
              HardDrive,
              'Контейнеры',
              hosts.length && hosts.every((v) => v.runningInstanceCount != null)
                ? String(hosts.reduce((n, v) => n + v.runningInstanceCount!, 0))
                : '—',
            ],
          ].map(([Icon, label, value]) => {
            const I = Icon as typeof Server
            return (
              <div className="stat" key={String(label)}>
                <div className="stat-top">
                  {String(label)}
                  <I />
                </div>
                <div className="stat-value">{query.data ? String(value) : '—'}</div>
                <div className="stat-bottom">В текущей выборке</div>
              </div>
            )
          })}
        </div>
      )}
      {!overview && (
        <form
          className="filters"
          onSubmit={(e) => {
            e.preventDefault()
            const d = new FormData(e.currentTarget)
            setQ(String(d.get('q') ?? ''))
            setStatus(String(d.get('status') ?? ''))
            setCursor('')
            setHistory([])
          }}
        >
          <input name="q" aria-label="Поиск серверов" placeholder="Название или адрес" />
          <select name="status" aria-label="Состояние подготовки">
            <option value="">Все состояния</option>
            <option value="ready">Готов</option>
            <option value="preparing">Подготовка</option>
            <option value="failed">Ошибка</option>
            <option value="unprepared">Не подготовлен</option>
          </select>
          <button className="btn">Найти</button>
        </form>
      )}
      <ErrorNotice error={query.error} retry={query.reload} />
      {!allows(session, 'vps.read') ? (
        <Panel>
          <div className="empty">Нет доступа к VPS. Назначения доступны в профиле.</div>
        </Panel>
      ) : (
        <Panel
          title={overview ? 'Серверы' : 'Все серверы'}
          action={
            overview && (
              <Link className="text-link" to="/vps">
                Все серверы →
              </Link>
            )
          }
        >
          {!query.error && (query.loading && !query.data ? <Busy /> : <VpsTable hosts={hosts} />)}
          <div className="panel-footer">
            <span>
              {query.data?.page?.total != null
                ? `Всего: ${query.data.page.total}`
                : `В выборке: ${hosts.length}`}
            </span>
            <span className="row-actions">
              <button
                className="btn"
                disabled={!history.length}
                onClick={() => {
                  setCursor(history.at(-1) ?? '')
                  setHistory(history.slice(0, -1))
                }}
              >
                Назад
              </button>
              <button
                className="btn"
                disabled={!query.data?.page?.hasMore}
                onClick={() => {
                  setHistory([...history, cursor])
                  setCursor(query.data?.page?.nextCursor ?? '')
                }}
              >
                Далее
              </button>
            </span>
          </div>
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
      <Heading title="Добавить сервер" subtitle="Подключение VPS по SSH" />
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
