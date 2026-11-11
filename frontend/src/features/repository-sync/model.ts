import { useEffect, useRef, useState } from 'react'
import { useResource, invalidate } from '../../shared/api/model'
import type { SyncJob } from '../../entities/catalog/types'

export const syncActive = (job: Pick<SyncJob, 'status'>) =>
  job.status === 'queued' || job.status === 'running'
export function latestSync(jobs: SyncJob[], accepted?: SyncJob): SyncJob | undefined {
  const candidates = accepted ? [accepted, ...jobs] : jobs
  return candidates.reduce<SyncJob | undefined>(
    (latest, job) =>
      !latest || Date.parse(job.requestedAt) > Date.parse(latest.requestedAt) ? job : latest,
    undefined,
  )
}
export function syncOutcome(job: SyncJob): string {
  if (job.status === 'succeeded')
    return job.changed
      ? job.force
        ? 'Принудительное сканирование завершено'
        : 'Каталог обновлён'
      : 'SHA не изменился · использован кеш'
  if (job.status === 'failed') return 'Синхронизация не выполнена'
  if (job.status === 'superseded') return 'Задача заменена новой'
  return job.status === 'queued' ? 'Ожидает выполнения' : 'Чтение репозитория'
}
// VPS Operation envelopes are deliberately not used for plain catalog SyncJob responses.
export function useSyncJob(seed?: SyncJob) {
  const [interval, setInterval] = useState(0)
  const finished = useRef(new Set<string>())
  const query = useResource<SyncJob>(
    seed ? '/repository-syncs/' + encodeURIComponent(seed.id) : null,
    interval,
  )
  const job = query.data ?? seed
  useEffect(() => {
    setInterval(seed && syncActive(seed) ? 1000 : 0)
  }, [seed?.id, seed?.status])
  useEffect(() => {
    if (!job) return
    if (syncActive(job)) {
      setInterval(1000)
      return
    }
    setInterval(0)
    if (!finished.current.has(job.id)) {
      finished.current.add(job.id)
      invalidate()
    }
  }, [job?.id, job?.status])
  return { ...query, job }
}
