import { useCallback, useEffect, useState, type ReactNode } from 'react'
import { dataPath, type DataResource } from '../../entities/data/types'
import { discardResponse, useResource } from '../../shared/api/model'
import { Busy, Empty, ErrorNotice, useCommand } from '../../shared/ui'

export type Result = {
  columns: { name: string }[]
  rows: unknown[][]
  cursor: string | null
  nextKey: Record<string, unknown> | null
  nextOffset: number | null
  primaryKey: string[]
  editable: boolean
  truncated: boolean
  key: string | null
  type: string | null
  value: unknown
  token: string | null
  ttlMs: number | null
  etag: string | null
  contentBase64: string | null
  contentType: string | null
  size: number | null
  affectedRows: number | null
}
export type Job = { id: string; status: string; error: string | null; resultAvailable: boolean }
export const jobRoot = '/data-access-jobs/'
export const pending = (status?: string) =>
  !status || ['queued', 'running', 'cancel-requested'].includes(status)
export const render = (value: unknown) =>
  typeof value === 'string' ? value : (JSON.stringify(value) ?? '—')

export function useJob(resource: DataResource, limit = 200) {
  const command = useCommand()
  const submit = command.run
  const resourcePath = dataPath('data-resources', resource.id)
  const run = useCallback(
    (action: string, body: unknown = {}) => {
      setOffset(0)
      return submit(resourcePath + '/' + action, { method: 'POST', body }, true)
    },
    [resourcePath, submit],
  )
  const [offset, setOffset] = useState(0)
  const id = (command.result as Job | undefined)?.id
  const path = id ? jobRoot + encodeURIComponent(id) : null
  const [finished, setFinished] = useState<string>()
  const state = useResource<Job>(path, id && id !== finished ? 1200 : 0)
  useEffect(() => {
    if (id && id === state.data?.id && !pending(state.data.status)) setFinished(id)
  }, [id, state.data?.id, state.data?.status])
  const running = Boolean(id) && !state.error && pending(state.data?.status)
  const resultPath =
    path && state.data?.status === 'succeeded' && state.data.resultAvailable
      ? path + '/result?limit=' + limit + '&offset=' + offset
      : null
  const result = useResource<Result>(resultPath)
  useEffect(
    () => () => {
      if (resultPath) discardResponse(resultPath)
    },
    [resultPath],
  )
  return {
    reset: command.reset,
    data: result.data,
    status: state.data?.status,
    error: command.error ?? state.error ?? result.error ?? state.data?.error,
    retry: state.error ? state.reload : result.error ? result.reload : undefined,
    busy: command.busy || running || result.loading,
    setOffset,
    run,
  }
}
type BrowserJob = ReturnType<typeof useJob>

export function JobState({ job }: { job: BrowserJob }) {
  return (
    <>
      <ErrorNotice
        error={typeof job.error === 'string' ? new Error(job.error) : job.error}
        retry={job.retry}
      />
      {job.busy && <Busy />}
    </>
  )
}

export function Grid({
  data,
  action,
  compact = false,
}: {
  data: Result
  action?: (row: unknown[], index: number) => ReactNode
  compact?: boolean
}) {
  if (!data.columns.length)
    return (
      <Empty>
        {data.affectedRows == null ? 'Нет строк' : 'Изменено строк: ' + data.affectedRows}
      </Empty>
    )
  if (!data.rows.length) return <Empty>Нет строк</Empty>
  return (
    <div
      className={'table-wrap data-result-grid' + (compact ? ' postgres-grid' : '')}
      tabIndex={0}
      aria-label="Результаты"
    >
      <table>
        <thead>
          <tr>
            {data.columns.map(({ name }, index) => (
              <th key={index} scope="col">
                {name}
              </th>
            ))}
            {action && <th className="data-grid-action" scope="col" aria-label="Запись" />}
          </tr>
        </thead>
        <tbody>
          {data.rows.map((row, index) => (
            <tr key={index}>
              {row.map((value, column) => (
                <td key={column}>
                  {value == null ? (
                    <span className="secondary">NULL</span>
                  ) : (
                    <span className="data-grid-value">{render(value)}</span>
                  )}
                </td>
              ))}
              {action && <td className="data-grid-action">{action(row, index)}</td>}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  )
}

export function json(input: HTMLTextAreaElement, shape: 'object' | 'array' | 'value') {
  try {
    const value = JSON.parse(input.value)
    const valid =
      shape === 'value' ||
      (shape === 'array'
        ? Array.isArray(value)
        : value && typeof value === 'object' && !Array.isArray(value))
    if (!valid) throw new Error()
    input.setCustomValidity('')
    return value
  } catch {
    input.setCustomValidity(
      shape === 'object'
        ? 'Введите JSON-объект.'
        : shape === 'array'
          ? 'Введите JSON-массив.'
          : 'Введите корректный JSON.',
    )
    input.reportValidity()
  }
}
