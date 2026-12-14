import { EditorDialog } from '../../shared/ui/EditorDialog'
import { PageBreadcrumb } from '../../shared/ui/PageBreadcrumb'
import { ButtonLink, ControlButton, ControlInput, ControlSelect } from '../../shared/ui/controls'
import { $session, allows } from '../../entities/session/model'
import { useUnit } from 'effector-react'
import { useState, type ReactNode } from 'react'
import { Link, useNavigate, useParams } from 'react-router-dom'
import { Archive, Plus, ChevronRight, Radio } from 'lucide-react'
import type {
  Zone,
  IngestionMode,
  Placement,
  Deployment,
  Collector,
  BackupSchedule,
  Site,
} from '../../entities/observability/types'
import { zonePath, siteLabel } from '../../entities/observability/types'
import { type Vps, type Envelope, values } from '../../shared/api/types'
import { useResource } from '../../shared/api/model'
import {
  Heading,
  Panel,
  Table,
  Status,
  Busy,
  Empty,
  ErrorNotice,
  Field,
  Submit,
  date,
  KV,
  formData,
  useCommand,
} from '../../shared/ui'
import { useZoneRights, useZoneRead, GrafanaLink, PlacementFields, OperationState } from './Shared'
import { IngestionModeField, ZoneConfiguration } from './ZoneConfiguration'
import { ZoneBackups } from './ZoneBackups'
import { AlertTelegramChannel } from './Alerts'
import './monitor.css'
export function ZonesPage() {
  const session = useUnit($session)
  const manageAlerts = allows(session, 'observability.alerts.channels.manage', [])
  const manage = useZoneRights(),
    read = useZoneRead(),
    zones = useResource<Zone[]>(read ? '/observability/zones' : null, 15000),
    navigate = useNavigate()
  const [creating, setCreating] = useState(false)
  if (!read)
    return manageAlerts ? (
      <>
        <Link className="text-link" to="/observability">
          К обзору
        </Link>
        <AlertTelegramChannel />
      </>
    ) : (
      <Empty>Наблюдаемость доступна во вкладке проекта.</Empty>
    )
  return (
    <>
      <PageBreadcrumb
        items={[
          { label: 'Наблюдаемость', to: '/observability' },
          { label: 'Зоны', to: '/observability/zones' },
        ]}
      />
      <Heading
        title="Зоны наблюдаемости"
        actions={
          <>
            <ButtonLink className="btn" to="/observability">
              К обзору
            </ButtonLink>
            {manage && (
              <ControlButton
                className="btn primary desktop-control"
                onClick={() => setCreating(true)}
                iconOnly
              >
                <Plus />
                Создать зону
              </ControlButton>
            )}
          </>
        }
      />
      <ErrorNotice error={zones.error} retry={zones.reload} />
      <Panel title="Зоны">
        {!zones.data && zones.loading ? (
          <Busy />
        ) : (
          <Table
            heads={['Зона', 'Статус']}
            rows={(zones.data ?? []).map((z) => [
              <Link className="text-link" to={'/observability/' + encodeURIComponent(z.id)}>
                {z.name}
              </Link>,
              <Status value={z.status} />,
            ])}
          />
        )}
      </Panel>
      {manageAlerts && <AlertTelegramChannel />}
      {manage && creating && (
        <CreateZone
          onClose={() => setCreating(false)}
          onSaved={(z) => navigate('/observability/' + encodeURIComponent(z.id))}
        />
      )}
    </>
  )
}
function CreateZone({ onClose, onSaved }: { onClose: () => void; onSaved: (z: Zone) => void }) {
  const [primary, setPrimary] = useState<Placement>({
      vpsId: '',
      failureDomain: '',
    }),
    [recovery, setRecovery] = useState<Placement>({
      vpsId: '',
      failureDomain: '',
    }),
    [hasRecovery, setHasRecovery] = useState(false),
    [ingestionMode, setIngestionMode] = useState<IngestionMode>('two-receipt'),
    cmd = useCommand()
  const conflict =
    hasRecovery &&
    (primary.vpsId === recovery.vpsId || primary.failureDomain === recovery.failureDomain)
  return (
    <EditorDialog title="Новая зона" close={onClose} busy={cmd.busy}>
      <form
        className="form"
        onSubmit={async (e) => {
          const d = formData(e)
          if (conflict) return
          const result = await cmd.run('/observability/zones', {
            method: 'POST',
            body: {
              name: d.name,
              primary,
              recovery: hasRecovery ? recovery : null,
              ingestionMode,
            },
          })
          if (result) onSaved(result)
        }}
      >
        <Field label="Название">
          <ControlInput name="name" required maxLength={120} />
        </Field>
        <PlacementFields label="Основная площадка" value={primary} onChange={setPrimary} />
        <ControlInput
          type="checkbox"
          checked={hasRecovery}
          onChange={(e) => setHasRecovery(e.target.checked)}
          className="check-field"
        >
          Добавить резервную площадку
        </ControlInput>
        {hasRecovery && (
          <PlacementFields
            label="Резервная площадка"
            value={recovery}
            onChange={setRecovery}
            excluded={[primary.vpsId]}
          />
        )}
        <IngestionModeField value={ingestionMode} onChange={setIngestionMode} />
        {conflict && (
          <p role="alert" className="text-red">
            Выберите разные VPS и домены отказа.
          </p>
        )}
        <ErrorNotice error={cmd.error} />
        <ControlButton className="btn primary" disabled={cmd.busy || conflict} type="submit">
          Создать и установить
        </ControlButton>
      </form>
    </EditorDialog>
  )
}
export function ZonePage() {
  const { zoneId = '', tab = '' } = useParams()
  return <ZoneCard key={zoneId + '/' + tab} id={zoneId} tab={tab} />
}
const zoneSections: Record<string, string> = {
  collectors: 'Сборщики',
  backups: 'Бэкапы и восстановление',
}
const installationIssues = ['failed', 'needs_attention', 'cancelled', 'outcome-unknown']
const retryableInstallation = ['failed', 'needs_attention', 'cancelled']

