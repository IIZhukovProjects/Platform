import { catalogPath, type Application, type Environment, type Project } from '../catalog/types'

export interface Quota {
  cpuCores: number
  memoryMiB: number
  diskMiB: number
}
export interface Image {
  reference: string
  architecture: string
}
export type PlacementMode = 'auto' | 'manual'
export interface DeliveryConfiguration {
  placementMode?: PlacementMode
  hosts: string[]
  resources: Record<string, string>
  secrets: Record<string, string>
  ingressPoolId: string | null
  publicIpIngress: boolean
  observabilityZoneId: string | null
}
export interface Instance {
  id: string
  component: string
  serviceId: string
  vpsId: string
  ip: string
  port: number
  containerPort?: number | null
  releaseId: string
  image: Image
  resources: Quota | null
}
export interface ActiveDelivery {
  releaseId: string
  deploymentId: string
  instances: Instance[]
  gateway: { vpsId: string; ip: string; port: number }
}
export interface SuspensionCluster {
  id: string
  name: string
  kind: string
  stop: boolean
  reason: string
}
export interface SuspensionState {
  id: string
  releaseId: string
  commitSha: string
  createdAt: number
  phase: 'suspending' | 'suspended' | 'resuming'
  data: { clusters: SuspensionCluster[] }
}
export interface SuspensionPlan {
  id: string
  baseRevision: number
  releaseId: string
  commitSha: string
  clusters: SuspensionCluster[]
  warnings: string[]
}
export interface DeliveryEnvironment {
  id: string
  revision: number
  configurationRevision: number
  suspended?: SuspensionState | null
  configuration: DeliveryConfiguration | null
  active: ActiveDelivery | null
  operationId: string | null
  needsAttention: boolean
}
export type ResourceKind = 'postgres' | 's3' | 'kv'
export interface Release {
  id: string
  buildId: string
  commitSha: string
  createdAt: number
  toolchain: { codegenVersion: string }
  manifest: {
    components: Record<
      string,
      {
        image: Image
        resources: Partial<
          Record<
            ResourceKind,
            {
              resource: string
              database?: string | null
              migrations?: object | null
            }
          >
        >
      }
    >
    environments: Partial<
      Record<
        Environment['kind'],
        {
          enabled: boolean
          workloads: Record<string, { instances: number }>
          variables: Record<string, Record<string, string | { secretRef: { id: string | null } }>>
          ingress: {
            hostname: string
            tls: 'disabled' | 'automatic'
            routes: {
              pathPrefix: string
              target: string
              port: number
            }[]
          }[]
        }
      >
    >
  }
}
export interface DeliveryStep {
  stepId?: string
  error?: { code: string; message: string; retryable: boolean } | null
  exitCode?: number | null
  log?: { available: boolean; truncated: boolean; bytes: number; redacted: boolean }
  name: string
  status: string
  startedAt: number
  finishedAt?: number | null
  request?: { poolId?: string | null; vpsId?: string }
}
export interface DeliveryOperation {
  id: string
  applicationId: string
  environmentId: string | null
  kind:
    | 'build'
    | 'deploy'
    | 'rollback'
    | 'recover'
    | 'relocate'
    | 'reconcile'
    | 'undeploy'
    | 'suspend'
    | 'resume'
  status: string
  canCancel?: boolean
  cancelledAt?: number
  createdAt: number
  startedAt?: number | null
  finishedAt?: number | null
  steps: DeliveryStep[]
  result: { releaseId?: string } | null
  error: string | null
}
export interface Delivery {
  placementModes?: PlacementMode[]
  canDeploy: boolean
  canConfigure: boolean
  canUndeploy?: boolean
  canSuspend?: boolean
  environments: DeliveryEnvironment[]
  operations: DeliveryOperation[]
  releases: Release[]
}
/** Small current-state projection; full deployment forms keep using Delivery. */
export type DeliveryInstanceSummary = Pick<Instance, 'id' | 'component' | 'vpsId' | 'ip' | 'port'> &
  Partial<Pick<Instance, 'serviceId' | 'resources'>>
export type DeliveryStateSummary = Pick<
  DeliveryEnvironment,
  'id' | 'operationId' | 'needsAttention'
