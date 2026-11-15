import type { Binding } from '../secret/types'
interface Entity {
  id: string
  revision: number
  createdAt: string
  updatedAt: string
}
export interface DataCluster extends Entity {
  name: string
  description: string
  kind: 'postgresql' | 's3' | 'kv'
  engine: 'postgresql' | 'garage' | 'valkey' | 's3-compatible'
  management: 'managed' | 'external'
  profile: 'single' | 'replicated' | 'ha'
  phase: string
  bindings: Binding[]
  allowedActions: string[]
}
export interface DataResource extends Entity {
  clusterId: string
  kind: string
  name: string
  status: string
  readConnectionId: string | null
  writeConnectionId: string | null
  publicRead?: boolean
  allowedActions: string[]
}
export interface BackupTarget extends Entity {
  name: string
  kind: 'vps' | 's3'
  vpsId: string | null
  resourceId: string | null
  directory: string
  prefix: string
  status: 'active' | 'archived'
}
export interface BackupPolicy extends Entity {
  clusterId: string
  enabled: boolean
  hour: number
  timezone: string
  keepLast: 2 | 3
  targetIds: string[]
  warnings: string[]
  nextRunAt: string
}
export interface BackupArtifact extends Entity {
  clusterId: string
  sourceJobId: string
  keyRef: string
  status: string
  consistency: 'consistent' | 'best-effort'
  copies: Record<string, string>
  manifest: Record<string, unknown>
  lastRestoreAt: string | null
  verifiedAt: string | null
  expiresAt: string | null
}
export interface DataNode extends Entity {
  clusterId: string
  vpsId: string
  address: string
  zone: string
  port: number
  cpu: number
  memoryBytes: number
  diskBytes: number
  state: string
}
export interface DeploymentPlan extends Entity {
  clusterId: string
  clusterRevision: number
  assignments: DataNode[]
  backupTargetIds: string[]
  warnings: string[]
  specHash: string
  expiresAt: string
  status: string
  restoreBackupId: string | null
}
export interface InfrastructureJob extends Entity {
  clusterId: string
  actorId: string
  action: string
  status: string
  requestedAt: string
  finishedAt: string | null
  error: string | null
  generation: number
}
export const dataPath = (kind: string, id: string) => '/' + kind + '/' + encodeURIComponent(id)
