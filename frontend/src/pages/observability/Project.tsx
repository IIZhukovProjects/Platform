import { ButtonLink, ControlInput, ControlSelect } from '../../shared/ui/controls'
import { projectMonitorRights } from '../../entities/observability/access'
import { useState } from 'react'
import { Activity, ArrowRight, Bell, ChevronRight, FileText, Layers, Route } from 'lucide-react'
import { Link, useParams } from 'react-router-dom'
import { useUnit } from 'effector-react'
import { catalogPath, type Project } from '../../entities/catalog/types'
import {
  hasEvaluationIssue,
  recentActiveAlerts,
  projectObservabilityPath,
  projectZonePath,
  type AlertRule,
  type NativeActiveAlert,
  type ProjectZoneAssignment,
  type Zone,
} from '../../entities/observability/types'
import { $session, allows } from '../../entities/session/model'
import { useResource } from '../../shared/api/model'
import { Busy, Empty, ErrorNotice, Field, Panel, Submit, useCommand } from '../../shared/ui'
import { ProjectAlerts } from './Alerts'
import { AlertHighlights } from './Overview'
import { GrafanaLink, useZoneRead, useZoneRights } from './Shared'
import {
  grafanaAlerts,
  grafanaExploreLink,
  grafanaRuleUrl,
  missingGrafanaRoute,
  type GrafanaLinks,
} from '../../entities/observability/grafana'
import './monitor.css'

const sections = [
  { id: 'metrics', label: 'Метрики', hint: 'Grafana Explore', Icon: Activity },
  { id: 'logs', label: 'Логи', hint: 'Grafana Explore', Icon: FileText },
  { id: 'traces', label: 'Трассировки', hint: 'Grafana Explore', Icon: Route },
  { id: 'alerts', label: 'Алерты', hint: 'Правила в Grafana', Icon: Bell },
] as const

export function ProjectMonitorPage() {
  const { projectId = '', section } = useParams()
  return <ProjectMonitor key={projectId} projectId={projectId} section={section} />
}

