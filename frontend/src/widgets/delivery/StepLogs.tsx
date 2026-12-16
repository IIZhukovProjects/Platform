import { useEffect, useRef, useState } from 'react'
import { request, ApiError } from '../../shared/api/client'
import { ControlButton } from '../../shared/ui/controls'
import { Busy, ErrorNotice } from '../../shared/ui'

export type StepLogPage = {
  stepId: string
  items: { sequence: number; stream: string; text: string }[]
  nextCursor: string | null
  hasMore: boolean
  truncated: boolean
  complete: boolean
  unavailableReason?: string | null
}
function decodePage(value: StepLogPage, stepId: string, cursor: string | null): StepLogPage {
  if (
    !value ||
    value.stepId !== stepId ||
    !Array.isArray(value.items) ||
    !['hasMore', 'complete', 'truncated'].every(
      (key) => typeof value[key as 'hasMore'] === 'boolean',
    ) ||
    !(value.nextCursor === null || typeof value.nextCursor === 'string') ||
    (value.hasMore && (!value.nextCursor || value.nextCursor === cursor)) ||
    !value.items.every(
      (item) =>
        item &&
        Number.isSafeInteger(item.sequence) &&
        item.sequence >= 0 &&
        typeof item.text === 'string' &&
        typeof item.stream === 'string',
    ) ||
    !(value.unavailableReason == null || typeof value.unavailableReason === 'string')
  ) {
    throw new Error('Не удалось прочитать журнал шага: ответ имеет неверный формат.')
  }
  return value
}
const bufferLimit = 131072
const entryLimit = 2048
export function StepLogs({
  applicationId,
  operationId,
  stepId,
}: {
  applicationId: string
  operationId: string
  stepId: string
}) {
  const [page, setPage] = useState<StepLogPage | null>(null)
  const [items, setItems] = useState<StepLogPage['items']>([])
  const [error, setError] = useState<Error | null>(null)
  const [loading, setLoading] = useState(false)
  const trimmedBuffer = useRef(false)
  const [attempt, setAttempt] = useState(0)
  const cursor = useRef<string | null>(null)
  const lastSequence = useRef(-1)
  const root = `/applications/${encodeURIComponent(applicationId)}/delivery/operations/${encodeURIComponent(operationId)}/steps/${encodeURIComponent(stepId)}/logs`
  useEffect(() => {
    const controller = new AbortController()
    let timer: ReturnType<typeof setTimeout> | undefined
    let cancelled = false
    const load = async (reset = false): Promise<void> => {
      setLoading(true)
      try {
        const response = await request<StepLogPage>(
          root +
            '?limit=65536' +
            (cursor.current ? '&cursor=' + encodeURIComponent(cursor.current) : ''),
          { signal: controller.signal },
        )
        if (cancelled) return
        const value = decodePage(response, stepId, cursor.current)
        const fresh = [
          ...new Map(
            value.items
              .filter((item) => item.sequence > lastSequence.current)
              .map((item) => [item.sequence, { ...item }]),
          ).values(),
        ].sort((a, b) => a.sequence - b.sequence)
        if (fresh.length) lastSequence.current = fresh.at(-1)!.sequence
        setItems((previous) => {
          const next = [...previous, ...fresh]
          let chars = next.reduce((sum, item) => sum + item.text.length, 0)
          while (next.length && (chars > bufferLimit || next.length > entryLimit)) {
            const first = next[0]
            if (next.length === 1) {
              first.text = first.text.slice(-bufferLimit)
              chars = bufferLimit
              break
            }
            chars -= next.shift()!.text.length
          }
          if (
            previous.length + fresh.length > next.length ||
            fresh.some((item) => item.text.length >= bufferLimit)
          )
            trimmedBuffer.current = true
          return next
        })
        cursor.current = value.nextCursor
        setPage(value)
        setError(null)
        if (!value.complete && !value.hasMore && !value.unavailableReason)
          timer = setTimeout(() => void load(), 3000)
      } catch (reason) {
        if (cancelled) return
        if (reason instanceof ApiError && [401, 403, 404].includes(reason.status)) {
          setItems([])
          setPage(null)
          cursor.current = null
          lastSequence.current = -1
          trimmedBuffer.current = false
        }
        if (reason instanceof ApiError && reason.status === 422 && cursor.current && !reset) {
          cursor.current = null
          lastSequence.current = -1
          trimmedBuffer.current = false
          setItems([])
          setPage(null)
          await load(true)
          return
        }
        setError(reason instanceof Error ? reason : new Error('Не удалось загрузить журнал.'))
      } finally {
        if (!cancelled) setLoading(false)
      }
    }
    void load()
    return () => {
      cancelled = true
      controller.abort()
      clearTimeout(timer)
    }
  }, [root, stepId, attempt])
  return (
    <div className="pipeline-step-logs">
      {error && <ErrorNotice error={error} retry={() => setAttempt((value) => value + 1)} />}
      {loading && !page ? <Busy /> : null}
      {items.length > 0 && (
        <pre tabIndex={0} aria-label="Журнал шага">
          {items.map((item) => (
            <span key={item.sequence} data-stream={item.stream}>
              {item.text}
            </span>
          ))}
        </pre>
      )}
      {page && !items.length && !error && (
        <p className="secondary">
          {page.unavailableReason
            ? 'Для этой операции журнал шага недоступен.'
            : page.complete
              ? 'Шаг завершился без записей в журнале.'
              : 'Ожидаем записи журнала…'}
        </p>
      )}
      {(page?.truncated || trimmedBuffer.current) && (
        <p className="secondary">
          Показана часть журнала: достигнут лимит хранения или отображения.
        </p>
      )}
      {page?.hasMore && (
        <ControlButton
          type="button"
          disabled={loading}
          onClick={() => setAttempt((value) => value + 1)}
        >
          {loading ? 'Загрузка журнала…' : 'Загрузить ещё'}
        </ControlButton>
      )}
    </div>
  )
}
