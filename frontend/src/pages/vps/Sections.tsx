import { Link } from 'react-router-dom'
import { EditorDialog } from '../../shared/ui/EditorDialog'
import { MetricChart } from '../../shared/ui/Metrics'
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
  Empty,
} from '../../shared/ui'

export function SshPage({ host }: { host: Vps }) {
  const cmd = useCommand(),
    patch = useCommand(),
    confirm = useCommand(),
    [auth, setAuth] = useState('password')
  const [sshEdit, setSshEdit] = useState<Vps>()
  const operation = useOperation(
      single(cmd.result as Envelope<Operation> | undefined, 'operations')?.id,
    ),
    challenge = operation.op?.result
  return (
    <>
      <Panel
        title="Параметры подключения"
        action={
          host.allowedActions.includes('vps.update') && (
            <button
              className="btn desktop-control"
              onClick={() => {
                patch.reset()
                setSshEdit(host)
              }}
            >
              Редактировать
            </button>
          )
        }
      >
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
      {sshEdit && host.allowedActions.includes('vps.update') && (
        <EditorDialog
          title="Изменить SSH-подключение"
          busy={patch.busy}
          close={() => setSshEdit(undefined)}
        >
          <form
            key={sshEdit.revision}
            className="form"
            onSubmit={async (e) => {
              const d = formData(e)
              const result = await patch.run('/vps/' + host.id + '/connection', {
                method: 'PATCH',
                revision: sshEdit.revision,
                body: {
                  host: d.host,
                  port: Number(d.port),
                  username: d.username,
                  ...(d.credential ? { [auth]: d.credential } : {}),
                },
              })
              if (result) setSshEdit(undefined)
            }}
          >
            <Field label="Host">
              <input name="host" required defaultValue={sshEdit.ssh.host} />
            </Field>
            <div className="form-row">
              <Field label="Порт">
                <input
                  name="port"
                  type="number"
                  min={1}
                  max={65535}
                  defaultValue={sshEdit.ssh.port}
                  required
                />
              </Field>
              <Field label="Пользователь">
                <input name="username" defaultValue={sshEdit.ssh.username} required />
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
            {patch.error && (
              <p role="alert" className="text-red">
                {patch.error.message}
              </p>
            )}
            <div className="row-actions">
              <button
                type="button"
                className="btn"
                onClick={() => setSshEdit(undefined)}
                disabled={patch.busy}
              >
                Отмена
              </button>
              <Submit busy={patch.busy} />
            </div>
          </form>
        </EditorDialog>
      )}
    </>
  )
}
export function ConfigurationPage({ host, versions = false }: { host: Vps; versions?: boolean }) {
  const query = useResource<Configuration>(versions ? null : '/vps/' + host.id + '/configuration'),
    history = useResource<{
      items: {
        id: string
        generation: number
        createdAt: string
        spec: unknown
      }[]
    }>(versions ? '/vps/' + host.id + '/configuration-versions' : null)
  const session = useUnit($session),
    cmd = useCommand(),
    config = query.data
  const editable = allows(session, 'vps.prepare', []) && host.allowedActions.includes('vps.prepare')
  const [revision, setRevision] = useState<Configuration>()
  if (versions)
    return (
      <>
        <Link
          className="text-link vps-return"
          to={'/vps/' + encodeURIComponent(host.id) + '/configuration'}
        >
          К конфигурации агента
        </Link>
        <Panel>
          {history.loading && !history.data && <Busy />}
          <ErrorNotice error={history.error} retry={history.reload} />
          {history.data && (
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
          )}
        </Panel>
      </>
    )
  return (
    <>
      <ErrorNotice error={query.error} retry={query.reload} />
      {!config ? (
        query.loading && <Busy />
      ) : (
        <>
          <Panel
            title="Состояние"
            action={
              editable &&
              config.desired && (
                <button
                  className="btn"
                  onClick={() => {
                    cmd.reset()
                    setRevision(config)
                  }}
                >
                  Редактировать
                </button>
              )
            }
          >
            <KV label="Желаемое поколение">{config.desiredGeneration}</KV>
            <KV label="Применённое поколение">{config.appliedGeneration}</KV>
            <KV label="Состояние">{String(config.agent.configurationDrift ?? '—')}</KV>
            {config.desired && (
              <>
                <KV label="Пакеты">
                  {Object.entries(config.desired.spec.packages)
                    .filter(([, enabled]) => enabled)
                    .map(([name]) => name)
                    .join(', ') || '—'}
                </KV>
                <KV label="Приватный ingress">
                  {config.desired.spec.ingress.enabled
                    ? String(config.desired.spec.ingress.listenPorts ?? '—')
                    : 'Отключён'}
                </KV>
                <KV label="Терминал">
                  {config.desired.spec.agent.terminalEnabled ? 'Включён' : 'Выключен'}
                </KV>
              </>
            )}
            {!config.desired && <Empty>Конфигурация появится после подготовки VPS.</Empty>}
          </Panel>
          <Panel>
            <Link
              className="vps-history-link"
              to={'/vps/' + encodeURIComponent(host.id) + '/configuration-history'}
            >
              История версий →
            </Link>
          </Panel>
          {revision?.desired && editable && (
            <EditorDialog
              title="Редактировать конфигурацию"
              close={() => setRevision(undefined)}
              busy={cmd.busy}
            >
              <form
                className="form"
                key={revision.revision}
                onSubmit={async (e) => {
                  const d = formData(e),
                    old = revision.desired!.spec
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
                  const result = await cmd.run(
                    '/vps/' + host.id + '/configuration',
                    { method: 'PUT', revision: revision.revision, body },
                    true,
                  )
                  if (result) setRevision(undefined)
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
                  {Object.entries(revision.desired.spec.packages).map(([name, enabled]) => (
                    <label key={name} className="check-field">
                      <input type="checkbox" name={'pkg-' + name} defaultChecked={enabled} />
                      {name}
                    </label>
                  ))}
                  <label className="check-field">
                    <input
                      type="checkbox"
                      name="ingress"
                      defaultChecked={revision.desired.spec.ingress.enabled}
                    />
                    Приватный ingress
                  </label>
                  <Field label="Порты ingress" hint="Через запятую. Порт 1111 занят агентом.">
                    <input
                      name="ports"
                      required
                      defaultValue={String(revision.desired.spec.ingress.listenPorts ?? '80')}
                      pattern="[0-9 ,]+"
                    />
                  </Field>
                  <label className="check-field">
                    <input
                      type="checkbox"
                      name="terminal"
                      defaultChecked={revision.desired.spec.agent.terminalEnabled}
                    />
                    Браузерный терминал
                  </label>
                  {cmd.error && (
                    <p className="text-red" role="alert">
                      {cmd.error.message}
                    </p>
                  )}
                  <div className="row-actions">
                    <button
                      className="btn"
                      type="button"
                      disabled={cmd.busy}
                      onClick={() => setRevision(undefined)}
                    >
                      Отмена
                    </button>
                    <Submit busy={cmd.busy}>Применить конфигурацию</Submit>
                  </div>
                </fieldset>
              </form>
            </EditorDialog>
          )}
          <OperationReceipt response={cmd.result} />
        </>
      )}
    </>
  )
}
export function AgentPage({ host }: { host: Vps }) {
  const session = useUnit($session)
  const query = useResource<Agent>('/vps/' + host.id + '/agent', 10000),
    cmd = useCommand(),
    agent = query.data
  const actions = [
    ['check', 'Проверить'],
    ['restart', 'Перезапустить'],
    ['upgrade', 'Обновить'],
    ['rotate-credential', 'Обновить ключ доступа'],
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
        </Panel>
      ) : (
        query.loading && <Busy />
      )}
      {agent && allows(session, 'vps.agent.manage', []) && (
        <Panel title="Управление агентом" className="desktop-control">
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
      )}
      <OperationReceipt response={cmd.result} />
    </>
  )
}
export function MetricsPage({ host }: { host: Vps }) {
  const [range, setRange] = useState('3600')
  const query = useResource<Envelope<MetricSeries>>(
      '/vps/' +
        encodeURIComponent(host.id) +
        '/prometheus-metrics?seconds=' +
        range +
        '&step=' +
        (range === '86400' ? '300' : '15'),
      15000,
    ),
    series = values(query.data, 'metricSeries')
  return (
    <>
      <div className="filters">
        <select aria-label="Период метрик" value={range} onChange={(e) => setRange(e.target.value)}>
          <option value="3600">Последний час</option>
          <option value="21600">6 часов</option>
          <option value="86400">24 часа</option>
        </select>
        <button className="btn" onClick={query.reload}>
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
export function ProjectsPage({ host }: { host: Vps }) {
  const session = useUnit($session),
    cmd = useCommand(),
    bindings = useResource<{ projectIds: string[] }>('/vps/' + host.id + '/project-bindings')
  const canAssign = allows(session, 'vps.assign', [])
  const catalog = useResource<Project[]>(canAssign ? '/projects' : null)
  const boundIds = bindings.data?.projectIds ?? []
  const choices = new Map(boundIds.map((id) => [id, id]))
  for (const project of catalog.data ?? []) choices.set(project.id, project.name)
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
