import { useEffect, useRef, useState } from 'react'
import { Link } from 'react-router-dom'
import { useResource, invalidate } from '../../shared/api/model'
import { single, type Envelope, type Operation } from '../../shared/api/types'
import { Panel, Status, KV, ErrorNotice, date } from '../../shared/ui'
export const isActive = (status: string) =>
  ['queued', 'running', 'cancel_requested'].includes(status)
export function useOperation(id?: string) {
  const [poll, setPoll] = useState(1000),
    finished = useRef('')
  const query = useResource<Envelope<Operation>>(
    id ? '/operations/' + encodeURIComponent(id) : null,
    poll,
  )
  const op = single(query.data, 'operations')
  useEffect(() => {
    setPoll(1000)
  }, [id])
  useEffect(() => {
    if (op && !isActive(op.status)) {
      setPoll(0)
      if (finished.current !== op.id) {
        finished.current = op.id
        invalidate()
      }
    }
  }, [op?.id, op?.status])
  return { ...query, op }
}
export function OperationReceipt({ response }: { response?: Envelope<Operation> }) {
  const initial = single(response, 'operations'),
    query = useOperation(initial?.id),
    op = query.op ?? initial
  if (!op) return null
  return (
    <Panel title="Операция" action={<Status value={op.status} />}>
      <ErrorNotice error={query.error} retry={query.reload} />
      <KV label={op.kind}>
        <Link className="text-link" to={'/operations/' + op.id}>
          Открыть операцию →
        </Link>
      </KV>
      {op.error && <ErrorNotice error={new Error(op.error.code + ': ' + op.error.message)} />}
      <KV label="Создана">{date(op.queuedAt)}</KV>
    </Panel>
  )
}
