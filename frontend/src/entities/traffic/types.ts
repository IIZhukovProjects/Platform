export interface ProxyNode {
  vpsId: string
  bindAddress: string
  httpPort?: number
}
export interface Replica {
  id: string
  vpsId: string
  port: number
  weight: number
  state: 'ready' | 'draining' | 'disabled'
  backup?: boolean
}
export interface Backend {
  id: string
  projectId: string
  applicationId: string
  environmentId: string
  serviceId: string
  algorithm: 'round_robin' | 'least_conn'
  replicas: Replica[]
}
export type HttpMethod = 'GET' | 'HEAD' | 'POST' | 'PUT' | 'PATCH' | 'DELETE' | 'OPTIONS'
export interface ProxyRoute {
  id: string
  hostname: string
  pathPrefix: string
  backendPoolId: string
  tls: 'automatic' | 'disabled'
  stripPrefix?: boolean
  retryNonIdempotent?: boolean
  allowedMethods?: HttpMethod[] | null
  maxBodyBytes?: number | null
  upstreamTimeoutSeconds?: number | null
}
export interface PoolSpec {
  name: string
  acmeEmail: string
  nodes: ProxyNode[]
  backends: Backend[]
  routes: ProxyRoute[]
  unavailablePage?: { title: string; message: string } | null
}
export interface ProxyPool {
  id: string
  revision: number
  spec: PoolSpec
}
export interface Deployment {
  runtimeStatus: string
  checkedAt: number | null
  runtimeError: string | null
  vpsId: string
  desiredRevision: number
  appliedRevision: number | null
  operationId: string
  status: string
  error: string | null
  enabled: boolean
}
export interface Certificates {
  domains: { hostname: string; expiresAt: number | null; status: string }[]
  operationId: string | null
  status: string
  error: string | null
}
export const trafficPath = (id: string) => '/traffic/pools/' + encodeURIComponent(id)

export interface ProxyHost {
  id: string
  name: string
  meshAddress: string
}
