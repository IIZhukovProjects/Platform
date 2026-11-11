import { createStore } from 'effector'
import { commandFx, clearCache } from '../../shared/api/model'
import { sessionExpired } from '../../shared/api/client'
import type { BackupArtifact, InfrastructureJob } from '../../entities/data/types'
export const jobActive = (status: string) => status === 'queued' || status === 'running'
export const verifiedCopies = (backup: Pick<BackupArtifact, 'copies'>) =>
  Object.entries(backup.copies)
    .filter(([, status]) => status === 'verified')
    .map(([id]) => id)
export const deletingLastCopy = (backup: Pick<BackupArtifact, 'copies'>, targetId: string) =>
  backup.copies[targetId] === 'verified' && verifiedCopies(backup).length === 1
export const canRestore = (backup: Pick<BackupArtifact, 'copies' | 'status'>) =>
  ['ready', 'degraded'].includes(backup.status) && verifiedCopies(backup).length > 0
// The API exposes individual jobs, not a global job listing. Retain accepted job
// metadata for this session so navigating between cluster tabs does not lose polling.
export const $backupJobs = createStore<InfrastructureJob[]>([])
  .on(commandFx.doneData, (jobs, result: unknown) => {
    const job = result as InfrastructureJob | undefined
    if (!job?.id || !job.clusterId || !job.action || !job.status || !job.requestedAt) return jobs
    return [job, ...jobs.filter((j) => j.id !== job.id)].slice(0, 40)
  })
  .reset(clearCache, sessionExpired)

export function backupWarningText(warning: string, targets: { id: string; name: string }[] = []) {
  const colocated =
    /^Backup destination (.+) shares a VPS with data; loss of that VPS can lose both$/.exec(warning)
  if (colocated)
    return `Назначение «${targets.find((t) => t.id === colocated[1])?.name ?? colocated[1]}» находится на VPS с данными. Потеря этой VPS может уничтожить и данные, и бэкап.`
  const messages: Record<string, string> = {
    'Backup destinations share VPS storage and are not independent failure domains':
      'Назначения используют одну VPS и не являются независимыми копиями.',
    'A backup destination is on a data node; it does not protect against loss of that VPS':
      'Бэкап хранится на узле с данными и не защищает от потери этой VPS.',
    'Replicas share a zone; regional failure can affect all nodes':
      'Реплики размещены в одной зоне. Сбой региона может затронуть все узлы.',
    'Asynchronous replication can lose recent writes during failover':
      'При переключении асинхронная репликация может потерять последние записи.',
    'Patroni watchdog uses automatic mode; hardware fencing depends on VPS support':
      'Patroni watchdog работает в автоматическом режиме. Аппаратная изоляция зависит от поддержки VPS.',
    'S3 has no object versioning; backup is a best-effort object archive':
      'S3 без версионирования: бэкап создаётся как best-effort архив объектов.',
  }
  return messages[warning] ?? warning
}
