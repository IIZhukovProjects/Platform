import { Label } from '@gravity-ui/uikit'
import { Link } from 'react-router-dom'
import { catalogPath } from '../../entities/catalog/types'
import {
  deliveryKinds,
  deploymentOperationLink,
  type DeliveryOperation,
  type Quota,
} from '../../entities/delivery/types'
import { Status } from '../../shared/ui'
import { values, type Envelope, type Vps } from '../../shared/api/types'
import { useResource } from '../../shared/api/model'

export function useDeliveryHosts(path: string | null = '/vps') {
  const query = useResource<Envelope<Vps>>(path)
  return { ...query, hosts: values(query.data, 'vps') }
}
export function HostName({ id, hosts }: { id: string; hosts: Vps[] }) {
  const host = hosts.find((item) => item.id === id)
  return host ? (
    <Link className="text-link" to={catalogPath('vps', id)}>
      {host.name}
    </Link>
  ) : (
    <code>{id}</code>
  )
}
export function Quotas({ quota }: { quota?: Quota | null }) {
  return quota ? (
    <span>
      {quota.cpuCores} CPU · {quota.memoryMiB} МиБ RAM · {quota.diskMiB} МиБ диск
    </span>
  ) : (
    '—'
  )
}
export function OperationLink({ operation }: { operation: DeliveryOperation }) {
  return (
    <Link className="text-link" to={deploymentOperationLink(operation.applicationId, operation.id)}>
      {deliveryKinds[operation.kind]}
    </Link>
  )
}
export function DeliveryStatus({ value }: { value: string }) {
  return value === 'needs_attention' ? (
    <Label size="xs" theme="warning">
      Требуется восстановление
    </Label>
  ) : (
    <Status value={value} />
  )
}
export function elapsed(start?: number | null, end?: number | null) {
  if (start == null) return '—'
  const seconds = Math.max(0, (end ?? Date.now() / 1000) - start)
  return seconds < 1
    ? Math.round(seconds * 1000) + ' мс'
    : seconds < 60
      ? seconds.toFixed(1) + ' с'
      : Math.floor(seconds / 60) + ' мин ' + Math.floor(seconds % 60) + ' с'
}

export function retryable(error: unknown) {
  return (
    error instanceof Error &&
    ('status' in error && typeof error.status === 'number'
      ? error.status === 0 || error.status >= 500 || error.status === 429
      : true)
  )
}
