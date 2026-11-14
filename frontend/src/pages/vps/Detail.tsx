import { lazy, Suspense } from 'react'
import { useParams } from 'react-router-dom'
import { useUnit } from 'effector-react'
import { $session, allows } from '../../entities/session/model'
import { useResource } from '../../shared/api/model'
import { single, values, type Envelope, type MetricSeries, type Vps } from '../../shared/api/types'
import {
  Heading,
  Tabs,
  ErrorNotice,
  Busy,
  Status,
  Panel,
  KV,
  Field,
  Submit,
  useCommand,
  CommandFeedback,
  validateJson,
  formData,
  bytes,
  percent,
  date,
} from '../../shared/ui'
import { OperationReceipt } from '../../entities/operation/ui'
import {
  SshPage,
  ConfigurationPage,
  AgentPage,
  ProjectsPage,
  DetachPage,
  MetricsPage,
} from './Sections'
import { OperationsList } from '../../widgets/operations/OperationsList'
const TerminalPanel = lazy(() =>
  import('../../features/terminal/ui').then((m) => ({
    default: m.TerminalPanel,
  })),
)

export function VpsDetailPage() {
  const { id, tab } = useParams(),
    session = useUnit($session)
  const root = '/vps/' + encodeURIComponent(id ?? '')
  const query = useResource<Envelope<Vps>>(id ? root : null, 15000),
    host = single(query.data, 'vps')
  const can = (permission: string) => allows(session, permission, [])
  const tabs: [string, string][] = [[root, 'Обзор']]
  if (can('vps.connection.update')) tabs.push([root + '/ssh', 'SSH'])
  if (can('vps.agent.manage'))
    tabs.push([root + '/configuration', 'Конфигурация'], [root + '/agent', 'Агент'])
  if (allows(session, 'vps.metrics.read')) tabs.push([root + '/metrics', 'Метрики'])
  if (can('vps.operations.read')) tabs.push([root + '/operations', 'Операции'])
  tabs.push([root + '/projects', 'Проекты'])
  if (host?.allowedActions.includes('terminal.create') && can('terminal.create'))
    tabs.push([root + '/terminal', 'Терминал'])
  if (can('vps.detach')) tabs.push([root + '/detach', 'Отсоединение'])
  return (
    <>
      <Heading
        title={host?.name ?? 'Сервер'}
        subtitle={
          host
            ? `${host.ssh.host} · ${host.os?.name ?? 'VPS'} ${host.os?.version ?? ''}`
            : undefined
        }
        actions={
          host && (
            <Status
              value={host.preparationState === 'ready' ? host.availability : host.preparationState}
            />
          )
        }
      />
      <ErrorNotice error={query.error} retry={query.reload} />
      {host ? (
        <>
          <Tabs items={tabs} />
          {!tab ? (
            <Overview host={host} />
          ) : tab === 'ssh' && can('vps.connection.update') ? (
            <SshPage host={host} />
          ) : tab === 'configuration' && can('vps.agent.manage') ? (
            <ConfigurationPage host={host} />
          ) : tab === 'agent' && can('vps.agent.manage') ? (
            <AgentPage host={host} />
          ) : tab === 'metrics' && allows(session, 'vps.metrics.read') ? (
            <MetricsPage host={host} />
          ) : tab === 'operations' && can('vps.operations.read') ? (
            <OperationsList
              vpsId={host.id}
              commandsEnabled={host.allowedActions.includes('vps.command')}
            />
          ) : tab === 'projects' ? (
            <ProjectsPage host={host} />
          ) : tab === 'terminal' && can('terminal.create') ? (
            <Suspense fallback={<Busy />}>
              <TerminalPanel host={host} />
            </Suspense>
          ) : tab === 'detach' && can('vps.detach') ? (
            <DetachPage host={host} />
          ) : (
            <ErrorNotice error={new Error('Раздел недоступен или недостаточно прав.')} />
          )}
        </>
      ) : (
        query.loading && <Busy />
      )}
    </>
  )
}
function Overview({ host }: { host: Vps }) {
  const cmd = useCommand(),
    metadata = useCommand(),
    session = useUnit($session)
  const metrics = useResource<Envelope<MetricSeries>>(
    allows(session, 'vps.metrics.read')
      ? '/vps/' + encodeURIComponent(host.id) + '/prometheus-metrics?latest=true'
      : null,
    15000,
  )
  const latest = new Map(
    values(metrics.data, 'metricSeries').map((row) => [row.metric, row.points.at(-1)?.[1]]),
  )
  return (
    <>
      <ErrorNotice error={metrics.error} retry={metrics.reload} />
      <div className="stats">
        {[
          [
            'CPU',
            percent(latest.get('cpu_usage_ratio')),
            host.capacity ? `${host.capacity.cpuCores} vCPU` : '',
          ],
          ['RAM', bytes(latest.get('memory_used_bytes')), bytes(host.capacity?.memoryBytes)],
          ['Диск', bytes(latest.get('disk_used_bytes')), bytes(host.capacity?.diskBytes)],
          ['Контейнеры', host.runningInstanceCount ?? '—', host.os?.architecture ?? ''],
        ].map(([label, value, sub]) => (
          <div className="stat" key={label}>
            <div className="stat-top">{label}</div>
            <div className="stat-value">{value}</div>
            <div className="stat-bottom">{sub}</div>
          </div>
        ))}
      </div>
      <div className="detail-grid">
        <Panel title="Состояние">
          <KV label="Подготовка">
            <Status value={host.preparationState} />
          </KV>
          <KV label="Доступность">
            <Status value={host.availability} />
          </KV>
          <KV label="Наблюдения">
            <Status value={host.observation.freshness} />
          </KV>
          <KV label="Последний контакт">{date(host.lastSeenAt)}</KV>
          <KV label="Docker / Compose">
            {host.runtime
              ? `${host.runtime.dockerVersion ?? '—'} / ${host.runtime.composeVersion ?? '—'}`
              : '—'}
          </KV>
          <KV label="Режим обслуживания">{host.maintenance ? 'Включён' : 'Выключен'}</KV>
        </Panel>
        <Panel title="Подключение">
          <KV label="Публичный IP">
            {host.addresses.publicIpv4 ?? host.addresses.publicIpv6 ?? '—'}
          </KV>
          <KV label="Приватный IP">{host.addresses.privateIpv4}</KV>
          <KV label="SSH">
            {host.ssh.username}@{host.ssh.host}:{host.ssh.port}
          </KV>
          <KV label="Метки">
            {Object.entries(host.labels)
              .map(([k, v]) => k + '=' + v)
              .join(', ') || '—'}
          </KV>
          <KV label="Revision">{host.revision}</KV>
        </Panel>
      </div>
      {host.observation.freshness !== 'fresh' && (
        <div className="notice">
          Наблюдения устарели или отсутствуют. Метрики показывают время последнего измерения.
        </div>
      )}
      <div className="desktop-control row-actions">
        {host.allowedActions.includes('vps.prepare') && (
          <button
            className="btn"
            disabled={cmd.busy}
            onClick={() =>
              void cmd.run('/vps/' + host.id + '/prepare', { method: 'POST', body: {} }, true)
            }
          >
            Подготовить заново
          </button>
        )}
        {allows(session, 'vps.metrics.read') && host.preparationState === 'ready' && (
          <button
            className="btn"
            disabled={cmd.busy}
            onClick={() =>
              void cmd.run('/vps/' + host.id + '/observations', { method: 'POST', body: {} }, true)
            }
          >
            Обновить наблюдения
          </button>
        )}
      </div>
      <CommandFeedback command={cmd} />
      <OperationReceipt response={cmd.result} />
      {host.allowedActions.includes('vps.update') && (
        <div className="desktop-control">
          <Panel title="Параметры сервера">
            <form
              key={host.revision}
              className="form"
              onSubmit={async (e) => {
                const d = formData(e)
                await metadata.run('/vps/' + host.id, {
                  method: 'PATCH',
                  revision: host.revision,
                  body: {
                    name: d.name,
                    labels: JSON.parse(d.labels),
                    maintenance: d.maintenance === 'on',
                    schedulingEnabled: d.schedulingEnabled === 'on',
                  },
                })
              }}
            >
              <Field label="Название">
                <input
                  name="name"
                  defaultValue={host.name}
                  pattern="[a-z][a-z0-9\-]{0,48}"
                  required
                />
              </Field>
              <Field label="Метки (JSON)">
                <textarea
                  name="labels"
                  onInput={validateJson}
                  defaultValue={JSON.stringify(host.labels, null, 2)}
                  required
                />
              </Field>
              <label className="check-field">
                <input type="checkbox" name="maintenance" defaultChecked={host.maintenance} />
                Обслуживание
              </label>
              <label className="check-field">
                <input
                  type="checkbox"
                  name="schedulingEnabled"
                  defaultChecked={host.schedulingEnabled}
                />
                Разрешить размещение
              </label>
              <CommandFeedback command={metadata} />
              {metadata.result && (
                <p className="success-text" role="status">
                  Параметры сохранены
                </p>
              )}
              <Submit busy={metadata.busy} />
            </form>
          </Panel>
        </div>
      )}
    </>
  )
}