function ZoneCard({ id, tab }: { id: string; tab: string }) {
  const manage = useZoneRights()
  const read = useZoneRead()
  const zones = useResource<Zone[]>(read ? '/observability/zones' : null, 15000)
  const zone = zones.data?.find((z) => z.id === id)
  const deployments = useResource<Deployment[]>(zone ? zonePath(id) + '/deployments' : null, 15000)
  if (!read)
    return (
      <Panel>
        <Empty>Нет доступа к зоне наблюдаемости.</Empty>
      </Panel>
    )
  if (!zone)
    return (
      <>
        <ErrorNotice error={zones.error} retry={zones.reload} />
        {zones.loading ? <Busy /> : !zones.error && <Empty>Зона не найдена.</Empty>}
      </>
    )
  const root = '/observability/' + encodeURIComponent(id)
  return (
    <div className="obs-zone">
      <PageBreadcrumb
        items={[
          { label: 'Наблюдаемость', to: '/observability' },
          { label: 'Зоны', to: '/observability/zones' },
          { label: zone.name, to: root },
          ...(tab ? [{ label: zoneSections[tab] ?? 'Раздел', to: root + '/' + tab }] : []),
        ]}
      />
      <Heading
        title={tab ? (zoneSections[tab] ?? 'Раздел не найден') : zone.name}
        actions={
          !tab && (
            <>
              <Status value={zone.status} />
              <GrafanaLink url={zone.grafanaPublicUrl} />
            </>
          )
        }
      />
      <ErrorNotice error={zones.error} retry={zones.reload} />
      <ErrorNotice error={deployments.error} retry={deployments.reload} />
      {!tab && (
        <ZoneOverview
          zone={zone}
          root={root}
          deployments={deployments}
          manage={manage}
          reload={zones.reload}
        />
      )}
      {tab === 'collectors' && (
        <Collectors zone={zone} deployments={deployments.data ?? []} manage={manage} />
      )}
      {tab === 'backups' && (
        <ZoneBackups zone={zone} deployments={deployments.data ?? []} manage={manage} />
      )}
    </div>
  )
}

function useZoneHosts() {
  const session = useUnit($session)
  return useResource<Envelope<Vps>>(allows(session, 'vps.read') ? '/vps' : null)
}

