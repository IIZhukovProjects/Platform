import { ButtonLink } from '../../shared/ui/controls'
import { projectMonitorRights, visibleProjectMonitoring } from '../../entities/observability/access'
import { Activity, ArrowRight, Bell, ChevronRight, Layers, TriangleAlert } from 'lucide-react'
import { useUnit } from 'effector-react'
import { Link } from 'react-router-dom'
import type { Project } from '../../entities/catalog/types'
import {
  hasEvaluationIssue,
  isFiring,
  projectObservabilityPath,
  recentActiveAlerts,
  type AlertSummary,
  type ProjectMonitoringSummary,
} from '../../entities/observability/types'
import { $session, allows } from '../../entities/session/model'
import { useResource } from '../../shared/api/model'
import { Busy, Empty, ErrorNotice, Panel } from '../../shared/ui'
import { useZoneRead, useZoneRights } from './Shared'
import './monitor.css'

type ProjectLabel = Pick<Project, 'id' | 'name'>

export function AlertHighlights({
  alerts,
  issues,
  loading,
  error,
  retry,
}: {
  alerts: {
    rule: Pick<AlertSummary, 'id' | 'name' | 'severity'> & { value?: number | null }
    project: ProjectLabel
    href?: string
    external?: boolean
  }[]
  issues: { project: ProjectLabel; count: number; href: string }[]
  loading: boolean
  error?: unknown
  retry?: () => void
}) {
  return (
    <Panel
      title="Сработавшие алерты"
      className="obs-alert-highlights"
      action={
        loading &&
        alerts.length > 0 && (
          <span className="secondary" role="status">
            Обновляем…
          </span>
        )
      }
    >
      {Boolean(error) && retry && (
        <ErrorNotice error={error} retry={retry} stale={alerts.length > 0} />
      )}
      {alerts.length > 0 ? (
        <ul className="obs-attention-list">
          {alerts.map(({ project, rule, href, external }) => {
            const warning = rule.severity === 'warning'
            const contents = (
              <>
                <Bell size={16} aria-hidden="true" />
                <span>
                  <strong>{rule.name}</strong>
                  <small>{project.name}</small>
                </span>
                {rule.value != null && <code>{rule.value}</code>}
                <span className={warning ? 'obs-alert-unavailable' : 'obs-firing'}>
                  {warning ? 'Предупреждение' : rule.severity ? 'Тревога' : 'Сработал'}
                </span>
                {href && <ChevronRight size={14} aria-hidden="true" />}
              </>
            )
            return (
              <li key={project.id + ':' + rule.id}>
                {!href ? (
                  <div className="obs-attention-row">{contents}</div>
                ) : external ? (
                  <a href={href} target="_blank" rel="noreferrer">
                    {contents}
                  </a>
                ) : (
                  <Link to={href}>{contents}</Link>
                )}
              </li>
            )
          })}
        </ul>
      ) : loading ? (
        <Busy />
      ) : !error && !issues.length ? (
        <Empty>Нет сработавших алертов.</Empty>
      ) : null}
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
  const query = useResource<ProjectMonitoringSummary[]>('/observability/projects', 30000)
  const rows = visibleProjectMonitoring(session, query.data ?? []).map((item) => ({
    project: { id: item.projectId, name: item.projectName },
    root: projectObservabilityPath(item.projectId),
    access: projectMonitorRights(session, item.projectId),
    assignment: item.assignment,
    rules: item.alerts,
    ruleError: query.error,
    zoneError: item.assignment && query.error,
  }))
  const alerts = recentActiveAlerts(
    rows.flatMap(({ project, rules }) => rules.map((rule) => ({ ...rule, projectId: project.id }))),
  ).flatMap((rule) => {
    const row = rows.find(({ project }) => project.id === rule.projectId)
    return row
      ? [
          {
            project: row.project,
            rule,
            href: row.root + '/alerts#alert-' + encodeURIComponent(rule.id),
          },
        ]
      : []
  })
  const issues = rows.flatMap(({ project, root, rules }) => {
    const count = (rules ?? []).filter(hasEvaluationIssue).length
    return count ? [{ project, count, href: root + '/alerts' }] : []
  })
  return (
    <div className="obs-monitor">
      <div className="obs-monitor-heading">
        <h1>Наблюдаемость</h1>
        {(zoneRead || manageChannels) && (
          <ButtonLink iconOnly className="btn" to="/observability/zones">
            <Layers size={16} aria-hidden="true" />
            {manageZones ? 'Настройка зон' : zoneRead ? 'Зоны' : 'Настройки уведомлений'}
          </ButtonLink>
        )}
      </div>
      <ErrorNotice error={query.error} retry={query.reload} stale={!!query.data} />
      {(alerts.length > 0 || issues.length > 0) && (
        <AlertHighlights
          alerts={alerts}
          issues={issues}
          loading={query.loading}
          error={query.error}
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
                </li>
              )
            })}
          </ul>
        ) : query.loading ? (
          <Busy />
        ) : (
          !query.error && <Empty>Нет доступных проектов для мониторинга.</Empty>
        )}
      </Panel>
    </div>
  )
}
