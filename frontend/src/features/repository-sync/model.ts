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
// A terminal history snapshot is already authoritative. Only a job observed
// active by this mounted tracker can cause a completion invalidation.
export class SyncProgress {
  private active = new Set<string>()
  private finished = new Set<string>()
  observe(job: Pick<SyncJob, 'id' | 'status'>) {
    if (syncActive(job)) {
      this.active.add(job.id)
      return false
    }
    if (!this.active.delete(job.id) || this.finished.has(job.id)) return false
    this.finished.add(job.id)
    return true
  }
}
export function useSyncJob(seed?: SyncJob) {
  const [interval, setInterval] = useState(0)
  const progress = useRef(new SyncProgress())
  const query = useResource<SyncJob>(
    seed && syncActive(seed) ? '/repository-syncs/' + encodeURIComponent(seed.id) : null,
    interval,
  )
  const job = seed && query.data?.id === seed.id && syncActive(seed) ? query.data : seed
  useEffect(() => {
    if (seed && syncActive(seed)) progress.current.observe(seed)
    if (!job) return
    setInterval(syncActive(job) ? 1000 : 0)
    if (progress.current.observe(job)) invalidate()
  }, [seed?.id, seed?.status, job?.id, job?.status])
  return { ...query, job }
}
