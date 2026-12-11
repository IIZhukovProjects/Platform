import '../../shared/ui/status-icon.css'
import { Icon, Tooltip } from '@gravity-ui/uikit'
import {
  CircleCheck,
  CircleXmark,
  Clock,
  ArrowsRotateRight,
  CircleQuestion,
  Wrench,
} from '@gravity-ui/icons'
import type { Vps } from '../../shared/api/types'

export function VpsStatus({ host }: { host: Vps }) {
  const state = host.maintenance
    ? 'maintenance'
    : host.preparationState === 'ready'
      ? host.availability
      : host.preparationState
  const info =
    state === 'reachable'
      ? { label: 'Доступен', icon: CircleCheck, color: 'success' }
      : state === 'maintenance'
        ? { label: 'Обслуживание', icon: Wrench, color: 'pending' }
        : state === 'preparing'
          ? { label: 'Подготовка', icon: ArrowsRotateRight, color: 'pending' }
          : ['failed', 'unreachable', 'offline'].includes(state)
            ? {
                label: state === 'failed' ? 'Ошибка подготовки' : 'Недоступен',
                icon: CircleXmark,
                color: 'danger',
              }
            : state === 'unprepared'
              ? { label: 'Не подготовлен', icon: Clock, color: 'muted' }
              : { label: 'Статус неизвестен', icon: CircleQuestion, color: 'warning' }
  return (
    <Tooltip content={info.label} openDelay={150}>
      <span
        tabIndex={0}
        role="img"
        aria-label={info.label}
        className={'repo-status-icon is-' + info.color}
      >
        <Icon data={info.icon} size={18} />
      </span>
    </Tooltip>
  )
}
export function usageLabel(
  kind: 'cpu' | 'memory' | 'disk',
  value: number | null | undefined,
  host: Vps,
) {
  const bytes = (number?: number | null) => {
    if (number == null || !Number.isFinite(number)) return '—'
    const power = Math.min(
      4,
      Math.max(0, Math.floor(Math.log(Math.max(1, number)) / Math.log(1024))),
    )
    return `${(number / 1024 ** power).toLocaleString('ru-RU', { maximumFractionDigits: 1 })} ${['B', 'KiB', 'MiB', 'GiB', 'TiB'][power]}`
  }
  if (kind === 'cpu')
    return host.capacity
      ? `${value == null ? '—' : (value * host.capacity.cpuCores).toLocaleString('ru-RU', { maximumFractionDigits: 2 })} / ${host.capacity.cpuCores} vCPU`
      : `${value == null ? '—' : (value * 100).toLocaleString('ru-RU', { maximumFractionDigits: 1 }) + '%'} / 100%`
  return `${bytes(value)} / ${bytes(kind === 'memory' ? host.capacity?.memoryBytes : host.capacity?.diskBytes)}`
}
