import { allows } from '../session/model'
import type { Bootstrap } from '../../shared/api/types'

export function projectMonitorRights(session: Bootstrap | null, projectId: string) {
  const read = allows(session, 'observability.read', [projectId])
  const manageAlerts = allows(session, 'observability.alerts.manage', [projectId])
  const receiveAlerts = allows(session, 'observability.alerts.receive', [projectId])
  return { read, manageAlerts, receiveAlerts, readAlerts: read || manageAlerts || receiveAlerts }
}
