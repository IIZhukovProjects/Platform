export type Site = 'primary' | 'recovery'
export interface Placement {
  vpsId: string
  failureDomain: string
}
export interface Zone {
  id: string
  name: string
  primary: Placement
  recovery: Placement | null
  status: string
  createdAt: string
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
  zoneId: string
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
