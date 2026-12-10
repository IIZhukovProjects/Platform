import { ControlButton, ControlInput, ControlTextarea } from '../../shared/ui/controls'
import { lazy, Suspense } from 'react'
import { Link, useParams } from 'react-router-dom'
import {
  Activity,
  ChevronRight,
  Database,
  ListChecks,
  Settings2,
  Terminal,
  type LucideIcon,
} from 'lucide-react'
import { useUnit } from 'effector-react'
import { $session, allows } from '../../entities/session/model'
import { useResource } from '../../shared/api/model'
import { useHostMetrics } from '../../entities/observability/host'
import { single, type Envelope, type Vps } from '../../shared/api/types'
import {
  Heading,
  Empty,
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
import { HostComposeProjects, HostReleaseReplicas } from './Workloads'
import { HostDatabases } from './Databases'
import './vps.css'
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
  const metrics = allows(session, 'vps.metrics.read')
  const operations = can('vps.operations.read')
  const databases = allows(session, 'data.cluster.read')
  const terminal = can('terminal.create') && !!host?.allowedActions.includes('terminal.create')
  const settings =
    can('vps.connection.update') ||
    can('vps.agent.manage') ||
    can('vps.detach') ||
    !!host?.allowedActions.some((action) => ['vps.update', 'vps.prepare'].includes(action))
  const sectionName = {
    ssh: 'SSH',
    configuration: 'Конфигурация агента',
    'configuration-history': 'История конфигурации',
    agent: 'Агент',
    metrics: 'Метрики',
    operations: 'Операции',
    projects: 'Доступ проектов',
    compose: 'Compose-проекты',
    databases: 'Базы данных и хранилища',
    terminal: 'Терминал',
    settings: 'Настройки сервера',
    detach: 'Отсоединение',
  }[tab ?? '']
  const underSettings = [
    'ssh',
    'configuration',
    'configuration-history',
    'agent',
    'detach',
  ].includes(tab ?? '')
  return (
    <div className="vps-detail">
      <nav className="vps-crumbs" aria-label="Путь к серверу">
        <Link to="/vps">Серверы</Link>
        {tab && host && (
          <>
            <ChevronRight aria-hidden="true" size={13} />
            <Link to={root}>{host.name}</Link>
          </>
        )}
        {underSettings && (
          <>
            <ChevronRight aria-hidden="true" size={13} />
            <Link to={root + '/settings'}>Настройки сервера</Link>
          </>
        )}
      </nav>
      <Heading
        title={tab ? (sectionName ?? 'Раздел сервера') : (host?.name ?? 'Сервер')}
        subtitle={
          !tab && host
            ? `${host.ssh.host} · ${host.os?.name ?? 'VPS'} ${host.os?.version ?? ''}`
            : undefined
        }
        actions={
          !tab &&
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
          {!tab ? (
            <>
              <Overview host={host} />
              <nav className="vps-links" aria-label="Разделы сервера">
                <SectionLink to={root + '/agent'} icon={Activity}>
                  Агент
                </SectionLink>
                {metrics && (
                  <SectionLink to={root + '/metrics'} icon={Activity}>
                    Метрики
                  </SectionLink>
                )}
                {operations && (
                  <SectionLink to={root + '/operations'} icon={ListChecks}>
                    Операции
                  </SectionLink>
                )}
                {databases && (
                  <SectionLink to={root + '/databases'} icon={Database}>
                    Базы данных
                  </SectionLink>
                )}
                {terminal && (
                  <SectionLink to={root + '/terminal'} icon={Terminal} desktop>
                    Терминал
                  </SectionLink>
                )}
                {settings && (
                  <SectionLink to={root + '/settings'} icon={Settings2} desktop>
                    Настройки сервера
                  </SectionLink>
                )}
              </nav>
              <HostReleaseReplicas hostId={host.id} />
              {operations && <HostComposeProjects host={host} root={root} />}
              <HostConnection host={host} root={root} />
            </>
          ) : tab === 'ssh' && can('vps.connection.update') ? (
            <SshPage host={host} />
          ) : ['configuration', 'configuration-history'].includes(tab ?? '') &&
            can('vps.agent.manage') ? (
            <ConfigurationPage host={host} versions={tab === 'configuration-history'} />
          ) : tab === 'agent' ? (
            <AgentPage host={host} />
          ) : tab === 'metrics' && metrics ? (
            <MetricsPage host={host} />
          ) : tab === 'operations' && operations ? (
            <OperationsList
              vpsId={host.id}
              commandsEnabled={host.allowedActions.includes('vps.command')}
            />
          ) : tab === 'projects' ? (
            <ProjectsPage host={host} />
          ) : tab === 'compose' && operations ? (
            <HostComposeProjects host={host} root={root} manage />
          ) : tab === 'databases' && databases ? (
            <HostDatabases hostId={host.id} />
          ) : tab === 'settings' && settings ? (
            <ServerSettings host={host} root={root} />
          ) : tab === 'terminal' && terminal ? (
            <Suspense fallback={<Busy />}>
              <TerminalPanel host={host} />
            </Suspense>
          ) : tab === 'detach' && can('vps.detach') ? (
            <DetachPage host={host} />
          ) : (
            <Empty>Раздел недоступен или недостаточно прав.</Empty>
          )}
        </>
      ) : (
        query.loading && <Busy />
      )}
    </div>
  )
}
function SectionLink({
  to,
  icon: Icon,
  children,
  desktop = false,
}: {
  to: string
  icon: LucideIcon
  children: string
  desktop?: boolean
}) {
  return (
    <Link className={'vps-section-link' + (desktop ? ' desktop-control' : '')} to={to}>
      <Icon size={16} aria-hidden="true" />
      <strong>{children}</strong>
      <ChevronRight size={14} aria-hidden="true" />
    </Link>
  )
}

