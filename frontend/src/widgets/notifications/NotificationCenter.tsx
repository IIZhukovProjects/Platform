import { useEffect, useState } from 'react'
import { useUnit } from 'effector-react'
import { createEvent, createStore } from 'effector'
import { Link } from 'react-router-dom'
import { Button, Drawer, Icon, Tooltip } from '@gravity-ui/uikit'
import { Bell, Xmark, CircleExclamation } from '@gravity-ui/icons'
import {
  $notificationHistory,
  $notificationSeenAt,
  notificationsSeen,
  notificationsCleared,
  notificationDismissed,
  type SessionNotification,
} from '../../shared/ui/feedback'
import { $session } from '../../entities/session/model'
import type { ProjectMonitoringSummary } from '../../entities/observability/types'
import { projectObservabilityPath } from '../../entities/observability/types'
import { visibleProjectMonitoring } from '../../entities/observability/access'
import { clearCache, useResource } from '../../shared/api/model'
import { SwipeDismiss } from '../../shared/ui/SwipeDismiss'
import { Busy } from '../../shared/ui'
import { EditorDialog } from '../../shared/ui/EditorDialog'

const alertDismissed = createEvent<string>()
const alertsObserved = createEvent<string[]>()
const hiddenAlertsShown = createEvent()
const $hiddenAlerts = createStore<string[]>([])
  .on(alertDismissed, (items, id) => (items.includes(id) ? items : [...items, id]))
  .on(alertsObserved, (items, firing) => {
    const next = items.filter((id) => firing.includes(id))
    return next.length === items.length ? items : next
  })
  .reset(clearCache, hiddenAlertsShown)

const time = (at: number) =>
  new Date(at).toLocaleString('ru-RU', {
    day: '2-digit',
    month: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
  })
function AlertFeed({ close }: { close: () => void }) {
  const session = useUnit($session)
  const query = useResource<ProjectMonitoringSummary[]>('/observability/projects', 30000)
  const permitted = visibleProjectMonitoring(session, query.data ?? [])
  const hidden = useUnit($hiddenAlerts)
  const rows = permitted
    .flatMap((item) =>
      item.alerts
        .filter((rule) => rule.enabled && rule.state === 'firing')
        .map((rule) => ({
          rule,
          key: item.projectId + ':' + rule.id + ':' + (rule.firedAt ?? 'current'),
          project: { id: item.projectId, name: item.projectName },
          path: projectObservabilityPath(item.projectId) + '/alerts',
        })),
    )
    .sort((a, b) => (b.rule.evaluatedAt ?? 0) - (a.rule.evaluatedAt ?? 0))
    .slice(0, 20)
  useEffect(() => {
    if (query.data && !query.loading && !query.error) {
      alertsObserved(
        visibleProjectMonitoring(session, query.data).flatMap((item) =>
          item.alerts
            .filter((rule) => rule.enabled && rule.state === 'firing')
            .map((rule) => item.projectId + ':' + rule.id + ':' + (rule.firedAt ?? 'current')),
        ),
      )
    }
  }, [query.data, query.loading, query.error, session])
  const visible = rows.filter((row) => !hidden.includes(row.key))
  const loading = !query.data && query.loading
  return (
    <section className="notification-feed">
      <div className="notification-feed-heading">
        <h3>Сработавшие алерты</h3>
        {hidden.length > 0 && (
          <Button
            className="notification-show-hidden"
            view="flat-secondary"
            size="s"
            onClick={() => hiddenAlertsShown()}
          >
            Показать скрытые алерты
          </Button>
        )}
      </div>
      {query.error && (
        <div className="notification-inline-error">
          Не удалось проверить алерты.{' '}
          <Button view="flat" onClick={query.reload}>
            Повторить
          </Button>
        </div>
      )}
      {visible.map(({ rule, project, path, key }) => (
        <SwipeDismiss key={key} label={'Алерт ' + rule.name} onDismiss={() => alertDismissed(key)}>
          <Link
            className="notification-item"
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
        </SwipeDismiss>
      ))}
      {loading ? (
        <Busy />
      ) : (
        !query.error &&
        !visible.length && (
          <p className="notification-empty">
            {rows.length ? 'Все текущие алерты скрыты в уведомлениях.' : 'Сработавших алертов нет.'}
          </p>
        )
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
          <span className="notification-content">
            <span className="notification-icon">
              <Icon data={Bell} size={21} />
              <span className="notification-count" hidden={!count} aria-hidden="true">
                {count > 9 ? '9+' : count}
              </span>
            </span>
            <span className="notification-label">Уведомления</span>
          </span>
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
                  <SwipeDismiss
                    key={item.id}
                    label={'Уведомление ' + item.title}
                    onDismiss={() => notificationDismissed(item.id)}
                  >
                    <button
                      type="button"
                      className="notification-item"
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
                  </SwipeDismiss>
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
