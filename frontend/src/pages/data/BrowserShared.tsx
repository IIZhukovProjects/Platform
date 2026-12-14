import type { ColumnDef } from '@gravity-ui/table/tanstack'
import { DataTable } from '../../shared/ui/DataTable'
import { useCallback, useEffect, useState, type ReactNode } from 'react'
import { dataPath, type DataResource } from '../../entities/data/types'
import { discardResponse, useResource } from '../../shared/api/model'
import { isPageAccessError } from '../../shared/api/useCursorPages'
import { Busy, Empty, ErrorNotice, useCommand } from '../../shared/ui'

export type Result = {
  columns: { name: string; typeOid?: number | null }[]
  rows: unknown[][]
  cursor: string | null
  nextKey: Record<string, unknown> | null
  nextOffset: number | null
  nextCursor?: string | null
  paginationMode?: 'keyset' | 'unavailable'
  paginationReason?: string | null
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

const readActions = new Set([
  'introspections',
  'rows',
  'objects/list',
  'objects/preview',
  'keys/scan',
  'keys/read',
])

export function useJob(resource: DataResource, limit = 200, { pauseOnAccessError = false } = {}) {
  const command = useCommand()
  const submit = command.run
  const resourcePath = dataPath('data-resources', resource.id)
  const run = useCallback(
    (action: string, body: unknown = {}) => {
      setOffset(0)
      return submit(
        resourcePath + '/' + action,
        { method: 'POST', body, invalidate: !readActions.has(action) },
        true,
      )
    },
    [resourcePath, submit],
  )
  const [offset, setOffset] = useState(0)
  const id = (command.result as Job | undefined)?.id
  const path = id ? jobRoot + encodeURIComponent(id) : null
  const [finished, setFinished] = useState<string>()
  const state = useResource<Job>(path, id && id !== finished ? 1200 : 0)
  const accessDenied = pauseOnAccessError && isPageAccessError(state.error)
  useEffect(() => {
    if (id && (accessDenied || (id === state.data?.id && !pending(state.data.status))))
      setFinished(id)
  }, [accessDenied, id, state.data?.id, state.data?.status])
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
    id,
    offset,
    data: result.data,
    status: state.data?.status,
    resultAvailable: state.data?.resultAvailable,
    error: command.error ?? state.error ?? result.error ?? state.data?.error,
    retry: state.error
      ? () => {
          if (accessDenied) setFinished(undefined)
          return state.reload()
        }
      : result.error
        ? result.reload
        : undefined,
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
      {job.busy && !job.data && <Busy />}
    </>
  )
}

export function Grid({
  data,
  action,
  compact = false,
  onRowClick,
  footer,
  columnWidths,
}: {
  data: Result
  action?: (row: unknown[], index: number) => ReactNode
  compact?: boolean
  onRowClick?: (row: unknown[], index: number) => void
  footer?: ReactNode
  columnWidths?: number[]
}) {
  if (!data.columns.length)
    return (
      <Empty>
        {data.affectedRows == null ? 'Нет строк' : 'Изменено строк: ' + data.affectedRows}
      </Empty>
    )
  if (!data.rows.length) return <Empty>Нет строк</Empty>
  const columns: ColumnDef<unknown[]>[] = data.columns.map(({ name }, index) => ({
    id: String(index),
    header: name,
    ...(columnWidths && { size: columnWidths[index], minSize: columnWidths[index] }),
    cell: ({ row }) =>
      row.original[index] == null ? (
        <span className="secondary">NULL</span>
      ) : (
        <span className="data-grid-value">{render(row.original[index])}</span>
      ),
  }))
  if (action)
    columns.push({ id: 'action', header: '', cell: ({ row }) => action(row.original, row.index) })
  return (
    <DataTable
      data={data.rows}
      onRowClick={onRowClick}
      columns={columns}
      responsive={false}
      className={'data-result-grid' + (compact ? ' postgres-grid' : '')}
      footer={footer}
    />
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
