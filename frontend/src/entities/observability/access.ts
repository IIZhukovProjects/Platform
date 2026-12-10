import { allows } from '../session/model'
import type { ProjectMonitoringSummary } from './types'
import type { Bootstrap } from '../../shared/api/types'

export function projectMonitorRights(session: Bootstrap | null, projectId: string) {
  const read = allows(session, 'observability.read', [projectId])
  const manageAlerts = allows(session, 'observability.alerts.manage', [projectId])
  const receiveAlerts = allows(session, 'observability.alerts.receive', [projectId])
  return { read, manageAlerts, receiveAlerts, readAlerts: read || manageAlerts || receiveAlerts }
}

/** Apply freshly refreshed browser rights to an older, still cached batch. */
export function visibleProjectMonitoring(
  session: Bootstrap | null,
  items: ProjectMonitoringSummary[],
) {
  return items.flatMap((item) => {
    const access = projectMonitorRights(session, item.projectId)
    if (!access.readAlerts) return []
    return [
      {
        ...item,
        projectName: allows(session, 'project.read', [item.projectId])
          ? item.projectName
          : item.projectId,
        assignment: access.read ? item.assignment : null,
      },
    ]
  })
}
