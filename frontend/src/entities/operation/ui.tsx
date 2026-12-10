import { activityReported } from '../../shared/ui/feedback'
import { operationTitle, operationStatuses } from './labels'
import { useEffect, useRef, useState } from 'react'
import { useResource, invalidate } from '../../shared/api/model'
import { single, type Envelope, type Operation } from '../../shared/api/types'
import { ErrorNotice } from '../../shared/ui'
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
  useEffect(() => {
    if (op)
      activityReported({
        id: op.id,
        title: operationTitle(op.kind),
        message:
          (operationStatuses[op.status as keyof typeof operationStatuses] ?? op.status) +
          (op.error ? ': ' + op.error.message : ''),
        path: '/operations/' + op.id,
      })
  }, [op?.id, op?.status])
  return <ErrorNotice error={query.error} />
}
