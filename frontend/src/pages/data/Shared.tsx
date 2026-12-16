import { Link } from 'react-router-dom'
import { ControlInput } from '../../shared/ui/controls'
import { useEffect, useRef, useState } from 'react'
import { useUnit } from 'effector-react'
import { $session, allows } from '../../entities/session/model'
import { $backupJobs, jobActive, backupWarningText } from '../../features/backups/model'
import { useResource, invalidate } from '../../shared/api/model'
import type { InfrastructureJob, DataCluster, BackupTarget } from '../../entities/data/types'
import { dataPath } from '../../entities/data/types'
import {
  Panel,
  Status,
  ErrorNotice,
  KV,
  date,
  Field,
  Submit,
  formData,
  useCommand,
} from '../../shared/ui'
export function Warnings({
  values,
  targets = [],
}: {
  values?: string[]
  targets?: BackupTarget[]
}) {
  return values?.length ? (
    <div className="notice backup-warnings" role="status">
      <strong>Предупреждения сервера</strong>
      <ul>
        {[...new Set(values)].map((w, i) => (
          <li key={i}>{backupWarningText(w, targets)}</li>
        ))}
      </ul>
    </div>
  ) : null
}
export function InfraReceipt({ initial }: { initial: InfrastructureJob }) {
  const session = useUnit($session),
    resolve = useCommand()
  const cluster = useResource<DataCluster>(dataPath('data-clusters', initial.clusterId))
  const [interval, setInterval] = useState(jobActive(initial.status) ? 1000 : 0)
  const resource = useResource<InfrastructureJob>(dataPath('data-infra-jobs', initial.id), interval)
  const job = resource.data ?? initial,
    finished = useRef(false)
  useEffect(() => {
    if (!jobActive(job.status) && !finished.current) {
      finished.current = true
      setInterval(0)
      invalidate()
    }
  }, [job.status])
  return (
    <div className="backup-job">
      <div className="row-actions">
        <strong>
          {(
            {
              apply: 'Установка кластера',
              decommission: 'Деактивация кластера',
              backup: 'Создание бэкапа',
              restore: 'Восстановление',
              'copy-backup': 'Копирование',
              'delete-backup-copy': 'Удаление копии',
            } as Record<string, string>
          )[job.action] ?? job.action}
        </strong>
        <Status value={job.status} />
      </div>
      {job.action === 'decommission' && (
        <KV label="Кластер">
          {cluster.data ? (
            <Link to={'/data/' + encodeURIComponent(job.clusterId)}>{cluster.data.name}</Link>
          ) : (
            job.clusterId
          )}
        </KV>
      )}
      <KV label="ID">{job.id}</KV>
      <KV label="Запрошена">{date(job.requestedAt)}</KV>
      {job.error &&
        (job.action === 'decommission' ? (
          <p className="text-red" role="alert">
            {job.error}
          </p>
        ) : (
          <ErrorNotice error={new Error(job.error)} />
        ))}
      <ErrorNotice error={resource.error} retry={resource.reload} />
      {job.status === 'outcome-unknown' && (
        <p className="form-hint">
          Исход неизвестен. Проверьте состояние кластера перед повторным запуском.
        </p>
      )}
      {job.status === 'outcome-unknown' &&
        allows(session, 'data.infra.reconcile', []) &&
        cluster.data && (
          <details className="desktop-control">
            <summary>Завершить после ручной проверки</summary>
            <form
              className="form"
              onSubmit={async (e) => {
                const d = formData(e)
                await resolve.run(dataPath('data-infra-jobs', job.id) + '/resolve', {
                  method: 'POST',
                  body: { confirmName: d.confirmName },
                })
              }}
            >
              <p className="form-hint">
                После проверки фактического состояния можно признать задачу незавершённой. Это не
                откатывает действия и не означает успех.
              </p>
              <Field label="Название кластера для подтверждения">
                <ControlInput
                  name="confirmName"
                  required
                  placeholder={cluster.data.name}
                  onInput={(e) =>
                    e.currentTarget.setCustomValidity(
                      e.currentTarget.value === cluster.data?.name
                        ? ''
                        : 'Название должно совпадать',
                    )
                  }
                />
              </Field>
              <ControlInput type="checkbox" required className="check-field">
                Фактическое состояние проверено, оставляю задачу незавершённой
              </ControlInput>
              <ErrorNotice error={resolve.error} />
              <Submit busy={resolve.busy}>Подтвердить проверку</Submit>
            </form>
          </details>
        )}
    </div>
  )
}
export function ClusterJobs({ clusterId }: { clusterId: string }) {
  const jobs = useUnit($backupJobs).filter((j) => j.clusterId === clusterId)
  return jobs.length ? (
    <Panel title="Задачи этой сессии">
      {jobs.slice(0, 8).map((j) => (
        <InfraReceipt key={j.id} initial={j} />
      ))}
    </Panel>
  ) : null
}
