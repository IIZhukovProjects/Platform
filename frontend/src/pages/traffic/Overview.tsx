import { useEffect } from 'react'
import { ArrowRight, ChevronRight, Globe, Server, ShieldCheck } from 'lucide-react'
import { Link } from 'react-router-dom'
import { useUnit } from 'effector-react'
import { catalogPath, type Environment, type Service } from '../../entities/catalog/types'
import { $session, allows } from '../../entities/session/model'
import type {
  Certificates,
  Deployment,
  PoolSpec,
  ProxyHost,
  ProxyRoute,
} from '../../entities/traffic/types'
import { $responses, loadFx, useResource } from '../../shared/api/model'
import { values, type Envelope, type Vps } from '../../shared/api/types'
import { Busy, Empty, Panel, Status } from '../../shared/ui'

const runtimeLabels: Record<string, string> = {
  running: 'Работает',
  stopped: 'Остановлен',
  absent: 'Отсутствует',
  degraded: 'Частично доступен',
  unavailable: 'Недоступен',
  unknown: 'Неизвестно',
  stale: 'Устарели данные',
}
const replicaLabels = { ready: 'Готова', draining: 'Выводится', disabled: 'Отключена' }
const localizedDate = (value: number) =>
  new Intl.DateTimeFormat('ru-RU', { dateStyle: 'medium' }).format(new Date(value * 1000))

function useProxyLabels(spec: PoolSpec, canManage: boolean) {
  const session = useUnit($session)
  const handlers = useUnit($responses)
  const hosts = useResource<ProxyHost[]>(canManage ? '/traffic/hosts' : null)
  const vps = useResource<Envelope<Vps>>(allows(session, 'vps.read', []) ? '/vps' : null)
  const hostAddresses = new Map((hosts.data ?? []).map((host) => [host.id, host.meshAddress]))
  const hostNames = new Map([
    ...(hosts.data ?? []).map((host) => [host.id, host.name] as const),
    ...values(vps.data, 'vps').map((host) => [host.id, host.name] as const),
  ])
  const projects = new Set<string>()
  const apps = new Set<string>()
  for (const backend of spec.backends) {
    if (!allows(session, 'application.read', [backend.projectId])) continue
    if (allows(session, 'project.read', [backend.projectId]))
      projects.add(catalogPath('projects', backend.projectId) + '/services')
    apps.add(catalogPath('applications', backend.applicationId) + '/environments')
  }
  const paths = JSON.stringify(Array.from([...projects, ...apps]).sort())
  useEffect(() => {
    for (const path of JSON.parse(paths) as string[]) void loadFx(path).catch(() => {})
  }, [paths])
  const services = new Map<string, Service>()
  const environments = new Map<string, Environment>()
  for (const path of projects) {
    for (const service of (handlers[path]?.data as Service[] | undefined) ?? [])
      services.set(service.id, service)
  }
  for (const path of apps) {
    for (const environment of (handlers[path]?.data as Environment[] | undefined) ?? [])
      environments.set(environment.id, environment)
  }
  return { hostNames, hostAddresses, services, environments }
}