function ZoneOverview({
  zone,
  root,
  deployments,
  manage,
  reload,
}: {
  zone: Zone
  reload: () => unknown
  root: string
  deployments: ReturnType<typeof useResource<Deployment[]>>
  manage: boolean
}) {
  const path = zonePath(zone.id)
  const collectors = useResource<Collector[]>(path + '/collectors', 15000)
  const schedule = useResource<BackupSchedule | null>(path + '/journal-backup-schedule', 30000)
  const hosts = values(useZoneHosts().data, 'vps')
  const install = useCommand()
  const placements: { site: Site; placement: Placement }[] = [
    { site: 'primary', placement: zone.primary },
  ]
  if (zone.recovery) placements.push({ site: 'recovery', placement: zone.recovery })
  const failed = collectors.data?.filter((c) => installationIssues.includes(c.status)).length ?? 0
  const backup = schedule.data
  return (
    <>
      <ZoneConfiguration zone={zone} manage={manage} reload={reload} />
      <Panel title="Площадки">
        {!deployments.data ? (
          deployments.loading && <Busy />
        ) : (
          <ul className="obs-zone-sites">
            {placements.map(({ site, placement }) => (
              <SiteRow
                key={site}
                site={site}
                zoneId={zone.id}
                placement={placement}
                deployment={deployments.data?.find(
                  (d) => d.site === site && d.vpsId === placement.vpsId,
                )}
                hostName={
                  hosts.find((host) => host.id === placement.vpsId)?.name ?? placement.vpsId
                }
                manage={manage}
              />
            ))}
          </ul>
        )}
        {manage && deployments.data?.length === 0 && (
          <div className="obs-zone-install">
            <ControlButton
              className="btn desktop-control"
              disabled={install.busy}
              onClick={() => void install.run(path + '/deployments', { method: 'POST' })}
            >
              Запустить установку
            </ControlButton>
            <ErrorNotice error={install.error} />
          </div>
        )}
      </Panel>
      <Panel title="Обслуживание">
        <ZoneSection
          to={root + '/collectors'}
          icon={<Radio size={17} />}
          title={zoneSections.collectors}
        >
          {collectors.error
            ? 'Статусы VPS-сборщиков недоступны'
            : !collectors.data
              ? 'Загрузка…'
              : collectors.data.length === 0
                ? 'Нет отдельных VPS-сборщиков'
                : `VPS-сборщики: включено ${collectors.data.filter((c) => c.enabled).length} из ${collectors.data.length}`}
          {!collectors.error && failed > 0 && (
            <small className="obs-zone-warning">Требуют внимания: {failed}</small>
          )}
        </ZoneSection>
        <ZoneSection
          to={root + '/backups'}
          icon={<Archive size={17} />}
          title={zoneSections.backups}
          status={
            !schedule.error && backup?.lastSnapshotAt ? (
              <Status value={backup.freshness} />
            ) : undefined
          }
        >
          {schedule.error
            ? 'Расписание журнала недоступно'
            : schedule.data === undefined
              ? 'Загрузка…'
              : backup?.lastSnapshotAt
                ? `Последний автоматический снимок журнала · ${date(backup.lastSnapshotAt)}`
                : 'Автоматических снимков журнала пока нет'}
          {!schedule.error && backup && (
            <small>
              {backup.enabled
                ? backup.nextAttemptAt && `Следующая попытка · ${date(backup.nextAttemptAt)}`
                : 'Автоматические копии отключены'}
            </small>
          )}
          {!schedule.error && backup?.lastSchedulingError && (
            <small className="obs-zone-warning">{backup.lastSchedulingError}</small>
          )}
          {!schedule.error &&
            !backup?.lastSchedulingError &&
            installationIssues.includes(backup?.operationStatus ?? '') && (
              <small className="obs-zone-warning">
                Последняя задача копирования требует внимания
              </small>
            )}
        </ZoneSection>
      </Panel>
    </>
  )
}

function ZoneSection({
  to,
  icon,
  title,
  status,
  children,
}: {
  to: string
  icon: ReactNode
  title: string
  status?: ReactNode
  children: ReactNode
}) {
  return (
    <Link className="obs-zone-section" to={to}>
      <span className="obs-zone-icon" aria-hidden="true">
        {icon}
      </span>
      <span className="obs-zone-summary">
        <strong>{title}</strong>
        <span>{children}</span>
      </span>
      {status}
      <ChevronRight size={15} aria-hidden="true" />
    </Link>
  )
}