function ProjectMonitor({ projectId, section }: { projectId: string; section?: string }) {
  const session = useUnit($session)
  const access = projectMonitorRights(session, projectId)
  const zoneRead = useZoneRead()
  const root = projectObservabilityPath(projectId)
  const project = useResource<Project>(
    allows(session, 'project.read', [projectId]) ? catalogPath('projects', projectId) : null,
  )
  const assignment = useResource<ProjectZoneAssignment>(
    access.read ? projectZonePath(projectId) : null,
  )
  const assigned = Boolean(assignment.data?.zoneId)
  const links = useResource<GrafanaLinks>(access.read && assigned ? root + '/grafana-links' : null)
  const nativeAlerts = useResource<NativeActiveAlert[]>(
    !section && access.read && assigned ? root + '/active-alerts' : null,
    15000,
  )
  const useLegacyRules =
    !access.read ||
    (!nativeAlerts.data &&
      !links.data &&
      missingGrafanaRoute(nativeAlerts.error) &&
      missingGrafanaRoute(links.error))
  const rules = useResource<AlertRule[]>(
    !section && access.readAlerts && useLegacyRules ? root + '/alerts' : null,
    15000,
  )
  const title = project.data?.name ?? projectId
  const selected = sections.find((entry) => entry.id === section)
  const unassigned = access.read && assignment.data?.zoneId === null
  const showAlerts = section === 'alerts' && access.readAlerts && !unassigned
  const getGrafanaLink = (id: (typeof sections)[number]['id']) =>
    id === 'alerts' ? grafanaAlerts(links.data) : grafanaExploreLink(root, links.data, id)
  const telemetryLink = selected && selected.id !== 'alerts' ? getGrafanaLink(selected.id) : null
  const unavailable = section && !selected && section !== 'zone'
  const projectLabel = { id: projectId, name: title }
  const displayedAlerts = nativeAlerts.data
    ? nativeAlerts.data
        .filter((rule) => rule.state === 'firing' && rule.severity !== 'info')
        .sort(
          (left, right) =>
            Date.parse(right.firedAt ?? right.observedAt) -
            Date.parse(left.firedAt ?? left.observedAt),
        )
        .slice(0, 5)
        .map((rule) => ({
          rule,
          project: projectLabel,
          href: grafanaRuleUrl(rule.grafanaUrl, assignment.data?.grafanaPublicUrl),
          external: true,
        }))
    : recentActiveAlerts(rules.data ?? []).map((rule) => {
        const external = grafanaRuleUrl(rule.grafanaUrl, assignment.data?.grafanaPublicUrl)
        return {
          rule,
          project: projectLabel,
          href: external ?? root + '/alerts#alert-' + encodeURIComponent(rule.id),
          external: Boolean(external),
        }
      })
  const alertSource = useLegacyRules ? rules : nativeAlerts
  const awaitingZone = access.read && !assignment.data && !assignment.error

  if (!access.readAlerts)
    return (
      <Panel>
        <Empty>Нет доступа к наблюдаемости проекта.</Empty>
      </Panel>
    )

  return (
    <div className="obs-monitor">
      <nav className="obs-monitor-crumbs" aria-label="Путь к наблюдаемости проекта">
        <Link to="/observability">Наблюдаемость</Link>
        <ChevronRight size={13} aria-hidden="true" />
        {section ? (
          <>
            <Link to={root}>{title}</Link>
            <ChevronRight size={13} aria-hidden="true" />
            <span aria-current="page">
              {selected?.label ?? (section === 'zone' ? 'Зона' : 'Раздел')}
            </span>
          </>
        ) : (
          <span aria-current="page">{title}</span>
        )}
      </nav>
      <div className="obs-monitor-heading">
        <div>
          <h1>
            {section
              ? (selected?.label ?? (section === 'zone' ? 'Зона наблюдаемости' : 'Наблюдаемость'))
              : title}
          </h1>
          {!section && assignment.data && (
            <Link className="text-link obs-zone-label" to={root + '/zone'}>
              <Layers size={14} aria-hidden="true" />
              {assignment.data.zoneName ?? (assigned ? 'Зона назначена' : 'Зона не назначена')}
            </Link>
          )}
        </div>
        <div className="row-actions">
          <GrafanaLink url={assignment.data?.grafanaPublicUrl} />
          {allows(session, 'project.read', [projectId]) && (
            <ButtonLink className="btn" to={catalogPath('projects', projectId)}>
              К проекту
            </ButtonLink>
          )}
        </div>
      </div>
      <ErrorNotice error={project.error} retry={project.reload} />
      <ErrorNotice error={assignment.error} retry={assignment.reload} />
      <ErrorNotice
        error={missingGrafanaRoute(links.error) ? undefined : links.error}
        retry={links.reload}
      />
      {!section && (
        <>
          {(!access.read || awaitingZone || assigned) && (
            <AlertHighlights
              alerts={displayedAlerts}
              issues={
                (rules.data ?? []).some(hasEvaluationIssue)
                  ? [
                      {
                        project: projectLabel,
                        count: rules.data!.filter(hasEvaluationIssue).length,
                        href: root + '/alerts',
                      },
                    ]
                  : []
              }
              loading={awaitingZone || (alertSource.loading && !alertSource.data)}
              error={alertSource.error}
              retry={alertSource.reload}
            />
          )}
          <nav className="obs-monitor-links" aria-label="Разделы наблюдаемости проекта">
            {sections.map(({ id, label, hint, Icon }) => {
              const href = getGrafanaLink(id)
              if (!href || !(id === 'alerts' ? access.readAlerts : access.read)) return null
              return (
                <a key={id} href={href} target="_blank" rel="noreferrer">
                  <Icon size={19} aria-hidden="true" />
                  <span>
                    <strong>{label}</strong>
                    <small>{hint}</small>
                  </span>
                  <ArrowRight size={15} aria-hidden="true" />
                </a>
              )
            })}
          </nav>
          {unassigned && (
            <Panel>
              <Empty>Назначьте зону, чтобы открыть телеметрию проекта.</Empty>
            </Panel>
          )}
        </>
      )}
      {showAlerts && (
        <ProjectAlerts
          key={projectId}
          projectId={projectId}
          root={root + '/alerts'}
          manage={access.manageAlerts}
          receive={access.receiveAlerts}
        />
      )}
      {selected && selected.id !== 'alerts' && access.read && assigned && (
        <Panel>
          {links.loading && !links.data ? (
            <Busy />
          ) : telemetryLink ? (
            <p className="padded">
              <a className="text-link" href={telemetryLink} target="_blank" rel="noreferrer">
                Открыть в Grafana Explore <ArrowRight size={14} aria-hidden="true" />
              </a>
            </p>
          ) : (
            <Empty>Grafana для этой зоны недоступна.</Empty>
          )}
        </Panel>
      )}
      {section === 'zone' && access.read && (
        <ZoneAssignment
          projectId={projectId}
          assignment={assignment.data}
          loading={assignment.loading && !assignment.error}
          zoneRead={zoneRead}
        />
      )}
      {(unavailable || (section && section !== 'alerts' && !access.read)) && (
        <Panel>
          <Empty>Раздел недоступен.</Empty>
        </Panel>
      )}
      {selected && access.read && unassigned && (
        <Panel>
          <Empty>
            <Link className="text-link" to={root + '/zone'}>
              Назначить зону
            </Link>
            , чтобы открыть этот раздел.
          </Empty>
        </Panel>
      )}
      {selected &&
        access.read &&
        assignment.loading &&
        !assignment.data &&
        section !== 'alerts' && <Busy />}
    </div>
  )
}

