export type Site = 'primary' | 'recovery'
export interface Placement {
  vpsId: string
  failureDomain: string
}
export type IngestionMode = 'two-receipt' | 'available-site'
export interface Zone {
  id: string
  name: string
  primary: Placement
  recovery: Placement | null
  status: string
  createdAt: string
  ingestionMode?: IngestionMode
  revision?: number
  grafanaPublicUrl?: string | null
}
export interface Deployment {
  site: Site
  vpsId: string
  operationId: string
  status: string
  grafanaUrl: string | null
  otlpUrl: string | null
  dnsName: string | null
}
export interface Collector {
  collectionTransport?: 'wireguard' | 'icmp'
  lastSampleAt?: string | null
  relayError?: string | null
  vpsId: string
  zoneId: string
  generation: number
  enabled: boolean
  operationId: string
  status: string
}
export interface Identity {
  id: string
  applicationId: string
  environmentId: string
  serviceId: string
  zoneId: string | null
  revoked: boolean
}
export interface BackupStatus {
  operationId: string
  status: string
  scope: 'journal' | 'history'
  availability: string
  sizeBytes: number | null
  sha256: string | null
}
export interface BackupSchedule {
  enabled: boolean
  site: Site
  target: Placement
  nextAttemptAt: string | null
  operationId: string | null
  operationStatus: string | null
  lastSuccessId: string | null
  lastSnapshotAt: string | null
  ageSeconds: number | null
  freshness: string
  lastSchedulingError: string | null
}
export const zonePath = (id: string) => '/observability/zones/' + encodeURIComponent(id)
export const siteLabel = (site: Site) => (site === 'primary' ? 'Основная' : 'Резервная')

export interface ProjectZoneAssignment {
  projectId: string
  zoneId: string | null
  zoneName?: string
  grafanaPublicUrl?: string | null
}

export interface AlertRule {
  id: string
  revision: number
  name: string
  query: string
  comparison: string
  threshold: number
  forSeconds: number
  intervalSeconds: number
  enabled: boolean
  state: 'normal' | 'pending' | 'firing'
  severity?: 'alarm' | 'warning' | 'critical' | 'info'
  firedAt?: number | null
  grafanaUrl?: string | null
  evaluation: 'waiting' | 'ok' | 'error' | 'no-data'
  evaluatedAt: number | null
  value: number | null
}

export type AlertSummary = Pick<
  AlertRule,
  | 'id'
  | 'name'
  | 'enabled'
  | 'state'
  | 'evaluation'
  | 'evaluatedAt'
  | 'value'
  | 'severity'
  | 'firedAt'
  | 'grafanaUrl'
> & { projectId?: string }
export type NativeActiveAlert = {
  id: string
  name: string
  severity: 'critical' | 'warning' | 'info'
  state: 'pending' | 'firing'
  observedAt: string
  firedAt?: string | null
  grafanaUrl?: string | null
}
export interface ProjectMonitoringSummary {
  projectId: string
  projectName: string
  assignment: { projectId: string; zoneId: string | null; zoneName?: string | null } | null
  alerts: AlertSummary[]
}
export const projectObservabilityPath = (projectId: string) =>
  '/projects/' + encodeURIComponent(projectId) + '/observability'

export const projectZonePath = (projectId: string) =>
  '/projects/' + encodeURIComponent(projectId) + '/observability-zone'

export const isFiring = (rule: Pick<AlertRule, 'enabled' | 'state'>) =>
  rule.enabled && rule.state === 'firing'
export const recentActiveAlerts = (rules: AlertSummary[]) =>
  rules
    .filter((rule) => isFiring(rule) && rule.severity !== 'info')
    .sort(
      (left, right) =>
        (right.firedAt ?? right.evaluatedAt ?? 0) - (left.firedAt ?? left.evaluatedAt ?? 0) ||
        left.id.localeCompare(right.id),
    )
    .slice(0, 5)
export const hasEvaluationIssue = (rule: Pick<AlertRule, 'enabled' | 'evaluation'>) =>
  rule.enabled && (rule.evaluation === 'error' || rule.evaluation === 'no-data')