export function ProxyOverview({
  spec,
  deployments,
  certificates,
  canManage,
  canReadOperations,
  retryBusy,
  deploymentLoading,
  certificateLoading,
  onRetry,
  onCertificates,
}: {
  spec: PoolSpec
  deployments: Deployment[]
  certificates?: Certificates
  canManage: boolean
  canReadOperations: boolean
  retryBusy: boolean
  deploymentLoading: boolean
  certificateLoading: boolean
  onRetry: () => void
  onCertificates: () => void
}) {
  const { hostNames, hostAddresses, services, environments } = useProxyLabels(spec, canManage)
  const backends = new Map(spec.backends.map((backend) => [backend.id, backend]))
  const certificatesByHost = new Map(certificates?.domains.map((item) => [item.hostname, item]))
  const deploymentByHost = new Map(deployments.map((item) => [item.vpsId, item]))
  const nodes = new Map(spec.nodes.map((node) => [node.vpsId, node]))
  const domains = new Map<string, ProxyRoute[]>()
  for (const route of spec.routes) {
    const routes = domains.get(route.hostname) ?? []
    routes.push(route)
    domains.set(route.hostname, routes)
  }
  const canIssue = spec.routes.some((route) => route.tls === 'automatic')
  const deleting = !spec.nodes.length
  const staleNodes = deployments.some(
    (deployment) =>
      deployment.status === 'failed' || deployment.appliedRevision !== deployment.desiredRevision,
  )

  return (
    <div className="proxy-overview">
      <section className="proxy-overview-section" aria-labelledby="proxy-domains">
        <div className="proxy-section-header">
          <h2 id="proxy-domains">Домены и маршруты</h2>
          {canManage && canIssue && !deleting && (
            <button type="button" className="btn" disabled={retryBusy} onClick={onCertificates}>
              Выпустить / продлить TLS
            </button>
          )}
        </div>
        {certificates?.error && (
          <p className="proxy-inline-error" role="status">
            {certificates.error}
          </p>
        )}
        {certificates?.operationId && canReadOperations && (
          <Link
            className="text-link proxy-cert-operation"
            to={'/operations/' + encodeURIComponent(certificates.operationId)}
          >
            Операция выпуска сертификатов
          </Link>
        )}
        {domains.size === 0 && (
          <Panel>
            <Empty>Маршруты не настроены.</Empty>
          </Panel>
        )}
        {Array.from(domains, ([host, routes]) => {
          const certificate = certificatesByHost.get(host)
          const automatic = routes[0].tls === 'automatic'
          const certText =
            certificate?.status === 'ready' && certificate.expiresAt
              ? 'До ' + localizedDate(certificate.expiresAt)
              : certificate?.status === 'pending'
                ? 'Ожидает выпуска'
                : certificate?.status === 'expired'
                  ? 'Срок истёк'
                  : certificate?.status !== undefined
                    ? certificate.status
                    : certificateLoading
                      ? 'Загрузка сертификата…'
                      : 'Нет данных о сертификате'
          return (
            <Panel key={host} className="proxy-domain">
              <div className="proxy-domain-heading">
                <Globe size={18} aria-hidden="true" />
                <h3>{host}</h3>
                <span className={'badge ' + (automatic ? 'blue' : 'gray')}>
                  {automatic ? 'HTTPS' : 'HTTP'}
                </span>
              </div>
              {automatic && (
                <p className="proxy-certificate">
                  <ShieldCheck size={14} aria-hidden="true" /> {certText}
                </p>
              )}
              <div className="proxy-routes">
                {routes.map((route) => {
                  const backend = backends.get(route.backendPoolId)
                  const service = backend && services.get(backend.serviceId)
                  const target = service?.name ?? backend?.serviceId ?? route.backendPoolId
                  const environment =
                    backend &&
                    (environments.get(backend.environmentId)?.kind ?? backend.environmentId)
                  const replicas = backend?.replicas ?? []
                  const ready = replicas.filter((replica) => replica.state === 'ready').length
                  return (
                    <details className="proxy-route" key={route.id}>
                      <summary>
                        <code>{route.pathPrefix}</code>
                        <ArrowRight size={14} aria-hidden="true" />
                        <span className="proxy-route-target">
                          <strong>{target}</strong>
                          {environment && <small>{environment}</small>}
                        </span>
                        <span
                          className={'proxy-replica-count ' + (!ready ? 'proxy-inline-error' : '')}
                        >
                          {ready} из {replicas.length} готовы
                        </span>
                        <ChevronRight className="proxy-route-caret" size={15} aria-hidden="true" />
                      </summary>
                      {replicas.length ? (
                        <ul className="proxy-replicas">
                          {replicas.map((replica) => (
                            <li key={replica.id}>
                              <Server size={14} aria-hidden="true" />
                              <strong title={replica.vpsId}>
                                {hostNames.get(replica.vpsId) ?? replica.vpsId}
                              </strong>
                              <code>
                                {hostAddresses.has(replica.vpsId)
                                  ? hostAddresses.get(replica.vpsId) + ':'
                                  : ''}
                                {replica.port}
                              </code>
                              <span>
                                Вес {replica.weight} ·{' '}
                                {replicaLabels[replica.state] ?? replica.state}
                              </span>
                            </li>
                          ))}
                        </ul>
                      ) : (
                        <Empty>Реплик пока нет.</Empty>
                      )}
                    </details>
                  )
                })}
              </div>
            </Panel>
          )
        })}
      </section>
      <section className="proxy-overview-section" aria-labelledby="proxy-nodes">
        <div className="proxy-section-header">
          <h2 id="proxy-nodes">Узлы и применение</h2>
          {canManage && (staleNodes || deleting) && (
            <button type="button" className="btn" disabled={retryBusy} onClick={onRetry}>
              {deleting ? 'Повторить остановку' : 'Повторить применение'}
            </button>
          )}
        </div>
        {deploymentLoading && !deployments.length && (
          <Panel>
            <Busy />
          </Panel>
        )}
        {Array.from(new Set([...nodes.keys(), ...deploymentByHost.keys()]), (id) => {
          const node = nodes.get(id)
          const deployment = deploymentByHost.get(id)
          return (
            <Panel key={id} className="proxy-node">
              <div className="proxy-node-heading">
                <Server size={16} aria-hidden="true" />
                <h3 title={id}>{hostNames.get(id) ?? id}</h3>
                {deployment && <Status value={deployment.status} />}
              </div>
              <dl>
                <div>
                  <dt>Внешний IP</dt>
                  <dd>
                    {node ? (
                      <code>
                        {node.bindAddress}
                        {node.httpPort && node.httpPort !== 80 ? ':' + node.httpPort : ''}
                      </code>
                    ) : (
                      'Узел удаляется'
                    )}
                  </dd>
                </div>
                <div>
                  <dt>nginx</dt>
                  <dd>
                    {deployment
                      ? (runtimeLabels[deployment.runtimeStatus] ?? deployment.runtimeStatus)
                      : '—'}
                  </dd>
                </div>
                {deployment && (
                  <div>
                    <dt>Применено</dt>
                    <dd>
                      {deployment.appliedRevision ?? '—'} из {deployment.desiredRevision}
                    </dd>
                  </div>
                )}
              </dl>
              {deployment?.error && <p className="proxy-inline-error">{deployment.error}</p>}
              {deployment?.runtimeError && (
                <p className="proxy-inline-error">{deployment.runtimeError}</p>
              )}
              {deployment?.operationId && canReadOperations && (
                <Link
                  className="text-link"
                  to={'/operations/' + encodeURIComponent(deployment.operationId)}
                >
                  Операция применения
                </Link>
              )}
            </Panel>
          )
        })}
        {!deploymentLoading && !nodes.size && !deployments.length && (
          <Panel>
            <Empty>Нет узлов.</Empty>
          </Panel>
        )}
      </section>
    </div>
  )
}
