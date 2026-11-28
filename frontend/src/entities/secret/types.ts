export interface Binding {
  projectId: string
  applicationId?: string | null
  environmentId?: string | null
  serviceId?: string | null
  runtime?: boolean
}
export interface ManagedSecret {
  id: string
  name: string
  description: string
  bindings: Binding[]
  currentVersion: number
  status: 'active' | 'archived'
  revision: number
  createdAt: string
  updatedAt: string
  createdBy: string
}
export interface SecretVersion {
  version: number
  keyId: string
  createdAt: string
  createdBy: string
}
export interface SecretAudit {
  id: string
  secretId: string
  actorId: string
  action: string
  version: number
  createdAt: string
}
export const secretPath = (id: string) => '/secrets/' + encodeURIComponent(id)
