import { useCallback, useEffect, useRef, useState } from 'react'
import type { DataResource } from '../../entities/data/types'
import { ApiError } from '../../shared/api/client'
import { isPageAccessError } from '../../shared/api/useCursorPages'
import { pending as jobPending, useJob, type Result } from './BrowserShared'

type Target = {
  cursor?: string
  after?: NonNullable<Result['nextKey']>
  offset?: number
  jobId?: string
}

function continuation(page: Result, jobId: string, offset: number): Target | undefined {
  if (page.nextOffset != null && page.nextOffset > offset) return { offset: page.nextOffset, jobId }
  if (page.nextCursor) return { cursor: page.nextCursor, jobId }
  if (page.nextKey) return { after: page.nextKey, jobId }
}

export function usePostgresRows({
  resource,
  schema,
  table,
  restart,
  denyAccess,
}: {
  resource: DataResource
  schema: string
  table: string
  restart: () => void
  denyAccess: () => void
}) {
  const job = useJob(resource, 100)
  const { run, setOffset, reset } = job
  const pending = useRef<Target | null>(null)
  const seenKeys = useRef(new Set<string>())
  const [loading, setLoading] = useState(true)
  const [data, setData] = useState<Result>()
  const [following, setFollowing] = useState<Target>()
  const [failure, setFailure] = useState<{ error: Error; target: Target }>()

  const load = useCallback(
    (target: Target) => {
      if (pending.current) return
      pending.current = target
      setLoading(true)
      setFailure(undefined)
      if (target.offset != null) {
        setOffset(target.offset)
      } else {
        void run('rows', {
          schema,
          table,
          limit: 200,
          ...(target.cursor ? { cursor: target.cursor } : {}),
          ...(target.after ? { after: target.after } : {}),
        })
      }
    },
    [run, schema, setOffset, table],
  )

  useEffect(() => load({}), [load])
  useEffect(() => {
    if (job.error instanceof Error && isPageAccessError(job.error)) {
      setFailure({ error: job.error, target: pending.current ?? {} })
      pending.current = null
      setLoading(false)
      setData(undefined)
      setFollowing(undefined)
      reset()
      denyAccess()
      return
    }
    // The existing status poll can recover a submitted job after a temporary GET
    // failure. Resume the same attempt as soon as its result becomes available.
    if (!pending.current && failure && job.id && job.data && !job.error) {
      pending.current = failure.target
      setFailure(undefined)
    }
    const target = pending.current
    if (!target || job.busy) return
    const issue =
      job.error ??
      (job.status && !jobPending(job.status) && (job.status !== 'succeeded' || !job.resultAvailable)
        ? 'Результат просмотра строк недоступен.'
        : undefined)
    if (issue) {
      pending.current = null
      setLoading(false)
      if (issue instanceof ApiError && issue.status === 422 && (target.cursor || target.after)) {
        denyAccess()
        restart()
        return
      }
      setFailure({ error: typeof issue === 'string' ? new Error(issue) : issue, target })
      return
    }
    const page = job.data
    if (!page || !job.id) return
    if (
      target.offset != null
        ? job.id !== target.jobId || job.offset !== target.offset
        : job.id === target.jobId || job.offset !== 0
    )
      return
    if (
      data &&
      (JSON.stringify(data.columns.map(({ name }) => name)) !==
        JSON.stringify(page.columns.map(({ name }) => name)) ||
        JSON.stringify(data.primaryKey) !== JSON.stringify(page.primaryKey))
    ) {
      denyAccess()
      restart()
      return
    }
    const positions = page.primaryKey.map((key) =>
      page.columns.findIndex(({ name }) => name === key),
    )
    const rows = page.rows.filter((row) => {
      if (!positions.length || positions.includes(-1)) return true
      const key = positions.map((position) => row[position])
      // The signed cursor preserves exact large integers. Avoid conflating two
      // distinct keys when their JSON numbers round to the same value in the UI.
      if (
        key.some(
          (value) =>
            typeof value === 'number' && Number.isInteger(value) && !Number.isSafeInteger(value),
        )
      )
        return true
      const identity = JSON.stringify(key)
      if (seenKeys.current.has(identity)) return false
      seenKeys.current.add(identity)
      return true
    })
    const next = rows.length ? continuation(page, job.id, job.offset) : undefined
    const repeatsCursor = target.cursor && target.cursor === next?.cursor
    pending.current = null
    setData({ ...page, rows: [...(data?.rows ?? []), ...rows] })
    setFollowing(repeatsCursor ? undefined : next)
    setLoading(false)
  }, [
    data,
    denyAccess,
    failure,
    job.busy,
    job.data,
    job.error,
    job.id,
    job.offset,
    job.resultAvailable,
    job.status,
    loading,
    reset,
    restart,
  ])

  return {
    data,
    loading,
    error: failure?.error,
    hasMore: !!following,
    loadMore: () => {
      if (following && !failure) load(following)
    },
    retry: () => {
      if (!failure || pending.current) return
      if (isPageAccessError(failure.error)) return restart()
      if (!job.retry && !job.busy && !job.data) return load(failure.target)
      pending.current = failure.target
      setLoading(true)
      setFailure(undefined)
      void job.retry?.()
    },
  }
}
