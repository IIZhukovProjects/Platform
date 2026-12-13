import { useEffect, useState } from 'react'
import { useUnit } from 'effector-react'
import { Link, useNavigate, useParams } from 'react-router-dom'
import { ArrowUpRight, Trash2 } from 'lucide-react'
import {
  catalogPath,
  type Application,
  type Service,
  type Project,
} from '../../entities/catalog/types'
import type { DataCluster } from '../../entities/data/types'
import { isDeliveryRunning, type DeliveryOverview } from '../../entities/delivery/types'
import { environmentDeploymentLink, deploymentOperationLink } from '../../entities/delivery/types'
import { $session, allows } from '../../entities/session/model'
import { useResource } from '../../shared/api/model'
import { Busy, Empty, ErrorNotice, Heading, JsonView, Panel, Status, Table } from '../../shared/ui'
import { PageBreadcrumb } from '../../shared/ui/PageBreadcrumb'
import { ObservabilityIdentities } from '../observability/Identities'
import {
  missingGrafanaRoute,
  grafanaExploreLink,
  telemetrySections,
  type GrafanaLinks,
} from '../../entities/observability/grafana'
import { projectObservabilityPath } from '../../entities/observability/types'
import { ControlButton } from '../../shared/ui/controls'
import { confirmAction } from '../../shared/ui/Confirmations'
import { useCommand } from '../../shared/ui'

