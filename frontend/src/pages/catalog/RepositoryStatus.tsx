import '../../shared/ui/status-icon.css'
import { Icon, Tooltip } from '@gravity-ui/uikit'
import {
  CircleCheck,
  CircleXmark,
  Clock,
  ArrowsRotateRight,
  CircleQuestion,
} from '@gravity-ui/icons'

export function RepositoryStatus({
  status,
  detail,
  active = false,
}: {
  status: string
  detail?: string | null
  active?: boolean
}) {
  const state = active ? 'running' : status
  const info =
    state === 'succeeded'
      ? {
          icon: CircleCheck,
          color: 'success',
          text: 'Синхронизирован',
        }
      : state === 'failed'
        ? {
            icon: CircleXmark,
            color: 'danger',
            text: detail ? 'Ошибка: ' + detail.slice(0, 100) : 'Ошибка синхронизации',
          }
        : state === 'running'
          ? {
              icon: ArrowsRotateRight,
              color: 'pending',
              text: 'Синхронизация…',
            }
          : state === 'queued'
            ? { icon: Clock, color: 'pending', text: 'В очереди' }
            : state === 'superseded'
              ? { icon: Clock, color: 'muted', text: 'Заменена новой задачей' }
              : { icon: CircleQuestion, color: 'muted', text: 'Ещё не синхронизирован' }
  return (
    <Tooltip content={info.text} openDelay={150}>
      <span
        tabIndex={0}
        role="img"
        aria-label={info.text}
        className={'repo-status-icon is-' + info.color}
      >
        <Icon data={info.icon} size={18} />
      </span>
    </Tooltip>
  )
}
export function githubCommitLink(url: string, commit?: string | null): string | undefined {
  if (!commit || !/^[a-f0-9]{7,64}$/i.test(commit)) return undefined
  try {
    const parsed = new URL(url)
    if (
      parsed.protocol !== 'https:' ||
      parsed.hostname !== 'github.com' ||
      parsed.username ||
      parsed.password ||
      parsed.port
    )
      return undefined
    const parts = parsed.pathname
      .replace(/\/$/, '')
      .replace(/\.git$/, '')
      .split('/')
      .filter(Boolean)
    return parts.length === 2 ? `https://github.com/${parts.join('/')}/commit/${commit}` : undefined
  } catch {
    return undefined
  }
}
