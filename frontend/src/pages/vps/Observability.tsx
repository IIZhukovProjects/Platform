import { Label } from '@gravity-ui/uikit'
import { Radio, Server, Bell } from 'lucide-react'
import { Link } from 'react-router-dom'
import { useHostMetrics } from '../../entities/observability/host'
import {
  siteLabel,
  zonePath,
  type Collector,
  type Deployment,
  type Zone,
} from '../../entities/observability/types'
import { useResource } from '../../shared/api/model'
import { Busy, date, Empty, ErrorNotice, Panel, Status } from '../../shared/ui'

const signals = [
  ['cpu_usage_ratio', 'CPU'],
  ['memory_used_bytes', 'RAM'],
  ['disk_used_bytes', 'диск'],
]

function MetricAvailability({ hostId }: { hostId: string }) {
  // Share the overview subscription. Resource usage can fall back to the agent,
  // but only values from Mimir count as evidence that telemetry is available.
  const metrics = useHostMetrics(hostId)
  const names = signals
    .filter(([key]) => Number.isFinite(metrics.latest.get(key)))
    .map(([, label]) => label)
  if (metrics.error) return <Label theme="warning">Метрики недоступны</Label>
  if (!metrics.data) return <span className="secondary">Проверяем метрики…</span>
  return (
    <Label theme={names.length === signals.length ? 'success' : 'warning'}>
      {names.length ? 'Есть метрики · ' + names.join(', ') : 'Нет измерений'}
    </Label>
  )
}

export function HostObservability({
  hostId,
  canReadMetrics,
}: {
  hostId: string
  canReadMetrics: boolean
}) {
  const zones = useResource<Zone[]>('/observability/zones', 60000)
  return (
    <Panel
      title="Наблюдаемость"
      className="vps-observability"
      action={canReadMetrics && <MetricAvailability hostId={hostId} />}
    >
      <ErrorNotice error={zones.error} retry={zones.reload} stale={!!zones.data} />
      {!zones.data && zones.loading && <Busy />}
      {zones.data?.length === 0 && !zones.error && <Empty>Зоны наблюдаемости не настроены.</Empty>}
      {zones.data?.map((zone) => (
        <HostZone key={zone.id} zone={zone} hostId={hostId} />
      ))}
    </Panel>
  )
}

function HostZone({ zone, hostId }: { zone: Zone; hostId: string }) {
  const path = zonePath(zone.id)
  const root = '/observability/' + encodeURIComponent(zone.id)
  const site =
    zone.primary.vpsId === hostId ? 'primary' : zone.recovery?.vpsId === hostId ? 'recovery' : null
  const deployments = useResource<Deployment[]>(site ? path + '/deployments' : null, 30000)
  const collectors = useResource<Collector[]>(path + '/collectors', 30000)
  const monitoring = useResource<{ vpsId: string; enabled: boolean } | null>(
    path + '/monitoring',
    60000,
  )
  const deployed = deployments.data?.find((d) => d.site === site && d.vpsId === hostId)
  const collector = collectors.data?.find((c) => c.vpsId === hostId)
  const relayFailed =
    collector?.enabled && collector.collectionTransport === 'icmp' && collector.relayError
  const monitor = monitoring.data?.vpsId === hostId ? monitoring.data : null
  const pending = [deployments, collectors, monitoring].some(
    (q) => q.loading && q.data === undefined,
  )
  const failures = [deployments, collectors, monitoring].filter((q) => q.error)
  const embedded =
    collectors.data &&
    !collectors.error &&
    !(zone.ingestionMode === 'available-site' && collector?.enabled)
  return (
    <section className="vps-workload">
      <div className="vps-workload-title">
        <h3>
          <Link to={root}>{zone.name}</Link>
        </h3>
        <Link to={root + '/collectors'} className="text-link">
          Сборщики зоны
        </Link>
      </div>
      {!!failures.length && (
        <ErrorNotice
          error={failures[0].error}
          retry={() => failures.forEach((q) => q.reload())}
          stale={failures.some((q) => q.data !== undefined)}
        />
      )}
      {pending && <small className="vps-inventory-time">Проверяем назначения…</small>}
      {!pending && !failures.length && !site && !collector && !monitor && (
        <small className="vps-inventory-time">В настройках зоны нет назначений для этой VPS.</small>
      )}
      <ul className="vps-workload-list">
        {site && (
          <li>
            <Server size={16} aria-hidden="true" />
            <span>
              <strong>{siteLabel(site)} площадка</strong>
              {deployed?.grafanaUrl && (
                <small>Grafana, Prometheus, Loki, Tempo, Mimir{deployed.otlpUrl && ', OTLP'}</small>
              )}
            </span>
            {deployed ? (
              <Status value={deployed.status === 'succeeded' ? 'deployed' : deployed.status} />
            ) : (
              deployments.data && !deployments.error && <Status value="pending" />
            )}
          </li>
        )}
        {monitor && (
          <li>
            <Bell size={16} aria-hidden="true" />
            <span>
              <strong>Мониторинг платформы</strong>
              <small>Prometheus, Alertmanager, Blackbox Exporter</small>
            </span>
            <Label theme={monitor.enabled ? 'success' : 'normal'}>
              {monitor.enabled ? 'Включён' : 'Отключён'}
            </Label>
          </li>
        )}
        {site && embedded && (
          <li>
            <Radio size={16} aria-hidden="true" />
            <span>
              <strong>Сборщик площадки</strong>
              <small>OpenTelemetry Collector</small>
            </span>
            {deployed?.otlpUrl ? (
              <Label theme="normal">В составе площадки</Label>
            ) : (
              <span className="secondary">Установка не подтверждена</span>
            )}
          </li>
        )}
        {collector && (
          <li>
            <Radio size={16} aria-hidden="true" />
            <span>
              <strong>Самостоятельный сборщик VPS</strong>
              {collector.collectionTransport && (
                <small>
                  {collector.collectionTransport === 'icmp' ? 'ICMP' : 'WireGuard'}
                  {collector.collectionTransport === 'icmp' &&
                    collector.lastSampleAt &&
                    ' · Последняя точка ' + date(collector.lastSampleAt)}
                </small>
              )}
            </span>
            {relayFailed ? (
              <Label theme="warning">Ошибка передачи</Label>
            ) : collector.status === 'succeeded' ? (
              <Label theme={collector.enabled ? 'success' : 'normal'}>
                {collector.enabled ? 'Включён' : 'Отключён'}
              </Label>
            ) : (
              <Status value={collector.status} />
            )}
          </li>
        )}
      </ul>
    </section>
  )
}