export function ServicePage() {
  const navigate = useNavigate()
  const remove = useCommand()
  const { applicationId = '', serviceId = '', section = '' } = useParams()
  const app = useResource<Application>(catalogPath('applications', applicationId))
  const service = useResource<Service>(catalogPath('services', serviceId))
  const project = useResource<Project>(
    app.data ? '/projects/' + encodeURIComponent(app.data.projectId) : null,
  )
  const [deliveryPoll, setDeliveryPoll] = useState(30000)
  const summary = useResource<DeliveryOverview>(
    app.data && !section ? '/deployments?applicationId=' + encodeURIComponent(applicationId) : null,
    deliveryPoll,
  )
  const delivery = { ...summary, data: summary.data?.deliveries[applicationId] }
  const envs = { ...summary, data: summary.data?.environments }
  const deliveryRunning = delivery.data?.operations.some(isDeliveryRunning) ?? false
  useEffect(() => setDeliveryPoll(deliveryRunning ? 5000 : 30000), [deliveryRunning])
  const session = useUnit($session)
  const readTelemetry = Boolean(
    app.data && allows(session, 'observability.read', [app.data.projectId]),
  )
  const monitorRoot = app.data ? projectObservabilityPath(app.data.projectId) : null
  const grafana = useResource<GrafanaLinks>(
    readTelemetry && monitorRoot && app.data && service.data?.applicationId === app.data.id
      ? monitorRoot + '/grafana-links?serviceId=' + encodeURIComponent(serviceId)
      : null,
  )
  const clusters = useResource<DataCluster[]>(
    section === 'data' && app.data ? '/data-clusters' : null,
  )
  const root =
    '/applications/' +
    encodeURIComponent(applicationId) +
    '/services/' +
    encodeURIComponent(serviceId)
  if (!app.data || !service.data)
    return (
      <>
        <ErrorNotice
          error={app.error ?? service.error}
          retry={() => {
            void app.reload()
            void service.reload()
          }}
        />
        {app.loading || service.loading ? <Busy page /> : <Empty>Сервис недоступен.</Empty>}
      </>
    )
  const application = app.data,
    record = service.data
  if (record.applicationId !== application.id)
    return <Empty>Сервис не принадлежит приложению.</Empty>
  const tabs = [
    { id: '', label: 'Окружения и деплои' },
    { id: 'data', label: 'Кластеры данных' },
    { id: 'accounts', label: 'Учётные записи' },
    { id: 'definition', label: 'Определение' },
  ]
  const current = tabs.find((tab) => tab.id === section)
  const telemetry = telemetrySections.find((tab) => tab.id === section)
  const canRemove =
    record.canDelete === true &&
    !service.error &&
    record.source === 'manifest' &&
    record.discoveryStatus === 'missing' &&
    allows(session, 'project.update', [application.projectId])
  const grafanaLink = (kind: (typeof telemetrySections)[number]['id']) =>
    monitorRoot ? grafanaExploreLink(monitorRoot, grafana.data, kind, serviceId) : undefined
  return (
    <>
      <PageBreadcrumb
        items={[
          { label: 'Проекты', to: '/projects' },
          { label: project.data?.name ?? 'Проект', to: '/projects/' + application.projectId },
          { label: application.name, to: catalogPath('applications', application.id) },
          { label: record.name, to: root },
          {
            label: current?.label ?? telemetry?.label ?? 'Раздел',
            to: root + (section ? '/' + section : ''),
          },
        ]}
      />
      <Heading
        title={record.name}
        subtitle={record.description || record.key}
        actions={
          canRemove && (
            <ControlButton
              className="btn danger"
              iconOnly
              disabled={remove.busy}
              onClick={async () => {
                if (!(await confirmAction(`Удалить сервис «${record.name}» из каталога?`))) return
                if (
                  await remove.run(catalogPath('services', record.id), {
                    method: 'DELETE',
                    revision: record.revision,
                  })
                )
                  navigate(catalogPath('applications', application.id), { replace: true })
              }}
            >
              <Trash2 size={16} aria-hidden="true" />
              Удалить сервис
            </ControlButton>
          )
        }
      />
      <ErrorNotice error={remove.error} retry={service.reload} />
      <nav className="service-section-nav" aria-label="Разделы сервиса">
        {tabs.map((tab) => (
          <Link
            key={tab.id}
            to={root + (tab.id ? '/' + tab.id : '')}
            aria-current={section === tab.id ? 'page' : undefined}
          >
            {tab.label}
          </Link>
        ))}
        {readTelemetry &&
          telemetrySections.map(({ id, label }) => {
            const href = grafanaLink(id)
            return href ? (
              <a key={id} href={href} target="_blank" rel="noreferrer">
                {label} <ArrowUpRight size={13} aria-hidden="true" />
              </a>
            ) : null
          })}
      </nav>
      {record.discoveryStatus === 'missing' && (
        <p className="notice">
          Сервис отсутствует в текущем YAML. Сохранённое определение остаётся в каталоге.
        </p>
      )}
      {!section && (
        <>
          <ErrorNotice error={envs.error} retry={envs.reload} />
          <ErrorNotice error={delivery.error} retry={delivery.reload} stale={!!delivery.data} />
          {envs.loading && !envs.data ? (
            <Busy />
          ) : envs.data?.length ? (
            envs.data.map((env) => {
              const state = delivery.data?.environments.find((item) => item.id === env.id)
              const instances =
                state?.active?.instances.filter(
                  (item) => item.serviceId === record.id || item.component === record.key,
                ) ?? []
              const release = delivery.data?.releases.find(
                (item) => item.id === state?.active?.releaseId,
              )
              return (
                <Panel
                  key={env.id}
                  title={env.kind}
                  action={
                    <Link
                      className="text-link"
                      to={
                        environmentDeploymentLink(application.projectId, application.id, env.id) +
                        '?service=' +
                        encodeURIComponent(record.key)
                      }
                    >
                      Открыть деплой →
                    </Link>
                  }
                >
                  {state?.needsAttention && (
                    <p className="notice">Окружение требует восстановления.</p>
                  )}
                  {state?.operationId && (
                    <p className="padded">
                      <Link
                        className="text-link"
                        to={deploymentOperationLink(application.id, state.operationId)}
                      >
                        Операция окружения →
                      </Link>
                    </p>
                  )}
                  {release && (
                    <p className="padded secondary">
                      Активный релиз окружения · <code>{release.commitSha.slice(0, 12)}</code>
                    </p>
                  )}
                  {delivery.loading && !delivery.data ? (
                    <Busy />
                  ) : instances.length ? (
                    <Table
                      heads={['Реплика', 'VPS', 'Адрес', 'CPU / RAM / диск']}
                      rows={instances.map((instance) => [
                        instance.component,
                        <Link
                          className="text-link"
                          to={'/vps/' + encodeURIComponent(instance.vpsId)}
                        >
                          {instance.vpsId}
                        </Link>,
                        <code>
                          {instance.ip}:{instance.port}
                        </code>,
                        instance.resources
                          ? `${instance.resources.cpuCores} CPU / ${instance.resources.memoryMiB} MiB / ${instance.resources.diskMiB} MiB`
                          : '—',
                      ])}
                    />
                  ) : (
                    !delivery.error && <Empty>Активных реплик сервиса нет.</Empty>
                  )}
                </Panel>
              )
            })
          ) : (
            !envs.error && <Empty>Окружений пока нет.</Empty>
          )}
        </>
      )}
      {telemetry && (
        <Panel title={telemetry.label}>
          <ErrorNotice
            error={missingGrafanaRoute(grafana.error) ? undefined : grafana.error}
            retry={grafana.reload}
          />
          {grafana.loading && !grafana.data ? (
            <Busy />
          ) : (
            <ServiceExploreLink href={grafanaLink(telemetry.id)} />
          )}
        </Panel>
      )}
      {section === 'data' && (
        <Panel title="Кластеры данных">
          <ErrorNotice error={clusters.error} retry={clusters.reload} />
          {clusters.loading && !clusters.data ? (
            <Busy />
          ) : (
            <Table
              heads={['Кластер', 'Тип', 'Состояние']}
              rows={(clusters.data ?? [])
                .filter((cluster) =>
                  cluster.bindings.some(
                    (binding) =>
                      binding.projectId === application.projectId &&
                      (!binding.applicationId || binding.applicationId === application.id) &&
                      (!binding.serviceId || binding.serviceId === record.id),
                  ),
                )
                .map((cluster) => [
                  <Link to={'/data/' + cluster.id}>{cluster.name}</Link>,
                  cluster.kind,
                  <Status value={cluster.phase} />,
                ])}
            />
          )}
        </Panel>
      )}
      {section === 'accounts' && (
        <ObservabilityIdentities application={application} serviceId={record.id} />
      )}
      {section === 'definition' && (
        <>
          <Panel title="Источник">
            <div className="form">
              <Status value={record.discoveryStatus} />
              <p>
                {record.source === 'manifest' ? 'service.yaml' : 'Ручной сервис'} ·{' '}
                <code>{record.manifestPath ?? record.sourcePath ?? record.key}</code>
              </p>
            </div>
          </Panel>
          <JsonView value={record.definition} />
        </>
      )}
      {!current && !telemetry && <Empty>Раздел не найден.</Empty>}
    </>
  )
}

function ServiceExploreLink({ href }: { href?: string }) {
  return href ? (
    <p className="padded">
      <a className="text-link" href={href} target="_blank" rel="noreferrer">
        Открыть в Grafana Explore <ArrowUpRight size={14} aria-hidden="true" />
      </a>
    </p>
  ) : (
    <Empty>Grafana для этого проекта недоступна.</Empty>
  )
}
