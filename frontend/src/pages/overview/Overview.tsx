import { Activity, ChevronRight, Database, Rocket, Server, SlidersHorizontal } from 'lucide-react'
import { useUnit } from 'effector-react'
import { Link } from 'react-router-dom'
import type { DataCluster } from '../../entities/data/types'
import { operationTitle } from '../../entities/operation/labels'
import { $session, allows } from '../../entities/session/model'
import { useResource } from '../../shared/api/model'
import { values, type Envelope, type Operation, type Vps } from '../../shared/api/types'
import { Busy, Empty, ErrorNotice, Heading, Panel, Status, date } from '../../shared/ui'
import '../../shared/ui/section.css'
import './overview.css'

const clusterPriority: Record<string, number> = { failed: 0, degraded: 0, stopped: 1, draft: 3 }

export function OverviewPage() {
  const session = useUnit($session)
  const readHosts = allows(session, 'vps.read')
  const readOps = allows(session, 'vps.operations.read', [])
  const readData = allows(session, 'data.cluster.read')
  const hosts = useResource<Envelope<Vps>>(readHosts ? '/vps?limit=25' : null, 15000)
  const operations = useResource<Envelope<Operation>>(readOps ? '/operations?limit=5' : null, 10000)
  const data = useResource<DataCluster[]>(readData ? '/data-clusters' : null)
  const servers = values(hosts.data, 'vps')
  const recent = values(operations.data, 'operations')
  const clusters = (data.data ?? [])
    .filter((cluster) => cluster.phase !== 'archived')
    .sort(
      (a, b) =>
        (clusterPriority[a.phase] ?? 2) - (clusterPriority[b.phase] ?? 2) ||
        a.name.localeCompare(b.name, 'ru'),
    )
  const needsCheck = servers.filter(
    (host) =>
      host.preparationState === 'failed' ||
      (host.preparationState === 'ready' &&
        (host.availability !== 'reachable' || host.observation.freshness !== 'fresh')),
  )
  const links = [
    {
      title: 'Серверы',
      to: '/vps',
      icon: Server,
      visible: readHosts,
      value:
        hosts.data &&
        (hosts.data.page?.total ?? (!hosts.data.page?.hasMore ? servers.length : undefined)),
    },
    {
      title: 'Данные',
      to: '/data',
      icon: Database,
      visible: readData,
      value: data.data && clusters.length,
    },
    {
      title: 'Деплои',
      to: '/deployments',
      icon: Rocket,
      visible: allows(session, 'application.read'),
    },
    {
      title: 'Наблюдаемость',
      to: '/observability',
      icon: Activity,
      visible: [
        'observability.read',
        'observability.zone.read',
        'observability.zone.manage',
        'observability.alerts.manage',
        'observability.alerts.receive',
        'observability.alerts.channels.manage',
      ].some((right) => allows(session, right)),
    },
    {
      title: 'Конфигурации',
      to: '/configurations',
      icon: SlidersHorizontal,
      visible: allows(session, 'config.read'),
    },
  ].filter((link) => link.visible)
  return (
    <>
      <Heading title="Обзор" />
      {links.length > 0 && (
        <nav className="overview-links" aria-label="Разделы платформы">
          {links.map(({ title, to, icon: Icon, value }) => (
            <Link key={to} to={to}>
              <Icon size={17} aria-hidden="true" />
              <span className="overview-link-title">{title}</span>
              {value != null && <span>{value}</span>}
              <ChevronRight size={14} aria-hidden="true" />
            </Link>
          ))}
        </nav>
      )}
      <div className={(readHosts || readData) && readOps ? 'section-columns' : undefined}>
        {(readHosts || readData) && (
          <div>
            {readHosts && (
              <Panel
                title="Состояние серверов"
                action={
                  <Link className="text-link" to="/vps">
                    Все серверы
                  </Link>
                }
              >
                <ErrorNotice error={hosts.error} retry={hosts.reload} />
                {hosts.loading && !hosts.data && <Busy />}
                {hosts.data && (
                  <>
                    {needsCheck.length > 0 ? (
                      <ul className="section-rows">
                        {needsCheck.slice(0, 5).map((host) => (
                          <li key={host.id}>
                            <Link
                              className="section-row"
                              to={'/vps/' + encodeURIComponent(host.id)}
                            >
                              <span>
                                <span>{host.name}</span>
                                <small>Последний контакт {date(host.lastSeenAt)}</small>
                              </span>
                              <Status
                                value={
                                  host.preparationState !== 'ready'
                                    ? host.preparationState
                                    : host.availability !== 'reachable'
                                      ? host.availability
                                      : host.observation.freshness
                                }
                              />
                              <ChevronRight size={14} aria-hidden="true" />
                            </Link>
                          </li>
                        ))}
                      </ul>
                    ) : (
                      <Empty>
                        {servers.length
                          ? 'Среди проверенных серверов нет проблем.'
                          : 'Серверов пока нет.'}
                      </Empty>
                    )}
                    {(hosts.data.page?.hasMore || needsCheck.length > 5) && (
                      <div className="panel-footer">
                        {hosts.data.page?.hasMore
                          ? `Проверено серверов: ${servers.length}`
                          : `Требуют внимания: ${needsCheck.length}`}
                      </div>
                    )}
                  </>
                )}
              </Panel>
            )}
            {readData && (
              <Panel
                title="Кластеры данных"
                action={
                  <Link className="text-link" to="/data">
                    Все кластеры
                  </Link>
                }
              >
                <ErrorNotice error={data.error} retry={data.reload} />
                {data.loading && !data.data && <Busy />}
                {data.data &&
                  (clusters.length ? (
                    <ul className="section-rows">
                      {clusters.slice(0, 4).map((cluster) => (
                        <li key={cluster.id}>
                          <Link
                            className="section-row"
                            to={'/data/' + encodeURIComponent(cluster.id)}
                          >
                            <span>
                              <span>{cluster.name}</span>
                              <small>{cluster.engine}</small>
                            </span>
                            <Status value={cluster.phase} />
                            <ChevronRight size={14} aria-hidden="true" />
                          </Link>
                        </li>
                      ))}
                    </ul>
                  ) : (
                    <Empty>Кластеров пока нет.</Empty>
                  ))}
              </Panel>
            )}
          </div>
        )}
        {readOps && (
          <Panel
            title="Последние операции"
            action={
              <Link className="text-link" to="/operations">
                Все операции
              </Link>
            }
          >
            <ErrorNotice error={operations.error} retry={operations.reload} />
            {operations.loading && !operations.data && <Busy />}
            {operations.data &&
              (recent.length ? (
                <ul className="section-rows">
                  {recent.map((operation) => (
                    <li key={operation.id}>
                      <Link
                        className="section-row"
                        to={'/operations/' + encodeURIComponent(operation.id)}
                      >
                        <span>
                          <span>{operationTitle(operation.kind)}</span>
                          <small>{date(operation.queuedAt)}</small>
                        </span>
                        <Status value={operation.status} />
                        <ChevronRight size={14} aria-hidden="true" />
                      </Link>
                    </li>
                  ))}
                </ul>
              ) : (
                <Empty>Операций пока нет.</Empty>
              ))}
          </Panel>
        )}
      </div>
      {!links.length && !readOps && <Empty>Разделы появятся после назначения доступа.</Empty>}
    </>
  )
}
