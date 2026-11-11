import { useEffect, useState } from 'react'
import { Link, useParams } from 'react-router-dom'
import { useUnit } from 'effector-react'
import { $session, allows } from '../../entities/session/model'
import { useResource, discardResponse } from '../../shared/api/model'
import { type Logs } from '../../shared/api/types'
import { isActive, useOperation } from '../../entities/operation/ui'
import {
  Heading,
  Panel,
  Status,
  ErrorNotice,
  Busy,
  KV,
  date,
  JsonView,
  useCommand,
  CommandFeedback,
} from '../../shared/ui'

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
  const [step, setStep] = useState('')
  return (
    <>
      <Heading title="Операция" subtitle={op?.kind} />
      <ErrorNotice error={query.error} retry={query.reload} />
      {!canRead ? (
        <div className="empty">Нет доступа к операциям.</div>
      ) : !op ? (
        query.loading && <Busy />
      ) : (
        <>
          <Panel title={op.kind} action={<Status value={op.status} />}>
            <KV label="VPS">
              <Link className="text-link" to={'/vps/' + op.target.id}>
                {op.target.id}
              </Link>
            </KV>
            <KV label="Создана">{date(op.queuedAt)}</KV>
            <KV label="Завершена">{date(op.finishedAt)}</KV>
            <KV label="Шаги">
              {op.progress.completedSteps} / {op.progress.totalSteps}
            </KV>
            {op.error && <ErrorNotice error={new Error(op.error.code + ': ' + op.error.message)} />}
            <div className="steps">
              {op.steps.map((s) => (
                <div className="step" key={s.id}>
                  <Status value={s.status} />
                  <span>{s.title ?? s.key}</span>
                  {s.error && <span className="text-red">{s.error.message}</span>}
                </div>
              ))}
            </div>
            {allows(session, 'vps.operations.cancel', []) &&
              op.allowedActions.includes('operation.cancel') && (
                <div className="form desktop-control">
                  <button
                    className="btn danger"
                    disabled={cmd.busy}
                    onClick={() =>
                      void cmd.run('/operations/' + op.id + '/cancel', { method: 'POST', body: {} })
                    }
                  >
                    Отменить операцию
                  </button>
                  <CommandFeedback command={cmd} />
                </div>
              )}
          </Panel>
          <Panel
            title="Логи"
            action={
              op.steps.length > 0 && (
                <select
                  aria-label="Шаг операции"
                  value={step}
                  onChange={(e) => setStep(e.target.value)}
                >
                  <option value="">Все шаги</option>
                  {op.steps.map((s) => (
                    <option key={s.id} value={s.id}>
                      {s.title ?? s.key}
                    </option>
                  ))}
                </select>
              )
            }
          >
            <OperationLogs key={op.id + step} id={op.id} step={step} active={isActive(op.status)} />
          </Panel>
          {Object.keys(op.result ?? {}).length > 0 && (
            <Panel title="Результат">
              <JsonView value={op.result} />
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
    [clipped, setClipped] = useState(false)
  const params = new URLSearchParams({ cursor: String(cursor), limit: '65536' })
  if (step) params.set('stepId', step)
  const path = '/operations/' + id + '/logs?' + params
  const query = useResource<Logs>(path, active ? 1000 : 0)
  useEffect(
    () => () => {
      discardResponse(path)
    },
    [path],
  )
  useEffect(() => {
    if (!query.data) return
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
  return (
    <>
      <ErrorNotice error={query.error} retry={query.reload} />
      {clipped && <div className="notice">Показан последний 1 МБ лога.</div>}
      <pre className="log" aria-label="Вывод операции">
        {output || query.data?.data || 'Вывод отсутствует'}
      </pre>
      {query.data && (
        <div className="panel-footer">
          <span>Источник: {query.data.source}</span>
          {query.data.truncated && <span>Вывод ограничен источником</span>}
        </div>
      )}
    </>
  )
}
