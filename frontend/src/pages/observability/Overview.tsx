import { ButtonLink } from '../../shared/ui/controls'
import { projectMonitorRights } from '../../entities/observability/access'
import { Activity, ArrowRight, Bell, ChevronRight, Layers, TriangleAlert } from 'lucide-react'
import { useUnit } from 'effector-react'
import { Link } from 'react-router-dom'
import type { Project } from '../../entities/catalog/types'
import {
  hasEvaluationIssue,
  isFiring,
  projectObservabilityPath,
  projectZonePath,
  type AlertRule,
  type ProjectZoneAssignment,
} from '../../entities/observability/types'
import { $session, allows } from '../../entities/session/model'
import { $responses, loadFx, useResource } from '../../shared/api/model'
import { Busy, Empty, ErrorNotice, Panel } from '../../shared/ui'
import { useZoneRead, useZoneRights } from './Shared'
import './monitor.css'

type ProjectLabel = Pick<Project, 'id' | 'name'>

function LoadProjectMonitor({ id }: { id: string }) {
  const session = useUnit($session)
  const { read, readAlerts } = projectMonitorRights(session, id)
  useResource<ProjectZoneAssignment>(read ? projectZonePath(id) : null)
  useResource<AlertRule[]>(readAlerts ? projectObservabilityPath(id) + '/alerts' : null, 15000)
  return null
}

export function AlertHighlights({
  alerts,
  issues,
  loading,
  unavailable,
}: {
  alerts: { rule: AlertRule; project: ProjectLabel; href: string }[]
  issues: { project: ProjectLabel; count: number; href: string }[]
  loading: boolean
  unavailable: boolean
}) {
  return (
    <Panel title="Сработавшие алерты" className="obs-alert-highlights">
      {alerts.length > 0 ? (
        <ul className="obs-attention-list">
          {alerts.map(({ project, rule, href }) => (
            <li key={project.id + ':' + rule.id}>
              <Link to={href}>
                <Bell size={16} aria-hidden="true" />
                <span>
                  <strong>{rule.name}</strong>
                  <small>{project.name}</small>
                </span>
                {rule.value != null && <code>{rule.value}</code>}
                <span className="obs-firing">Сработал</span>
                <ChevronRight size={14} aria-hidden="true" />
              </Link>
            </li>
          ))}
        </ul>
      ) : loading ? (
        <Busy />
      ) : unavailable ? (
        <Empty>Не удалось проверить состояние всех алертов.</Empty>
      ) : (
        <Empty>Нет сработавших алертов.</Empty>
      )}
      {issues.length > 0 && (
        <div className="obs-alert-issues">
          <strong>Ошибки проверки или нет данных</strong>
          <ul>
            {issues.map(({ project, count, href }) => (
              <li key={project.id}>
                <Link className="text-link" to={href}>
                  <TriangleAlert size={14} />
                  {project.name} · {count}
                </Link>
              </li>
            ))}
          </ul>
        </div>
      )}
    </Panel>
  )
}

export function ObservabilityOverview() {
  const session = useUnit($session)
  const zoneRead = useZoneRead()
  const manageZones = useZoneRights()
  const manageChannels = allows(session, 'observability.alerts.channels.manage', [])
  const projects = useResource<Project[]>(allows(session, 'project.read') ? '/projects' : null)
  const cache = useUnit($responses)
  const candidates = new Map<string, ProjectLabel>()
  for (const project of projects.data ?? []) candidates.set(project.id, project)
  for (const grant of session?.scopedPermissions ?? []) {
    if (grant.projectId && !candidates.has(grant.projectId))
      candidates.set(grant.projectId, { id: grant.projectId, name: grant.projectId })
  }
  const rows = [...candidates.values()].flatMap((project) => {
    const access = projectMonitorRights(session, project.id)
    if (!access.readAlerts) return []
    const root = projectObservabilityPath(project.id)
    const rulesEntry = cache[root + '/alerts']
    const zoneEntry = cache[projectZonePath(project.id)]
    const assignment = access.read
      ? (zoneEntry?.data as ProjectZoneAssignment | undefined)
      : undefined
    const rules = rulesEntry?.data as AlertRule[] | undefined
    return [
      {
        project,
        root,
        access,
        assignment,
        rules,
        ruleError: rulesEntry?.error,
        zoneError: access.read ? zoneEntry?.error : undefined,
      },
    ]
  })
  const alerts = rows.flatMap(({ project, root, rules }) =>
    (rules ?? [])
      .filter(isFiring)
      .map((rule) => ({ project, rule, href: root + '/alerts#alert-' + rule.id })),
  )
  const issues = rows.flatMap(({ project, root, rules }) => {
    const count = (rules ?? []).filter(hasEvaluationIssue).length
    return count ? [{ project, count, href: root + '/alerts' }] : []
  })
  return (
    <div className="obs-monitor">
      {rows.map(({ project }) => (
        <LoadProjectMonitor key={project.id} id={project.id} />
      ))}
      <div className="obs-monitor-heading">
        <h1>Наблюдаемость</h1>
        {(zoneRead || manageChannels) && (
          <ButtonLink iconOnly className="btn" to="/observability/zones">
            <Layers size={16} aria-hidden="true" />
            {manageZones ? 'Настройка зон' : zoneRead ? 'Зоны' : 'Настройки уведомлений'}
          </ButtonLink>
        )}
      </div>
      <ErrorNotice error={projects.error} retry={projects.reload} />
      {rows.length > 0 && (
        <AlertHighlights
          alerts={alerts}
          issues={issues}
          loading={rows.some(({ rules, ruleError }) => !rules && !ruleError)}
          unavailable={rows.some(({ ruleError }) => Boolean(ruleError))}
        />
      )}
      <Panel title="Проекты" className="obs-projects">
        {rows.length ? (
          <ul className="obs-project-list">
            {rows.map(({ project, root, assignment, access, rules, ruleError, zoneError }) => {
              const firing = rules?.filter(isFiring).length ?? 0
              const issueCount = rules?.filter(hasEvaluationIssue).length ?? 0
              return (
                <li key={project.id}>
                  <Link to={root}>
                    <Activity size={17} aria-hidden="true" />
                    <span>
                      <strong>{project.name}</strong>
                      <small>
                        {zoneError
                          ? 'Зона недоступна'
                          : assignment
                            ? (assignment.zoneName ??
                              (assignment.zoneId ? 'Зона назначена' : 'Зона не назначена'))
                            : access.read
                              ? 'Загрузка зоны…'
                              : 'Доступны алерты'}
                      </small>
                    </span>
                    {ruleError ? (
                      <span className="obs-alert-unavailable">Алерты недоступны</span>
                    ) : firing > 0 ? (
                      <span className="obs-firing">Сработало: {firing}</span>
                    ) : issueCount > 0 ? (
                      <span className="obs-alert-unavailable">Требуют проверки: {issueCount}</span>
                    ) : null}
                    <ArrowRight size={15} aria-hidden="true" />
                  </Link>
                  {(ruleError || zoneError) && (
                    <ErrorNotice
                      error={ruleError || zoneError}
                      retry={() => {
                        if (ruleError) void loadFx(root + '/alerts').catch(() => {})
                        if (zoneError) void loadFx(projectZonePath(project.id)).catch(() => {})
                      }}
                    />
                  )}
                </li>
              )
            })}
          </ul>
        ) : projects.loading ? (
          <Busy />
        ) : (
          !projects.error && <Empty>Нет доступных проектов для мониторинга.</Empty>
        )}
      </Panel>
    </div>
  )
}