function Overview({ host }: { host: Vps }) {
  const cmd = useCommand()
  const session = useUnit($session)
  const canReadMetrics = allows(session, 'vps.metrics.read')
  const metrics = useHostMetrics(canReadMetrics ? host.id : undefined)
  const { latest } = metrics
  return (
    <>
      <div className="vps-health">
        <span>
          <strong>Последний контакт</strong> {date(host.lastSeenAt)}
        </span>
        {host.observation.freshness !== 'fresh' && (
          <span>
            Наблюдения <Status value={host.observation.freshness} />
          </span>
        )}
        {host.maintenance && <span>Режим обслуживания</span>}
        {!!metrics.error && <span role="status">Метрики недоступны</span>}
        {canReadMetrics && host.preparationState === 'ready' && (
          <ControlButton
            className="text-link desktop-control"
            disabled={cmd.busy}
            onClick={() =>
              void cmd.run('/vps/' + host.id + '/observations', { method: 'POST', body: {} }, true)
            }
          >
            Обновить наблюдения
          </ControlButton>
        )}
      </div>
      <CommandFeedback command={cmd} />
      <OperationReceipt response={cmd.result} />
      <div className="stats vps-stats">
        {[
          [
            'CPU',
            percent(latest.get('cpu_usage_ratio')),
            host.capacity ? `${host.capacity.cpuCores} vCPU` : '',
          ],
          ['RAM', bytes(latest.get('memory_used_bytes')), bytes(host.capacity?.memoryBytes)],
          ['Диск', bytes(latest.get('disk_used_bytes')), bytes(host.capacity?.diskBytes)],
          ['Запущенные контейнеры', host.runningInstanceCount ?? '—', 'Docker'],
        ].map(([label, value, sub]) => (
          <div className="stat" key={label}>
            <div className="stat-top">{label}</div>
            <div className="stat-value">{value}</div>
            <div className="stat-bottom">{sub}</div>
          </div>
        ))}
      </div>
    </>
  )
}

function HostConnection({ host, root }: { host: Vps; root: string }) {
  return (
    <Panel
      title="Подключение"
      action={
        <Link className="text-link" to={root + '/projects'}>
          Доступ проектов
        </Link>
      }
    >
      <div className="vps-connection">
        <KV label="Публичный IP">{host.addresses.publicIpv4 ?? host.addresses.publicIpv6}</KV>
        <KV label="Приватный IP">{host.addresses.privateIpv4}</KV>
        <KV label="SSH">
          {host.ssh.username}@{host.ssh.host}:{host.ssh.port}
        </KV>
        <KV label="Docker / Compose">
          {host.runtime
            ? `${host.runtime.dockerVersion ?? '—'} / ${host.runtime.composeVersion ?? '—'}`
            : '—'}
        </KV>
      </div>
    </Panel>
  )
}

function ServerSettings({ host, root }: { host: Vps; root: string }) {
  const metadata = useCommand()
  const cmd = useCommand()
  const session = useUnit($session)
  return (
    <>
      <nav className="vps-links" aria-label="Настройки сервера">
        {allows(session, 'vps.connection.update', []) && (
          <SectionLink to={root + '/ssh'} icon={Terminal}>
            SSH
          </SectionLink>
        )}
        {allows(session, 'vps.read') && (
          <SectionLink to={root + '/agent'} icon={Activity}>
            Агент
          </SectionLink>
        )}
        {allows(session, 'vps.agent.manage', []) && (
          <>
            <SectionLink to={root + '/configuration'} icon={Settings2}>
              Конфигурация агента
            </SectionLink>
          </>
        )}
        {allows(session, 'vps.detach', []) && (
          <SectionLink to={root + '/detach'} icon={Settings2}>
            Отсоединение
          </SectionLink>
        )}
      </nav>
      <div className="desktop-control row-actions">
        {host.allowedActions.includes('vps.prepare') && (
          <ControlButton
            className="btn"
            disabled={cmd.busy}
            onClick={() =>
              void cmd.run('/vps/' + host.id + '/prepare', { method: 'POST', body: {} }, true)
            }
          >
            Подготовить заново
          </ControlButton>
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
                <ControlInput
                  name="name"
                  defaultValue={host.name}
                  pattern="[a-z][a-z0-9\-]{0,48}"
                  required
                />
              </Field>
              <Field label="Метки (JSON)">
                <ControlTextarea
                  name="labels"
                  onInput={validateJson}
                  defaultValue={JSON.stringify(host.labels, null, 2)}
                  required
                />
              </Field>
              <ControlInput
                type="checkbox"
                name="maintenance"
                defaultChecked={host.maintenance}
                className="check-field"
              >
                Обслуживание
              </ControlInput>
              <ControlInput
                type="checkbox"
                name="schedulingEnabled"
                defaultChecked={host.schedulingEnabled}
                className="check-field"
              >
                Разрешить размещение
              </ControlInput>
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
