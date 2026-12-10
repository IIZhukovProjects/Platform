import { ButtonLink, ControlInput, ControlSelect } from '../../shared/ui/controls'
import { projectMonitorRights } from '../../entities/observability/access'
import { useState } from 'react'
import { Activity, ArrowRight, Bell, ChevronRight, FileText, Layers, Route } from 'lucide-react'
import { Link, useParams, useSearchParams } from 'react-router-dom'
import { useUnit } from 'effector-react'
import { catalogPath, type Project } from '../../entities/catalog/types'
import {
  hasEvaluationIssue,
  isFiring,
  projectObservabilityPath,
  projectZonePath,
  type AlertRule,
  type ProjectZoneAssignment,
  type Zone,
} from '../../entities/observability/types'
import { $session, allows } from '../../entities/session/model'
import { useResource } from '../../shared/api/model'
import { Busy, Empty, ErrorNotice, Field, Panel, Submit, useCommand } from '../../shared/ui'
import { ProjectAlerts } from './Alerts'
import { AlertHighlights } from './Overview'
import { GrafanaLink, useZoneRead, useZoneRights } from './Shared'
import { Telemetry } from './Telemetry'
import { MetricWidgets } from './Widgets'
import './monitor.css'

const sections = [
  { id: 'metrics', label: 'Метрики', hint: 'Графики и PromQL', Icon: Activity },
  { id: 'logs', label: 'Логи', hint: 'Запросы LogQL', Icon: FileText },
  { id: 'traces', label: 'Трассировки', hint: 'Поиск по Trace ID', Icon: Route },
  { id: 'alerts', label: 'Алерты', hint: 'Правила и подписка', Icon: Bell },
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
  const [search] = useSearchParams()
  const traceId = search.get('traceId')?.trim().toLowerCase()
  const project = useResource<Project>(
    allows(session, 'project.read', [projectId]) ? catalogPath('projects', projectId) : null,
  )
  const assignment = useResource<ProjectZoneAssignment>(
    access.read ? projectZonePath(projectId) : null,
  )
  const rules = useResource<AlertRule[]>(
    !section && access.readAlerts ? root + '/alerts' : null,
    10000,
  )
  const title = project.data?.name ?? projectId
  const selected = sections.find((entry) => entry.id === section)
  const canWidgets = allows(session, 'observability.widgets.manage', [projectId])
  const unassigned = access.read && assignment.data?.zoneId === null
  const hasZone = Boolean(assignment.data?.zoneId)
  const showAlerts = section === 'alerts' && access.readAlerts && !unassigned
  const showTelemetry =
    access.read && hasZone && (section === 'metrics' || section === 'logs' || section === 'traces')
  const unavailable = section && !selected && section !== 'zone'
  const projectLabel = { id: projectId, name: title }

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
              {assignment.data.zoneName ?? (hasZone ? 'Зона назначена' : 'Зона не назначена')}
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
      {!section && (
        <>
          <ErrorNotice error={rules.error} retry={rules.reload} />
          <AlertHighlights
            alerts={(rules.data ?? []).filter(isFiring).map((rule) => ({
              rule,
              project: projectLabel,
              href: root + '/alerts#alert-' + rule.id,
            }))}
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
            loading={rules.loading && !rules.data}
            unavailable={Boolean(rules.error)}
          />
          <nav className="obs-monitor-links" aria-label="Разделы наблюдаемости проекта">
            {sections
              .filter((entry) => (entry.id === 'alerts' ? access.readAlerts : access.read))
              .map(({ id, label, hint, Icon }) => (
                <Link key={id} to={root + '/' + id}>
                  <Icon size={19} aria-hidden="true" />
                  <span>
                    <strong>{label}</strong>
                    <small>{hint}</small>
                  </span>
                  <ArrowRight size={15} aria-hidden="true" />
                </Link>
              ))}
          </nav>
          {hasZone && <MetricWidgets root={root + '/widgets'} manage={false} />}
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
          root={root + '/alerts'}
          manage={access.manageAlerts}
          receive={access.receiveAlerts}
        />
      )}
      {showTelemetry && (
        <>
          {section === 'metrics' && (
            <MetricWidgets key={projectId} root={root + '/widgets'} manage={canWidgets} />
          )}
          <Telemetry
            key={section + ':' + (traceId ?? '')}
            root={root}
            kind={section}
            traceId={traceId}
          />
        </>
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
