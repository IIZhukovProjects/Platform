import { Tooltip } from '@gravity-ui/uikit'
import { VpsMetadata } from './Settings'
import { VpsStatus } from './status'
import { PageBreadcrumb } from '../../shared/ui/PageBreadcrumb'
import { ControlButton, ButtonLink } from '../../shared/ui/controls'
import { lazy, Suspense } from 'react'
import { Link, Navigate, useParams } from 'react-router-dom'
import {
  Activity,
  Cpu,
  Unplug,
  Settings,
  RotateCw,
  Database,
  ListChecks,
  Boxes,
  Terminal,
  type LucideIcon,
} from 'lucide-react'
import { useUnit } from 'effector-react'
import { $session, allows } from '../../entities/session/model'
import { useResource } from '../../shared/api/model'
import { useHostMetrics } from '../../entities/observability/host'
import { safeGrafanaLink } from '../../entities/observability/grafana'
import { single, type Envelope, type Vps } from '../../shared/api/types'
import {
  Heading,
  Empty,
  ErrorNotice,
  Busy,
  Status,
  Panel,
  useCommand,
  CommandFeedback,
  date,
  bytes,
  percent,
} from '../../shared/ui'
import { OperationReceipt } from '../../entities/operation/ui'
import { SshPage, AgentPage, ProjectsPage, DetachPage, MetricsPage } from './Sections'
import { HostReleaseReplicas } from './Workloads'
import { HostObservability } from './Observability'
import { HostDatabases } from './Databases'
import { VpsMigration } from './Migration'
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
  const workloads = allows(session, 'project.read') && allows(session, 'application.read')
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
    workloads: 'Приложения на сервере',
    databases: 'Базы данных и хранилища',
    terminal: 'Терминал',
    settings: 'Настройки сервера',
    detach: 'Отсоединение',
    migration: 'Перенос нагрузок',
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
      <PageBreadcrumb
        items={[
          { label: 'Серверы', to: '/vps' },
          ...(host ? [{ label: host.name, to: root }] : []),
          ...(underSettings ? [{ label: 'Настройки сервера', to: root + '/settings' }] : []),
          ...(tab ? [{ label: sectionName ?? 'Раздел сервера', to: root + '/' + tab }] : []),
        ]}
      />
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
            <div className="row-actions">
              <VpsStatus host={host} />
              {settings && (
                <Tooltip content="Настройки" openDelay={150}>
                  <span className="project-action-anchor">
                    <ButtonLink
                      className="btn"
                      aria-label="Настройки сервера"
                      to={root + '/settings'}
                    >
                      <Settings size={16} />
                    </ButtonLink>
                  </span>
                </Tooltip>
              )}
            </div>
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
                <SectionLink to={root + '/agent'} icon={Cpu}>
                  Агент
                </SectionLink>
                {metrics && (
                  <MetricsLink root={root} grafanaAllowed={can('observability.zone.read')} />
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
                {workloads && (
                  <SectionLink to={root + '/workloads'} icon={Boxes}>
                    Приложения на сервере
                  </SectionLink>
                )}
                {session?.user.platformRole === 'administrator' &&
                  host.allowedActions.includes('vps.migrate') && (
                    <SectionLink to={root + '/migration'} icon={Boxes}>
                      Перенос нагрузок
                    </SectionLink>
                  )}
                {terminal && (
                  <SectionLink to={root + '/terminal'} icon={Terminal} desktop>
                    Терминал
                  </SectionLink>
                )}
              </nav>
              {can('observability.zone.read') && (
                <HostObservability hostId={host.id} canReadMetrics={metrics} />
              )}
              <HostReleaseReplicas hostId={host.id} />
              {databases && <HostDatabases hostId={host.id} compact />}
              <HostConnection host={host} root={root} />
            </>
          ) : tab === 'ssh' && can('vps.connection.update') ? (
            <SshPage host={host} />
          ) : ['configuration', 'configuration-history'].includes(tab ?? '') &&
            can('vps.agent.manage') ? (
            <Navigate
              replace
              to={
                root + '/agent' + (tab === 'configuration-history' ? '?configuration=history' : '')
              }
            />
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
          ) : tab === 'workloads' && workloads ? (
            <HostReleaseReplicas hostId={host.id} showTitle={false} />
          ) : tab === 'databases' && databases ? (
            <HostDatabases hostId={host.id} />
          ) : tab === 'settings' && settings ? (
            <ServerSettings host={host} root={root} reload={() => void query.reload()} />
          ) : tab === 'terminal' && terminal ? (
            <Suspense fallback={<Busy />}>
              <TerminalPanel host={host} />
            </Suspense>
          ) : tab === 'migration' &&
            session?.user.platformRole === 'administrator' &&
            host.allowedActions.includes('vps.migrate') ? (
            <VpsMigration key={host.id} host={host} />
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
  external = false,
}: {
  to: string
  icon: LucideIcon
  children: string
  desktop?: boolean
  external?: boolean
}) {
  return (
    <Tooltip content={children} openDelay={150}>
      <span className={'ui-action-anchor' + (desktop ? ' desktop-control' : '')}>
        <ButtonLink
          className="btn vps-toolbar-link"
          aria-label={children}
          to={to}
          target={external ? '_blank' : undefined}
          rel={external ? 'noopener noreferrer' : undefined}
        >
          <Icon size={16} aria-hidden="true" />
        </ButtonLink>
      </span>
    </Tooltip>
  )
}