> & {
  suspendedPhase?: SuspensionState['phase'] | null
  active: { releaseId: string; deploymentId?: string; instances: DeliveryInstanceSummary[] } | null
}
export interface DeliverySummary {
  environments: DeliveryStateSummary[]
  operations: DeliveryOperation[]
  releases: { id: string; commitSha: string }[]
}
export interface DeliveryOverview {
  projects: Pick<Project, 'id' | 'name'>[]
  applications: Application[]
  environments: Environment[]
  deliveries: Record<string, DeliverySummary>
}
export interface PlacementPlan {
  placementMode?: PlacementMode
  autoHosts?: string[] | null
  hostDecisions?: { vpsId: string; eligible: boolean; reason: string }[]
  id: string
  releaseId: string
  baseRevision: number
  configurationRevision: number
  previous: ActiveDelivery | null
  placement: {
    component: string
    vpsId: string
    ordinal: number
    replaces: string | null
    resources: Quota | null
  }[]
  reservations: Record<string, { cpu: number; memory: number; disk: number }>
  errors: string[]
  warnings?: string[]
  migrationSteps?: string[]
  requiresSchemaConfirmation?: boolean
  expiresAt: number
  rollback: boolean
  schemaCompatible: boolean
}
export const deliveryRoot = (id: string) => catalogPath('applications', id)
export const deploymentOperationLink = (applicationId: string, operationId: string) =>
  '/deployments/' +
  encodeURIComponent(applicationId) +
  '/operations/' +
  encodeURIComponent(operationId)
export const buildOperationLink = (
  applicationId: string,
  operationId: string,
  environmentId: string,
) =>
  deploymentOperationLink(applicationId, operationId) +
  '?environment=' +
  encodeURIComponent(environmentId)
export const isDeliveryRunning = (operation: DeliveryOperation) =>
  operation.status === 'queued' || operation.status === 'running'
export const deliveryKinds = {
  build: 'Сборка',
  deploy: 'Выкладка',
  rollback: 'Откат',
  recover: 'Восстановление',
  relocate: 'Перенос реплик',
  reconcile: 'Сверка портов',
  undeploy: 'Снятие с эксплуатации',
  suspend: 'Приостановка',
  resume: 'Возобновление',
}
export const imageDigest = (image: Image) => image.reference.split('@').at(-1) ?? image.reference
export const migrationStepLabel = (name: string) =>
  name.startsWith('migrate/') ? name.split('/').slice(1).join(' · ') || name : name
export const hasMigrations = (release?: Release) =>
  Object.values(release?.manifest.components ?? {}).some((component) =>
    Object.values(component.resources).some((resource) => resource?.migrations),
  )
// The operation history also contains builds and recovery operations. Only a
// successful deployment in this environment establishes a rollback target.
export function previouslyDeployed(delivery: Delivery, environmentId: string) {
  return new Set(
    delivery.operations.flatMap((row) =>
      row.environmentId === environmentId &&
      (row.kind === 'deploy' || row.kind === 'rollback') &&
      row.status === 'succeeded' &&
      row.result?.releaseId
        ? [row.result.releaseId]
        : [],
    ),
  )
}

export const projectDeploymentLink = (projectId: string) =>
  catalogPath('projects', projectId) + '/deployments'

export const environmentDeploymentLink = (
  projectId: string,
  applicationId: string,
  environmentId: string,
  section?: 'builds' | 'settings' | 'history',
) =>
  projectDeploymentLink(projectId) +
  '/' +
  encodeURIComponent(applicationId) +
  '/' +
  encodeURIComponent(environmentId) +
  (section ? '/' + section : '')

export const deliveryServiceLink = (path: string, component: string) =>
  path + '?service=' + encodeURIComponent(component)

export function latestDeliveryOperation(operations: DeliveryOperation[]) {
  return operations.reduce<DeliveryOperation | undefined>(
    (latest, operation) => (!latest || operation.createdAt > latest.createdAt ? operation : latest),
    undefined,
  )
}

export function operationForEnvironment(
  delivery: Pick<Delivery, 'operations'>,
  environment: Pick<DeliveryEnvironment, 'id' | 'operationId'>,
) {
  return environment.operationId
    ? delivery.operations.find((operation) => operation.id === environment.operationId)
    : latestDeliveryOperation(
        delivery.operations.filter((operation) => operation.environmentId === environment.id),
      )
}

export function deliveryStepComponent(step: DeliveryStep) {
  const [phase, component] = step.name.split('/')
  return [
    'start',
    'readiness',
    'route-replica',
    'resource',
    'observability',
    'configuration',
    'migrate',
    'initialize',
  ].includes(phase)
    ? component
    : undefined
}
