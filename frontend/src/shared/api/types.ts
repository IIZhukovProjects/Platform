export type Scope = { type: 'platform' | 'project'; projectId?: string | null }
export interface User {
  id: string
  name: string
  login: string | null
  email: string
  status: string
  platformRole: string
  createdAt: string
  lastSeenAt: string | null
  revision: number
  telegram: { id: string; username: string } | null
}
export interface Role {
  id: string
  key: string
  name: string
  description: string
  builtIn: boolean
  permissions: string[]
  scopeTypes: Scope['type'][]
}
export interface Membership {
  id: string
  userId: string
  roleId: string
  scope: Scope
  status: string
  revision: number
}
export interface Permission {
  key: string
  scopeTypes: Scope['type'][]
}
export interface Session {
  id: string
  createdAt: string
  expiresAt: string
  lastSeenAt: string
  revoked: boolean
  current: boolean
}
export interface Bootstrap {
  user: User
  session: { id: string; csrfToken: string; permissions: string[]; expiresAt: string }
  roles: Role[]
  memberships: Membership[]
  scopedPermissions: { scope: string; projectId: string | null; permissions: string[] }[]
  integrations?: { telegramEnabled: boolean; telegramBotName: string }
}
export interface Invitation {
  id: string
  userId: string | null
  email: string | null
  delivery: string
  purpose: string
  expiresAt: string
  consumedAt: string | null
  revoked: boolean
  memberships: { roleId: string; scope: Scope }[]
}
export interface Page {
  hasMore: boolean
  nextCursor: string | null
  total?: number | null
}
export interface Envelope<T> {
  data: { type: string; id: string } | { type: string; id: string }[]
  entities: Record<string, Record<string, T>>
  page?: Page
  meta?: { mock?: boolean; requestId?: string }
  connectToken?: string
}
export interface Vps {
  id: string
  name: string
  availability: string
  preparationState: string
  revision: number
  allowedActions: string[]
  addresses: { publicIpv4: string | null; publicIpv6: string | null; privateIpv4: string | null }
  ssh: {
    host: string
    port: number
    username: string
    hostKeyFingerprint: string | null
    hostKeyState: string
  }
  region: { code?: string; name?: string; countryCode?: string; city?: string } | null
  labels: Record<string, string>
  maintenance: boolean
  schedulingEnabled: boolean
  observation: { freshness: string; observedAt: string | null }
  usage: { cpuRatio: number; memoryUsedBytes: number; diskUsedBytes: number } | null
  capacity: { cpuCores: number; memoryBytes: number; diskBytes: number } | null
  os: { name: string; version: string; architecture: string } | null
  runtime: { dockerVersion?: string; composeVersion?: string } | null
  lastSeenAt: string | null
  runningInstanceCount: number | null
  lastOperationId: string | null
  uptimeSeconds: number | null
}
export interface Operation {
  id: string
  kind: string
  target: { type: string; id: string }
  status: string
  allowedActions: string[]
  queuedAt: string
  finishedAt: string | null
  error: { code: string; message: string } | null
  result: Record<string, unknown>
  progress: { completedSteps: number; totalSteps: number }
  steps: {
    id: string
    key: string
    title?: string
    status: string
    error?: { message: string } | null
  }[]
}
export interface Agent {
  id: string
  revision: number
  status: string
  desiredStatus: string
  version?: string
  desiredVersion?: string
  observedVersion?: string
  desiredGeneration: number
  appliedGeneration: number
  [key: string]: unknown
}
export interface HostSettings {
  packages: { docker: boolean; compose: boolean; nginx: boolean; wireguard: boolean; dns: boolean }
  ingress: { enabled: boolean; [key: string]: unknown }
  terminalEnabled: boolean
}
export interface Configuration {
  vpsId: string
  revision: number
  desiredGeneration: number
  appliedGeneration: number
  desired: {
    id: string
    generation: number
    spec: {
      packages: HostSettings['packages']
      ingress: HostSettings['ingress']
      agent: { terminalEnabled: boolean }
    }
  } | null
  agent: Agent
}
export interface MetricSeries {
  id: string
  metric: string
  unit: string
  points: [string, number | null][]
  [key: string]: unknown
}
export interface Logs {
  data: string
  nextCursor: number
  hasMore?: boolean
  source: string
  truncated?: boolean
  [key: string]: unknown
}
export const values = <T>(response: Envelope<T> | undefined, group: string): T[] => {
  if (!response) return []
  const refs = Array.isArray(response.data) ? response.data : [response.data]
  return refs
    .map((ref) => response.entities[group]?.[ref.id])
    .filter((v): v is T => v !== undefined)
}
export const single = <T>(response: Envelope<T> | undefined, group: string): T | undefined =>
  values(response, group)[0]