function ZoneAssignment({
  projectId,
  assignment,
  loading,
  zoneRead,
}: {
  projectId: string
  assignment?: ProjectZoneAssignment
  loading: boolean
  zoneRead: boolean
}) {
  const manage = useZoneRights()
  const zones = useResource<Zone[]>(
    manage && assignment?.zoneId === null ? '/observability/zones' : null,
  )
  const command = useCommand()
  const [zoneId, setZoneId] = useState('')
  return (
    <Panel title="Зона проекта">
      {loading && !assignment ? (
        <Busy />
      ) : (
        assignment && (
          <div className="form">
            {assignment.zoneId ? (
              zoneRead ? (
                <Link
                  className="text-link"
                  to={'/observability/' + encodeURIComponent(assignment.zoneId)}
                >
                  {assignment.zoneName ?? 'Открыть зону'} <ArrowRight size={14} />
                </Link>
              ) : (
                <p>{assignment.zoneName ?? 'Зона назначена'}</p>
              )
            ) : (
              <p>Зона не назначена</p>
            )}
            {manage && !assignment.zoneId && (
              <form
                className="form obs-inline-form"
                onSubmit={(event) => {
                  event.preventDefault()
                  void command.run(projectZonePath(projectId), { method: 'PUT', body: { zoneId } })
                }}
              >
                <Field label="Зона">
                  <ControlSelect
                    required
                    value={zoneId}
                    onChange={(event) => setZoneId(event.target.value)}
                  >
                    <option value="">Выберите зону</option>
                    {zones.data?.map((zone) => (
                      <option key={zone.id} value={zone.id}>
                        {zone.name}
                      </option>
                    ))}
                  </ControlSelect>
                </Field>
                <p className="form-hint">
                  Проект закрепляется за одной зоной. Сменить назначенную зону нельзя.
                </p>
                <ControlInput required type="checkbox" className="check-field">
                  Подтверждаю назначение зоны проекту
                </ControlInput>
                <ErrorNotice error={zones.error} retry={zones.reload} />
                <ErrorNotice error={command.error} />
                <Submit busy={command.busy}>Назначить зону</Submit>
              </form>
            )}
          </div>
        )
      )}
    </Panel>
  )
}