function MetricsLink({ root, grafanaAllowed }: { root: string; grafanaAllowed: boolean }) {
  const link = useResource<{ href: string }>(
    grafanaAllowed ? root + '/observability/grafana-link' : null,
  )
  const href = link.error ? undefined : safeGrafanaLink(link.data?.href)
  if (link.loading && !link.data) {
    return (
      <ControlButton type="button" className="btn vps-toolbar-link" iconOnly disabled>
        <Activity aria-hidden="true" />
        Метрики
      </ControlButton>
    )
  }
  return (
    <SectionLink to={href ?? root + '/metrics'} icon={Activity} external={!!href}>
      Метрики
    </SectionLink>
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
            percent(latest.get('cpu_usage_ratio') ?? host.usage?.cpuRatio),
            host.capacity ? `${host.capacity.cpuCores} vCPU` : '—',
          ],
          [
            'RAM',
            bytes(latest.get('memory_used_bytes') ?? host.usage?.memoryUsedBytes),
            bytes(host.capacity?.memoryBytes),
          ],
          [
            'Диск',
            bytes(latest.get('disk_used_bytes') ?? host.usage?.diskUsedBytes),
            bytes(host.capacity?.diskBytes),
          ],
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
      <dl className="vps-connection">
        <div>
          <dt>Публичный IP</dt>
          <dd>{host.addresses.publicIpv4 ?? host.addresses.publicIpv6 ?? '—'}</dd>
        </div>
        <div>
          <dt>Приватный IP</dt>
          <dd>{host.addresses.privateIpv4 ?? '—'}</dd>
        </div>
        <div>
          <dt>SSH</dt>
          <dd>
            {host.ssh.username}@{host.ssh.host}:{host.ssh.port}
          </dd>
        </div>
        <div>
          <dt>Docker / Compose</dt>
          <dd>
            {host.runtime
              ? `${host.runtime.dockerVersion ?? '—'} / ${host.runtime.composeVersion ?? '—'}`
              : '—'}
          </dd>
        </div>
      </dl>
    </Panel>
  )
}

function ServerSettings({ host, root, reload }: { host: Vps; root: string; reload: () => void }) {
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
          <SectionLink to={root + '/agent'} icon={Cpu}>
            Агент
          </SectionLink>
        )}
        {allows(session, 'vps.detach', []) && (
          <SectionLink to={root + '/detach'} icon={Unplug}>
            Отсоединение
          </SectionLink>
        )}

        {host.allowedActions.includes('vps.prepare') && (
          <ControlButton
            iconOnly
            className="btn"
            disabled={cmd.busy}
            onClick={() =>
              void cmd.run('/vps/' + host.id + '/prepare', { method: 'POST', body: {} }, true)
            }
          >
            <RotateCw />
            Подготовить заново
          </ControlButton>
        )}
      </nav>
      <CommandFeedback command={cmd} />
      <OperationReceipt response={cmd.result} />
      <VpsMetadata host={host} onSaved={reload} />
    </>
  )
}
