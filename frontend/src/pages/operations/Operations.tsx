import { JsonTokens } from '../../shared/ui/JsonCode'
import { ControlButton } from '../../shared/ui/controls'
import { useEffect, useRef, useState } from 'react'
import { Link, useParams, useSearchParams } from 'react-router-dom'
import { useUnit } from 'effector-react'
import { $session, allows } from '../../entities/session/model'
import { useResource, discardResponse } from '../../shared/api/model'
import { single, type Envelope, type Logs, type Vps } from '../../shared/api/types'
import { operationTitle } from '../../entities/operation/labels'
import { PageBreadcrumb } from '../../shared/ui/PageBreadcrumb'
import { isActive, useOperation } from '../../entities/operation/ui'
import {
  Heading,
  Empty,
  Panel,
  Status,
  ErrorNotice,
  Busy,
  date,
  JsonView,
  useCommand,
  CommandFeedback,
} from '../../shared/ui'

import './operations.css'
import { OperationsList } from '../../widgets/operations/OperationsList'
export function OperationsPage() {
  return <OperationsList />
}
export function OperationPage() {
  const { id } = useParams(),
    session = useUnit($session),
    canRead = allows(session, 'vps.operations.read', [])
  const query = useOperation(canRead ? id : undefined),
    op = query.op,
    cmd = useCommand()
  const [params, setParams] = useSearchParams()
  const selected = op?.steps.find((item) => item.id === params.get('step'))
  const hostQuery = useResource<Envelope<Vps>>(
    op?.target.type === 'vps' && op.target.id && allows(session, 'vps.read', [])
      ? '/vps/' + encodeURIComponent(op.target.id)
      : null,
  )
  const host = single(hostQuery.data, 'vps')
  const cancel =
    !!op &&
    isActive(op.status) &&
    op.status !== 'cancel_requested' &&
    allows(session, 'vps.operations.cancel', []) &&
    op.allowedActions.includes('operation.cancel')
  function selectStep(stepId: string) {
    setParams(
      (previous) => {
        const next = new URLSearchParams(previous)
        if (stepId) next.set('step', stepId)
        else next.delete('step')
        return next
      },
      { preventScrollReset: true },
    )
  }
  return (
    <>
      <PageBreadcrumb
        items={[
          { label: 'Операции', to: '/operations' },
          {
            label: op ? operationTitle(op.kind) : 'Операция',
            to: '/operations/' + encodeURIComponent(id ?? ''),
          },
        ]}
      />
      <Heading
        title={op ? operationTitle(op.kind) : 'Операция'}
        actions={op && <Status value={op.status} />}
      />
      <ErrorNotice error={query.error} retry={query.reload} />
      {!canRead ? (
        <Panel>
          <Empty>Нет доступа к операциям.</Empty>
        </Panel>
      ) : !op ? (
        query.loading && <Busy />
      ) : (
        <>
          <Panel>
            <dl className="operation-facts">
              <div>
                <dt>Цель</dt>
                <dd>
                  {host ? (
                    <Link className="text-link" to={'/vps/' + encodeURIComponent(host.id)}>
                      {host.name}
                    </Link>
                  ) : (
                    op.target.id || '—'
                  )}
                </dd>
              </div>
              <div>
                <dt>Создана</dt>
                <dd>{date(op.queuedAt)}</dd>
              </div>
              {op.finishedAt && !isActive(op.status) && (
                <div>
                  <dt>Завершена</dt>
                  <dd>{date(op.finishedAt)}</dd>
                </div>
              )}
              <div>
                <dt>Шаги</dt>
                <dd>
                  {op.progress.completedSteps} из {op.progress.totalSteps}
                </dd>
              </div>
              {cancel && (
                <div className="desktop-control">
                  <ControlButton
                    className="btn danger"
                    disabled={cmd.busy}
                    onClick={() =>
                      void cmd.run('/operations/' + encodeURIComponent(op.id) + '/cancel', {
                        method: 'POST',
                        body: {},
                      })
                    }
                  >
                    Отменить операцию
                  </ControlButton>
                </div>
              )}
            </dl>
            {op.error && (
              <p className="operation-error text-red" role="status">
                {op.error.message}
              </p>
            )}
            <CommandFeedback command={cmd} />
          </Panel>
          <div className={op.steps.length ? 'operation-workspace' : undefined}>
            {op.steps.length > 0 && (
              <Panel title="Этапы">
                <ControlButton
                  type="button"
                  className="operation-step"
                  aria-pressed={!selected}
                  onClick={() => selectStep('')}
                >
                  Логи всей операции
                </ControlButton>
                <ol className="section-rows">
                  {op.steps.map((item, index) => (
                    <li key={item.id}>
                      <ControlButton
                        type="button"
                        className="operation-step"
                        aria-pressed={selected?.id === item.id}
                        onClick={() => selectStep(item.id)}
                      >
                        <span className="operation-step-name">
                          <small>{index + 1}.</small>
                          <span>{item.title ?? operationTitle(item.key)}</span>
                        </span>
                        <Status value={item.status} />
                        {item.error && <small className="text-red">{item.error.message}</small>}
                      </ControlButton>
                    </li>
                  ))}
                </ol>
              </Panel>
            )}
            <Panel
              title="Логи"
              action={selected && <small>{selected.title ?? operationTitle(selected.key)}</small>}
            >
              <OperationLogs
                key={JSON.stringify([op.id, selected?.id])}
                id={op.id}
                step={selected?.id ?? ''}
                active={isActive(op.status)}
              />
            </Panel>
          </div>
          {Object.keys(op.result ?? {}).length > 0 && (
            <Panel title="Результат операции">
              <div className="section-result">
                <JsonView value={op.result} />
              </div>
            </Panel>
          )}
        </>
      )}
    </>
  )
}
function OperationLogs({ id, step, active }: { id: string; step: string; active: boolean }) {
  const [cursor, setCursor] = useState(0),
    [output, setOutput] = useState(''),
    [clipped, setClipped] = useState(false),
    [received, setReceived] = useState(false)
  const wasActive = useRef(active)
  const params = new URLSearchParams({ cursor: String(cursor), limit: '65536' })
  if (step) params.set('stepId', step)
  const path = '/operations/' + encodeURIComponent(id ?? '') + '/logs?' + params
  const query = useResource<Logs>(path, active ? 1000 : 0)
  useEffect(
    () => () => {
      discardResponse(path)
    },
    [path],
  )
  useEffect(() => {
    if (!query.data) return
    setReceived(true)
    const chunk = query.data
    if (chunk.nextCursor > cursor) {
      setOutput((old) => {
        const next = old + chunk.data
        if (next.length > 1048576) setClipped(true)
        return next.slice(-1048576)
      })
      setCursor(chunk.nextCursor)
    }
  }, [query.data, cursor])
  useEffect(() => {
    // Collect the final output when the operation stops polling.
    if (wasActive.current && !active) void query.reload()
    wasActive.current = active
  }, [active])
  const text = output || query.data?.data
  return (
    <div className="operation-log-body">
      <ErrorNotice error={query.error} retry={query.reload} stale={!!text} />
      {clipped && <div className="notice">Показан последний 1 МБ лога.</div>}
      {text ? (
        <pre className="log" aria-label="Вывод операции">
          <JsonTokens text={text} />
        </pre>
      ) : !received && !query.data && !query.error ? (
        <Busy />
      ) : !query.error ? (
        <div className="operation-log-empty">
          <span className="operation-log-indicator" data-active={active} aria-hidden="true" />
          <span>{active ? 'Ожидаем вывод операции' : 'Операция не оставила вывода'}</span>
        </div>
      ) : null}
      {query.data && (
        <div className="panel-footer">
          {query.data.truncated && <span>Вывод ограничен источником</span>}
        </div>
      )}
    </div>
  )
}