function SiteRow({
  site,
  zoneId,
  placement,
  deployment,
  hostName,
  manage,
}: {
  site: Site
  zoneId: string
  placement: Placement
  deployment?: Deployment
  hostName: string
  manage: boolean
}) {
  const cmd = useCommand()
  const failed = deployment && installationIssues.includes(deployment.status)
  return (
    <li className="obs-zone-site">
      <div className="obs-zone-site-row">
        <div className="obs-zone-summary">
          <strong>{hostName}</strong>
          <span>
            {siteLabel(site)} площадка · {placement.failureDomain}
          </span>
        </div>
        <Status value={deployment?.status ?? 'pending'} />
        {manage && deployment && retryableInstallation.includes(deployment.status) && (
          <ControlButton
            className="btn desktop-control"
            disabled={cmd.busy}
            onClick={() =>
              void cmd.run(zonePath(zoneId) + '/deployments/' + site + '/retry', { method: 'POST' })
            }
          >
            Повторить установку
          </ControlButton>
        )}
      </div>
      {deployment && failed && <OperationState id={deployment.operationId} inlineError />}
      {deployment && (
        <details className="obs-zone-site-details">
          <summary>Сведения о площадке</summary>
          {deployment.dnsName && <KV label="Внутренний DNS">{deployment.dnsName}</KV>}
          {!failed && <OperationState id={deployment.operationId} />}
        </details>
      )}
      <ErrorNotice error={cmd.error} />
    </li>
  )
}
function Collectors({
  zone,
  deployments,
  manage,
}: {
  zone: Zone
  deployments: Deployment[]
  manage: boolean
}) {
  const query = useResource<Collector[]>(zonePath(zone.id) + '/collectors', 15000),
    hostsQuery = useZoneHosts(),
    hosts = values(hostsQuery.data, 'vps'),
    cmd = useCommand(),
    [vpsId, setVpsId] = useState('')
  const siteHosts = [zone.primary.vpsId, ...(zone.recovery ? [zone.recovery.vpsId] : [])]
  return (
    <>
      <Panel title="Сборщики площадок">
        <Table
          heads={['Площадка', 'VPS', 'Состояние']}
          rows={deployments.map((d) => [
            siteLabel(d.site),
            hosts.find((h) => h.id === d.vpsId)?.name ?? d.vpsId,
            <Status value={d.status} />,
          ])}
        />
        <p className="form-hint padded">
          Устанавливаются вместе с площадкой. Повтор установки доступен в карточке зоны.
        </p>
      </Panel>
      <Panel title="Самостоятельные VPS-сборщики">
        <ErrorNotice error={query.error} retry={query.reload} />
        {query.loading && !query.data ? (
          <Busy />
        ) : (
          <Table
            heads={['VPS', 'Сбор', 'Статус', ...(manage ? [''] : [])]}
            rowKeys={(query.data ?? []).map((c) => c.vpsId)}
            rows={(query.data ?? []).map((c) => [
              hosts.find((h) => h.id === c.vpsId)?.name ?? c.vpsId,
              c.enabled ? 'Включён' : 'Отключён',
              <>
                <Status value={c.status} />
                <OperationState id={c.operationId} />
              </>,
              ...(manage
                ? [
                    <ControlButton
                      className="btn desktop-control"
                      disabled={cmd.busy || ['queued', 'running'].includes(c.status)}
                      onClick={() =>
                        void cmd.run(
                          zonePath(zone.id) + '/collectors/' + encodeURIComponent(c.vpsId),
                          {
                            method: 'PUT',
                            body: { enabled: !c.enabled, generation: c.generation },
                          },
                        )
                      }
                    >
                      {c.enabled ? 'Отключить' : 'Включить'}
                    </ControlButton>,
                  ]
                : []),
            ])}
          />
        )}
        <ErrorNotice error={cmd.error} retry={query.reload} widget={false} />
        {manage && (
          <form
            className="form desktop-control"
            onSubmit={async (e) => {
              e.preventDefault()
              await cmd.run(zonePath(zone.id) + '/collectors/' + encodeURIComponent(vpsId), {
                method: 'PUT',
                body: { enabled: true, generation: 0 },
              })
            }}
          >
            <Field label="Подключить VPS">
              <ControlSelect required value={vpsId} onChange={(e) => setVpsId(e.target.value)}>
                <option value="">Выберите VPS</option>
                {hosts
                  .filter((v) => v.preparationState === 'ready' && !!v.addresses.privateIpv4)
                  .filter(
                    (v) => !siteHosts.includes(v.id) && !query.data?.some((c) => c.vpsId === v.id),
                  )
                  .map((v) => (
                    <option key={v.id} value={v.id}>
                      {v.name}
                    </option>
                  ))}
              </ControlSelect>
            </Field>
            <ErrorNotice error={hostsQuery.error} retry={hostsQuery.reload} />
            <Submit busy={cmd.busy}>Включить сборщик</Submit>
          </form>
        )}
      </Panel>
    </>
  )
}
