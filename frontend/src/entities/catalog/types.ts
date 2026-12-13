export interface CatalogRecord {
  id: string
  name: string
  createdAt: string
  updatedAt: string
  revision: number
}
export interface Project extends CatalogRecord {
  slug: string
  description: string
  labels: Record<string, string>
}
export interface Application extends Project {
  projectId: string
  repositoryId: string
}
export interface Repository {
  id: string
  provider: string
  url: string
  ref: string | null
  revision: number
  lastCommit: string | null
  lastSyncedAt: string | null
  lastCheckedAt: string | null
  syncStatus: 'never' | 'queued' | 'running' | 'succeeded' | 'failed'
  syncError: string | null
  warnings: string[]
}
export interface Environment extends CatalogRecord {
  applicationId: string
  kind: 'prod' | 'test'
}
export interface Service extends CatalogRecord {
  applicationId: string
  key: string
  description: string
  source: 'manifest' | 'manual'
  discoveryStatus: 'present' | 'missing'
  canDelete?: boolean
  definition: Record<string, unknown>
  sourcePath: string | null
  manifestPath: string | null
  labels: Record<string, string>
}
export interface SyncJob {
  id: string
  repositoryId: string
  status: 'queued' | 'running' | 'succeeded' | 'failed' | 'superseded'
  force: boolean
  requestedAt: string
  finishedAt: string | null
  commit: string | null
  changed: boolean
  error: string | null
  warnings: string[]
}
export const catalogPath = (kind: string, id: string) => '/' + kind + '/' + encodeURIComponent(id)
