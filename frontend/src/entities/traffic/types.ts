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
export interface ProxyRoute {
  id: string
  hostname: string
  pathPrefix: string
  backendPoolId: string
  tls: 'automatic' | 'disabled'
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
