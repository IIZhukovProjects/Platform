import { useEffect, useState } from 'react'
import { useUnit } from 'effector-react'
import { Link } from 'react-router-dom'
import { Button, Drawer, Icon, Tooltip } from '@gravity-ui/uikit'
import { Bell, Xmark, CircleExclamation } from '@gravity-ui/icons'
import {
  $notificationHistory,
  $notificationSeenAt,
  notificationsSeen,
  notificationsCleared,
  type SessionNotification,
} from '../../shared/ui/feedback'
import { $session } from '../../entities/session/model'
import type { Project } from '../../entities/catalog/types'
import type { AlertRule } from '../../entities/observability/types'
import { projectObservabilityPath } from '../../entities/observability/types'
import { projectMonitorRights } from '../../entities/observability/access'
import { $responses, loadFx, useResource } from '../../shared/api/model'
import { Busy } from '../../shared/ui'
import { EditorDialog } from '../../shared/ui/EditorDialog'

function LoadAlerts({ projectId }: { projectId: string }) {
  useResource<AlertRule[]>(projectObservabilityPath(projectId) + '/alerts', 30000)
  return null
}
const time = (at: number) =>
  new Date(at).toLocaleString('ru-RU', {
    day: '2-digit',
    month: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
  })
function AlertFeed({ close }: { close: () => void }) {
  const session = useUnit($session),
    cache = useUnit($responses)
  const projects = useResource<Project[]>('/projects')
  const permitted = (projects.data ?? []).filter(
    (project) => projectMonitorRights(session, project.id).readAlerts,
  )
  const rows = permitted
    .flatMap((project) => {
      const path = projectObservabilityPath(project.id) + '/alerts'
      const entry = cache[path]
      return ((entry?.data as AlertRule[] | undefined) ?? [])
        .filter((rule) => rule.enabled && rule.state === 'firing')
        .map((rule) => ({ rule, project, path }))
    })
    .sort((a, b) => (b.rule.evaluatedAt ?? 0) - (a.rule.evaluatedAt ?? 0))
    .slice(0, 20)
  const failed = permitted.filter(
    (project) => cache[projectObservabilityPath(project.id) + '/alerts']?.error,
  )
  const loading =
    (!projects.data && projects.loading) ||
    permitted.some((project) => {
      const entry = cache[projectObservabilityPath(project.id) + '/alerts']
      return !entry || (entry.loading && !entry.data)
    })
  return (
    <section className="notification-feed">
      <h3>Сработавшие алерты</h3>
      {permitted.map((project) => (
        <LoadAlerts key={project.id} projectId={project.id} />
      ))}
      {projects.error && (
        <div className="notification-inline-error">
          Не удалось загрузить проекты.{' '}
          <Button view="flat" onClick={projects.reload}>
            Повторить
          </Button>
        </div>
      )}
      {failed.map((project) => (
        <div className="notification-inline-error" key={project.id}>
          {project.name}: алерты недоступны.{' '}
          <Button
            view="flat"
            onClick={() =>
              void loadFx(projectObservabilityPath(project.id) + '/alerts').catch(() => {})
            }
          >
            Повторить
          </Button>
        </div>
      ))}
      {rows.map(({ rule, project, path }) => (
        <Link
          className="notification-item"
          key={project.id + ':' + rule.id}
          to={path + '#alert-' + encodeURIComponent(rule.id)}
          onClick={close}
        >
          <Icon data={CircleExclamation} size={18} />
          <div>
            <strong>{rule.name}</strong>
            <span>{project.name}</span>
            {rule.evaluatedAt != null && <time>{time(rule.evaluatedAt * 1000)}</time>}
          </div>
        </Link>
      ))}
      {loading ? (
        <Busy />
      ) : (
        !rows.length &&
        !projects.error &&
        !failed.length && <p className="notification-empty">Сработавших алертов нет.</p>
      )}
    </section>
  )
}
export function NotificationCenter() {
  const [open, setOpen] = useState(false)
  const [selected, setSelected] = useState<SessionNotification | null>(null)
  const history = useUnit($notificationHistory),
    seenAt = useUnit($notificationSeenAt)
  const count = history.filter((item) => item.at > seenAt).length
  useEffect(() => {
    if (open) notificationsSeen()
  }, [open, history])
  return (
    <>
      <Tooltip content="Уведомления" openDelay={150}>
        <Button
          className="notification-toggle"
          view="normal"
          size="xl"
          aria-label="Уведомления"
          aria-expanded={open}
          aria-haspopup="dialog"
          onClick={() => setOpen(true)}
        >
          <Icon data={Bell} size={21} />
          {count > 0 && <span className="notification-count">{count > 9 ? '9+' : count}</span>}
        </Button>
      </Tooltip>
      <Drawer
        open={open}
        onOpenChange={setOpen}
        placement="right"
        size={420}
        disableLayer={false}
        aria-label="Уведомления"
        className="notification-drawer"
      >
        <div className="notification-panel">
          <div className="notification-panel-heading">
            <h2>Уведомления</h2>
            <Button
              view="flat-secondary"
              aria-label="Закрыть уведомления"
              onClick={() => setOpen(false)}
            >
              <Icon data={Xmark} size={18} />
            </Button>
          </div>
          <div className="notification-panel-body">
            {open && <AlertFeed close={() => setOpen(false)} />}
            <section className="notification-feed">
              <div className="notification-feed-heading">
                <h3>События этой сессии</h3>
                {history.length > 0 && (
                  <Button view="flat-secondary" size="s" onClick={() => notificationsCleared()}>
                    Очистить
                  </Button>
                )}
              </div>
              {history.length ? (
                history.map((item) => (
                  <button
                    type="button"
                    className="notification-item"
                    key={item.id}
                    onClick={() => {
                      setOpen(false)
                      setSelected(item)
                    }}
                  >
                    <Icon data={CircleExclamation} size={18} />
                    <div>
                      <strong>{item.title}</strong>
                      <time>{time(item.at)}</time>
                    </div>
                  </button>
                ))
              ) : (
                <p className="notification-empty">Уведомлений пока нет.</p>
              )}
            </section>
          </div>
        </div>
      </Drawer>
      {selected && (
        <EditorDialog title={selected.title} close={() => setSelected(null)}>
          <div className="notification-diagnostics">
            <p>{selected.message}</p>
            <dl>
              <div>
                <dt>Время</dt>
                <dd>{time(selected.at)}</dd>
              </div>
              <div>
                <dt>Страница</dt>
                <dd>{selected.path}</dd>
              </div>
              {selected.code && (
                <div>
                  <dt>Код</dt>
                  <dd>{selected.code}</dd>
                </div>
              )}
              {selected.requestId && (
                <div>
                  <dt>ID запроса</dt>
                  <dd>{selected.requestId}</dd>
                </div>
              )}
              {selected.traceId && (
                <div>
                  <dt>ID трассы</dt>
                  <dd>{selected.traceId}</dd>
                </div>
              )}
            </dl>
            {selected.clientStack && (
              <details>
                <summary>Трасса интерфейса</summary>
                <pre>{selected.clientStack}</pre>
              </details>
            )}
            {!selected.clientStack && (
              <p className="secondary">Серверная трасса доступна администратору по ID запроса.</p>
            )}
          </div>
        </EditorDialog>
      )}
    </>
  )
}
