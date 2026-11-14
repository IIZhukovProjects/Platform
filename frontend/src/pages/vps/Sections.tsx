import { useState } from 'react'
import { useUnit } from 'effector-react'
import { $session, allows } from '../../entities/session/model'
import { useResource } from '../../shared/api/model'
import type { Project } from '../../entities/catalog/types'
import { useOperation, OperationReceipt } from '../../entities/operation/ui'
import {
  single,
  values,
  type Agent,
  type Configuration,
  type Envelope,
  type HostSettings,
  type MetricSeries,
  type Operation,
  type Vps,
} from '../../shared/api/types'
import {
  Panel,
  KV,
  Field,
  Submit,
  useCommand,
  CommandFeedback,
  formData,
  ErrorNotice,
  Busy,
  Status,
  Table,
  JsonView,
  date,
  percent,
  bytes,
  Empty,
} from '../../shared/ui'

export function SshPage({ host }: { host: Vps }) {
  const cmd = useCommand(),
    patch = useCommand(),
    confirm = useCommand(),
    [auth, setAuth] = useState('password')
  const operation = useOperation(
      single(cmd.result as Envelope<Operation> | undefined, 'operations')?.id,
    ),
    challenge = operation.op?.result
  return (
    <>
      <Panel title="SSH">
        <KV label="Адрес">
          {host.ssh.host}:{host.ssh.port}
        </KV>
        <KV label="Пользователь">{host.ssh.username}</KV>
        <KV label="Ключ сервера">
          <Status value={host.ssh.hostKeyState} />
        </KV>
        <KV label="Fingerprint">
          <code className="mono">{host.ssh.hostKeyFingerprint ?? 'Не подтверждён'}</code>
        </KV>
        <div className="form desktop-control">
          <button
            className="btn"
            disabled={cmd.busy}
            onClick={() =>
              void cmd.run(
                '/vps/' + host.id + '/connection-checks',
                { method: 'POST', body: {} },
                true,
              )
            }
          >
            Проверить SSH и ключ сервера
          </button>
          <CommandFeedback command={cmd} />
        </div>
      </Panel>
      <OperationReceipt response={cmd.result} />
      {typeof challenge?.challengeId === 'string' &&
        typeof challenge?.presentedFingerprint === 'string' && (
          <Panel title="Подтвердить ключ">
            <div className="form">
              <p className="subtitle">
                Сверьте fingerprint с ключом на сервере по независимому каналу.
              </p>
              <code className="fingerprint">{challenge.presentedFingerprint}</code>
              <button
                className="btn primary desktop-control"
                disabled={confirm.busy}
                onClick={() =>
                  void confirm.run('/vps/' + host.id + '/host-key-confirmations', {
                    method: 'POST',
                    body: {
                      challengeId: challenge.challengeId,
                      fingerprint: challenge.presentedFingerprint,
                    },
                  })
                }
              >
                Подтвердить этот fingerprint
              </button>
              <CommandFeedback command={confirm} />
              {confirm.result && (
                <p className="success-text" role="status">
                  Ключ подтверждён сервером
                </p>
              )}
            </div>
          </Panel>
        )}
      {host.allowedActions.includes('vps.update') && (
        <div className="desktop-control">
          <Panel title="Изменить SSH-подключение">
            <form
              key={host.revision}
              className="form"
              onSubmit={async (e) => {
                const d = formData(e)
                await patch.run('/vps/' + host.id + '/connection', {
                  method: 'PATCH',
                  revision: host.revision,
                  body: {
                    host: d.host,
                    port: Number(d.port),
                    username: d.username,
                    ...(d.credential ? { [auth]: d.credential } : {}),
                  },
                })
              }}
            >
              <Field label="Host">
                <input name="host" required defaultValue={host.ssh.host} />
              </Field>
              <div className="form-row">
                <Field label="Порт">
                  <input
                    name="port"
                    type="number"
                    min={1}
                    max={65535}
                    defaultValue={host.ssh.port}
                    required
                  />
                </Field>
                <Field label="Пользователь">
                  <input name="username" defaultValue={host.ssh.username} required />
                </Field>
              </div>
              <Field label="Авторизация">
                <select value={auth} onChange={(e) => setAuth(e.target.value)}>
                  <option value="password">Пароль</option>
                  <option value="privateKey">Приватный ключ</option>
                </select>
              </Field>
              <Field label="Новые данные доступа" hint="Оставьте пустым, чтобы сохранить текущие.">
                {auth === 'password' ? (
                  <input name="credential" type="password" autoComplete="new-password" />
                ) : (
                  <textarea name="credential" rows={5} spellCheck={false} />
                )}
              </Field>
              <CommandFeedback command={patch} />
              {patch.result && (
                <p className="success-text" role="status">
                  SSH-подключение обновлено
                </p>
              )}
              <Submit busy={patch.busy} />
            </form>
          </Panel>
        </div>
      )}
    </>
  )
}
export function ConfigurationPage({ host }: { host: Vps }) {
  const query = useResource<Configuration>('/vps/' + host.id + '/configuration'),
    history = useResource<{
      items: {
        id: string
        generation: number
        createdAt: string
        spec: unknown
      }[]
    }>('/vps/' + host.id + '/configuration-versions')
  const session = useUnit($session),
    cmd = useCommand(),
    config = query.data
  return (
    <>
      <ErrorNotice error={query.error} retry={query.reload} />
      {!config ? (
        query.loading && <Busy />
      ) : (
        <>
          <Panel title="Конфигурация">
            <KV label="Желаемое поколение">{config.desiredGeneration}</KV>
            <KV label="Применённое поколение">{config.appliedGeneration}</KV>
            <KV label="Состояние">{String(config.agent.configurationDrift ?? '—')}</KV>
            {config.desired ? (
              <form
                className="form"
                key={config.revision}
                onSubmit={async (e) => {
                  const d = formData(e),
                    old = config.desired!.spec
                  const body: HostSettings = {
                    packages: {
                      ...old.packages,
                      ...Object.fromEntries(
                        Object.keys(old.packages).map((k) => [k, d['pkg-' + k] === 'on']),
                      ),
                    },
                    ingress: {
                      ...old.ingress,
                      enabled: d.ingress === 'on',
                      listenPorts: d.ports.split(',').map((v) => Number(v.trim())),
                    },
                    terminalEnabled: d.terminal === 'on',
                  }
                  await cmd.run(
                    '/vps/' + host.id + '/configuration',
                    { method: 'PUT', revision: config.revision, body },
                    true,
                  )
                }}
              >
                <fieldset
                  disabled={
                    !allows(session, 'vps.prepare', []) ||
                    !host.allowedActions.includes('vps.prepare')
                  }
                  className="desktop-control"
                >
                  <legend>Пакеты и возможности</legend>
                  {Object.entries(config.desired.spec.packages).map(([name, enabled]) => (
                    <label key={name} className="check-field">
                      <input type="checkbox" name={'pkg-' + name} defaultChecked={enabled} />
                      {name}
                    </label>
                  ))}
                  <label className="check-field">
                    <input
                      type="checkbox"
                      name="ingress"
                      defaultChecked={config.desired.spec.ingress.enabled}
                    />
                    Приватный ingress
                  </label>
                  <Field label="Порты ingress" hint="Через запятую. Порт 1111 занят агентом.">
                    <input
                      name="ports"
                      required
                      defaultValue={String(config.desired.spec.ingress.listenPorts ?? '80')}
                      pattern="[0-9 ,]+"
                    />
                  </Field>
                  <label className="check-field">
                    <input
                      type="checkbox"
                      name="terminal"
                      defaultChecked={config.desired.spec.agent.terminalEnabled}
                    />
                    Браузерный терминал
                  </label>
                  <CommandFeedback command={cmd} />
                  <Submit busy={cmd.busy}>Применить конфигурацию</Submit>
                </fieldset>
              </form>
            ) : (
              <Empty>Желаемая конфигурация ещё не создана. Подготовьте сервер.</Empty>
            )}
          </Panel>
          <OperationReceipt response={cmd.result} />
          <Panel title="История версий">
            <ErrorNotice error={history.error} retry={history.reload} />
            <Table
              heads={['Поколение', 'Создана', 'Состав']}
              rows={(history.data?.items ?? []).map((v) => [
                v.generation,
                date(v.createdAt),
                <details>
                  <summary>Конфигурация</summary>
                  <JsonView value={v.spec} />
                </details>,
              ])}
            />
          </Panel>
        </>
      )}
    </>
  )
}
export function AgentPage({ host }: { host: Vps }) {
  const query = useResource<Agent>('/vps/' + host.id + '/agent', 10000),
    cmd = useCommand(),
    agent = query.data
  const actions = [
    ['check', 'Проверить'],
    ['restart', 'Перезапустить'],
    ['upgrade', 'Обновить'],
    ['rotate-credential', 'Ротировать credentials'],
    ['revoke', 'Отозвать'],
    ['re-enroll', 'Переподключить'],
  ]
  return (
    <>
      <ErrorNotice error={query.error} retry={query.reload} />
      {agent ? (
        <Panel title="Агент" action={<Status value={agent.status} />}>
          <KV label="Версия">{agent.observedVersion ?? '—'}</KV>
          <KV label="Желаемая версия">{agent.desiredVersion ?? '—'}</KV>
          <KV label="Последний контакт">{date(agent.lastSeenAt as string | null)}</KV>
          <KV label="Наблюдения">
            <Status value={String(agent.freshness)} />
          </KV>
          <KV label="Желаемое состояние">{agent.desiredStatus}</KV>
          <KV label="Конфигурация">
            {String(agent.appliedConfigGeneration ?? '—')} /{' '}
            {String(agent.desiredConfigGeneration ?? '—')}
          </KV>
          <KV label="Revision">{agent.revision}</KV>
          <div className="form desktop-control">
            <div className="row-actions">
              {actions.map(([action, label]) => (
                <button
                  key={action}
                  className={'btn ' + (action === 'revoke' ? 'danger' : '')}
                  disabled={cmd.busy}
                  onClick={() => {
                    if (
                      ['restart', 'revoke', 're-enroll'].includes(action) &&
                      !window.confirm(label + ' агента на ' + host.name + '?')
                    )
                      return
                    void cmd.run(
                      '/vps/' + host.id + '/agent/' + action,
                      {
                        method: 'POST',
                        revision: agent.revision,
                        body: { version: agent.desiredVersion },
                      },
                      true,
                    )
                  }}
                >
                  {label}
                </button>
              ))}
            </div>
            <CommandFeedback command={cmd} />
          </div>
        </Panel>
      ) : (
        query.loading && <Busy />
      )}
      <OperationReceipt response={cmd.result} />
    </>
  )
}
export function MetricsPage({ host }: { host: Vps }) {
  const [range, setRange] = useState('3600')
  // A stable time window changes only when the user selects another interval.
  const [until, setUntil] = useState(() => new Date().toISOString())
  const params = new URLSearchParams({
    fromAt: new Date(new Date(until).getTime() - Number(range) * 1000).toISOString(),
    toAt: until,
    stepSeconds: range === '86400' ? '300' : '15',
  })
  const query = useResource<Envelope<MetricSeries>>(
      '/vps/' + host.id + '/metrics?' + params,
      15000,
    ),
    series = values(query.data, 'metricSeries')
  return (
    <>
      <div className="filters">
        <select
          aria-label="Период метрик"
          value={range}
          onChange={(e) => {
            setRange(e.target.value)
            setUntil(new Date().toISOString())
          }}
        >
          <option value="3600">Последний час</option>
          <option value="21600">6 часов</option>
          <option value="86400">24 часа</option>
        </select>
        <button className="btn" onClick={() => setUntil(new Date().toISOString())}>
          Обновить период
        </button>
      </div>
      <ErrorNotice error={query.error} retry={query.reload} />
      {query.loading && !query.data ? (
        <Busy />
      ) : (
        !query.error && (
          <div className="chart-grid">
            {series.map((s) => (
              <MetricChart key={s.id} series={s} />
            ))}
          </div>
        )
      )}
      {!query.error && series.length > 0 && (
        <p className="metric-caption">
          Последнее измерение:{' '}
          {date(
            series
              .map((s) => s.points.at(-1)?.[0])
              .filter((v): v is string => !!v)
              .sort()
              .at(-1),
          )}
        </p>
      )}
      {series.length === 0 && !query.loading && !query.error && (
        <Empty>Нет измерений за выбранный период.</Empty>
      )}
    </>
  )
}
function MetricChart({ series: s }: { series: MetricSeries }) {
  const points = s.points as unknown as [string, number | null][],
    valid = points.filter((p): p is [string, number] => p[1] !== null),
    max = s.unit === 'ratio' ? 1 : Math.max(...valid.map((p) => p[1]), 1) * 1.1
  const first = valid[0],
    last = valid.at(-1),
    timeStart = points[0] ? Date.parse(points[0][0]) : 0,
    timeEnd = points.at(-1) ? Date.parse(points.at(-1)![0]) : 1
  const segments: string[] = []
  let segment = ''
  for (const [timestamp, value] of points) {
    if (value === null) {
      if (segment) segments.push(segment)
      segment = ''
      continue
    }
    const x = ((Date.parse(timestamp) - timeStart) / Math.max(timeEnd - timeStart, 1)) * 300,
      y = 90 - (value / max) * 80
    segment += (segment ? ' L' : 'M') + x.toFixed(2) + ',' + y.toFixed(2)
  }
  if (segment) segments.push(segment)
  const names: Record<string, string> = {
    cpu_usage_ratio: 'CPU',
    memory_used_bytes: 'RAM',
    disk_used_bytes: 'Диск',
  }
  return (
    <Panel title={names[s.metric] ?? s.metric}>
      <div className="chart">
        <div className="chart-value">
          {last ? (s.unit === 'ratio' ? percent(last[1]) : bytes(last[1])) : '—'}
        </div>
        {valid.length ? (
          <svg
            viewBox="0 0 300 100"
            preserveAspectRatio="none"
            role="img"
            aria-label={names[s.metric] ?? s.metric}
          >
            {segments.map((d, i) => (
              <path key={i} d={d} stroke="#7498df" fill="none" vectorEffect="non-scaling-stroke" />
            ))}
          </svg>
        ) : (
          <Empty>{String(s.missingReason ?? 'Нет измерений')}</Empty>
        )}
        <div className="chart-bottom">
          <span>{first ? date(first[0]) : '—'}</span>
          <span>{last ? date(last[0]) : '—'}</span>
        </div>
      </div>
    </Panel>
  )
}
export function ProjectsPage({ host }: { host: Vps }) {
  const session = useUnit($session),
    cmd = useCommand(),
    stop = useCommand(),
    bindings = useResource<{ projectIds: string[] }>('/vps/' + host.id + '/project-bindings')
  const canAssign = allows(session, 'vps.assign', [])
  const catalog = useResource<Project[]>(canAssign ? '/projects' : null)
  const boundIds = bindings.data?.projectIds ?? []
  const choices = new Map(boundIds.map((id) => [id, id]))
  for (const project of catalog.data ?? []) choices.set(project.id, project.name)
  const projects = useResource<{
    projects: {
      projectId: string
      containers: { Name: string; Service: string; State: string }[]
    }[]
    observedAt: number
  }>(allows(session, 'vps.operations.read', []) ? '/vps/' + host.id + '/projects' : null)
  const routes = useResource<{
    routes: {
      projectId: string
      service: string
      hostname: string
      upstreamPort: number
    }[]
  }>(allows(session, 'vps.agent.manage', []) ? '/vps/' + host.id + '/routes' : null)
  return (
    <>
      <Panel title="Привязки доступа к проектам">
        <ErrorNotice error={bindings.error} retry={bindings.reload} />
        {bindings.data && (
          <KV label="Проекты">
            {boundIds.map((id) => choices.get(id)).join(', ') || 'Нет привязок'}
          </KV>
        )}
        <ErrorNotice error={catalog.error} retry={catalog.reload} />
        {canAssign && bindings.data && catalog.data && (
          <form
            className="form desktop-control"
            key={bindings.data.projectIds.join(',')}
            onSubmit={async (e) => {
              e.preventDefault()
              await cmd.run('/vps/' + host.id + '/project-bindings', {
                method: 'PUT',
                body: {
                  projectIds: new FormData(e.currentTarget).getAll('projectIds'),
                },
              })
            }}
          >
            <fieldset>
              <legend>Проекты с доступом</legend>
              {choices.size === 0 && <Empty>Нет доступных проектов</Empty>}
              {[...choices].map(([id, name]) => (
                <label className="check-field" key={id}>
                  <input
                    type="checkbox"
                    name="projectIds"
                    value={id}
                    defaultChecked={boundIds.includes(id)}
                  />
                  {name}
                </label>
              ))}
            </fieldset>
            <CommandFeedback command={cmd} />
            {cmd.result && (
              <p className="success-text" role="status">
                Привязки сохранены
              </p>
            )}
            <Submit busy={cmd.busy} />
          </form>
        )}
      </Panel>
      {allows(session, 'vps.operations.read', []) && (
        <Panel title="Compose-проекты на сервере">
          <ErrorNotice error={projects.error} retry={projects.reload} />
          <Table
            heads={['Проект', 'Контейнеры', '']}
            rows={(projects.data?.projects ?? []).map((p) => [
              p.projectId,
              p.containers.map((c) => c.Service + ': ' + c.State).join(', '),
              allows(session, 'vps.command', []) && host.allowedActions.includes('vps.command') && (
                <button
                  className="btn danger desktop-control"
                  disabled={stop.busy}
                  onClick={() => {
                    if (window.confirm('Остановить существующий проект ' + p.projectId + '?'))
                      void stop.run(
                        '/vps/' +
                          host.id +
                          '/projects/' +
                          encodeURIComponent(p.projectId) +
                          '/down',
                        { method: 'POST', body: {} },
                        true,
                      )
                  }}
                >
                  Остановить проект
                </button>
              ),
            ])}
          />
          <CommandFeedback command={stop} />
        </Panel>
      )}
      <OperationReceipt response={stop.result} />
      {allows(session, 'vps.agent.manage', []) && (
        <Panel title="Приватные маршруты">
          <ErrorNotice error={routes.error} retry={routes.reload} />
          <Table
            heads={['Проект / сервис', 'Домен', 'Upstream']}
            rows={(routes.data?.routes ?? []).map((r) => [
              r.projectId + ' / ' + r.service,
              <span className="mono">{r.hostname}</span>,
              r.upstreamPort,
            ])}
          />
        </Panel>
      )}
    </>
  )
}
interface DetachPlan {
  planId: string
  expiresAt: number
  projects: { projectId: string; containers: unknown[] }[]
  blockingReasons: string[]
  allowedDispositions: string[]
  networkRetained: boolean
  agentWillBeStopped: boolean
  volumesRetained: boolean
}
export function DetachPage({ host }: { host: Vps }) {
  const plan = useCommand(),
    cmd = useCommand(),
    [currentPlan, setCurrentPlan] = useState<DetachPlan | null>(null)
  return (
    <>
      <div className="mobile-only notice">Управление отсоединением доступно в полной версии.</div>
      <div className="desktop-control">
        <Panel title="Отсоединение VPS">
          <div className="form">
            <p className="subtitle">
              Сначала получите план с актуальным списком проектов. Подтверждение остановит
              управление VPS платформой.
            </p>
            <button
              className="btn"
              disabled={plan.busy || host.preparationState !== 'ready'}
              onClick={async () => {
                setCurrentPlan(null)
                const p = await plan.run('/vps/' + host.id + '/detach-plans', {
                  method: 'POST',
                  body: {},
                })
                if (p) setCurrentPlan(p)
              }}
            >
              Получить план отсоединения
            </button>
            <CommandFeedback command={plan} />
          </div>
        </Panel>
        {currentPlan && (
          <Panel title="План отсоединения">
            <KV label="Действует до">{date(currentPlan.expiresAt)}</KV>
            <KV label="Проекты">
              {currentPlan.projects.map((p) => p.projectId).join(', ') || 'Нет'}
            </KV>
            <KV label="Агент">
              {currentPlan.agentWillBeStopped ? 'Будет остановлен' : 'Без изменений'}
            </KV>
            <KV label="Volumes">{currentPlan.volumesRetained ? 'Сохраняются' : 'Будут удалены'}</KV>
            <KV label="Сеть">{currentPlan.networkRetained ? 'Сохраняется' : 'Будет удалена'}</KV>
            {currentPlan.blockingReasons.map((r, i) => (
              <ErrorNotice key={i} error={new Error(r)} />
            ))}
            <form
              className="form"
              onSubmit={async (e) => {
                const d = formData(e)
                await cmd.run(
                  '/vps/' + host.id + '/detach',
                  {
                    method: 'POST',
                    body: {
                      planId: currentPlan.planId,
                      instanceDisposition: d.disposition,
                      confirmName: d.name,
                    },
                  },
                  true,
                )
              }}
            >
              <Field label="Приложения">
                <select name="disposition">
                  {currentPlan.allowedDispositions.map((d) => (
                    <option key={d} value={d}>
                      {d === 'retain' ? 'Оставить работающими' : 'Остановить проекты платформы'}
                    </option>
                  ))}
                </select>
              </Field>
              <Field label={'Введите имя сервера: ' + host.name}>
                <input name="name" required pattern={host.name.replaceAll('-', '\\-')} />
              </Field>
              <CommandFeedback command={cmd} />
              <button
                className="btn danger"
                disabled={
                  cmd.busy ||
                  !!currentPlan.blockingReasons.length ||
                  !!cmd.result ||
                  host.preparationState !== 'ready'
                }
              >
                Подтвердить отсоединение
              </button>
            </form>
          </Panel>
        )}
      </div>
      <OperationReceipt response={cmd.result} />
    </>
  )
}
