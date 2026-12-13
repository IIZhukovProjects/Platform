import { Button, Checkbox, Icon, Tooltip } from '@gravity-ui/uikit'
import {
  ArrowsRotateRight,
  Pencil,
  Check,
  Xmark,
  ArrowUpRightFromSquare,
  ChevronDown,
} from '@gravity-ui/icons'
import { ControlInput } from '../../shared/ui/controls'
import { useState } from 'react'
import { useUnit } from 'effector-react'
import { $session, allows } from '../../entities/session/model'
import type { Application, Repository, SyncJob } from '../../entities/catalog/types'
import { catalogPath } from '../../entities/catalog/types'
import {
  useSyncJob,
  latestSync,
  syncOutcome,
  syncActive,
} from '../../features/repository-sync/model'
import { useResource } from '../../shared/api/model'
import { ErrorNotice, Busy, Empty, date, useCommand } from '../../shared/ui'
import { RepositoryStatus, githubCommitLink } from './RepositoryStatus'

const historyLimit = 20

function Commit({ repository, commit }: { repository: Repository; commit?: string | null }) {
  const href = githubCommitLink(repository.url, commit)
  return href ? (
    <a href={href} target="_blank" rel="noopener noreferrer" className="text-link mono">
      {commit?.slice(0, 10)} <Icon data={ArrowUpRightFromSquare} size={12} />
    </a>
  ) : (
    <span className="mono">{commit?.slice(0, 10) ?? '—'}</span>
  )
}
function duration(job: SyncJob) {
  if (!job.finishedAt) return null
  const seconds = Math.max(
    0,
    Math.round((Date.parse(job.finishedAt) - Date.parse(job.requestedAt)) / 1000),
  )
  return Number.isFinite(seconds)
    ? seconds < 60
      ? `${seconds} с`
      : `${Math.floor(seconds / 60)} мин ${seconds % 60} с`
    : null
}
export function RepositoryPanel({ application }: { application: Application }) {
  const root = catalogPath('repositories', application.repositoryId),
    session = useUnit($session)
  const repository = useResource<Repository>(root, 30000),
    history = useResource<SyncJob[]>(root + '/syncs', 30000),
    cmd = useCommand(),
    update = useCommand()
  const [force, setForce] = useState(false),
    [editing, setEditing] = useState<Repository | null>(null),
    [ref, setRef] = useState('')
  const seed = latestSync(history.data ?? [], cmd.result as SyncJob | undefined),
    tracked = useSyncJob(seed),
    job = tracked.job
  const canSync = allows(session, 'project.sync', [application.projectId]),
    canUpdate = allows(session, 'project.update', [application.projectId])
  const jobs = (history.data ?? []).map((item) => (item.id === job?.id ? job : item))
  if (job && !jobs.some((item) => item.id === job.id)) jobs.unshift(job)
  jobs.sort((a, b) => Date.parse(b.requestedAt) - Date.parse(a.requestedAt))
  const repo = repository.data
  return (
    <div className="repository-page">
      <ErrorNotice error={repository.error} retry={repository.reload} stale={!!repo} />
      {!repo ? (
        repository.loading ? (
          <Busy />
        ) : null
      ) : (
        <>
          <section className="repository-summary" aria-label="Параметры репозитория">
            <div className="repository-topline">
              <a
                className="repository-url"
                href={repo.url}
                target="_blank"
                rel="noopener noreferrer"
              >
                {repo.url.replace('https://github.com/', '')}
                <Icon data={ArrowUpRightFromSquare} size={16} />
              </a>
              <div className="repository-actions">
                <RepositoryStatus
                  status={repo.syncStatus}
                  detail={repo.syncError}
                  active={cmd.busy || (!!job && syncActive(job))}
                />
                {canSync && (
                  <Tooltip content="Обновить репозиторий" openDelay={150}>
                    <Button
                      className="desktop-control"
                      view="action"
                      aria-label="Обновить репозиторий"
                      loading={cmd.busy || (!!job && syncActive(job))}
                      onClick={() =>
                        void cmd.run(root + '/sync', { method: 'POST', body: { force } })
                      }
                    >
                      <Icon data={ArrowsRotateRight} size={16} />
                    </Button>
                  </Tooltip>
                )}
              </div>
            </div>
            <dl className="repository-facts">
              <div className="repository-ref">
                <dt>Git ref</dt>
                <dd>
                  {editing ? (
                    <form
                      className="repository-ref-form"
                      onSubmit={async (event) => {
                        event.preventDefault()
                        const result = await update.run(root, {
                          method: 'PATCH',
                          revision: editing.revision,
                          body: { ref: ref.trim() || null },
                        })
                        if (result) {
                          setEditing(null)
                          void repository.reload()
                          void history.reload()
                        }
                      }}
                    >
                      <ControlInput
                        name="ref"
                        aria-label="Git ref"
                        autoFocus
                        value={ref}
                        onChange={(event) => setRef(event.target.value)}
                        maxLength={256}
                        placeholder="Default branch"
                        disabled={update.busy}
                      />
                      <Button
                        view="flat-secondary"
                        type="button"
                        aria-label="Отменить изменение ref"
                        disabled={update.busy}
                        onClick={() => setEditing(null)}
                      >
                        <Icon data={Xmark} size={16} />
                      </Button>
                      <Button
                        view="action"
                        type="submit"
                        aria-label="Сохранить ref"
                        loading={update.busy}
                      >
                        <Icon data={Check} size={16} />
                      </Button>
                    </form>
                  ) : (
                    <>
                      <span className="mono">{repo.ref ?? 'Default branch'}</span>
                      {canUpdate && (
                        <Tooltip content="Изменить ref">
                          <Button
                            className="desktop-control"
                            view="flat-secondary"
                            aria-label="Изменить ref"
                            onClick={() => {
                              update.reset()
                              setEditing(repo)
                              setRef(repo.ref ?? '')
                            }}
                          >
                            <Icon data={Pencil} size={14} />
                          </Button>
                        </Tooltip>
                      )}
                    </>
                  )}
                </dd>
              </div>
              <div>
                <dt>Проверено</dt>
                <dd>{date(repo.lastCheckedAt)}</dd>
              </div>
              <div>
                <dt>Каталог синхронизирован</dt>
                <dd>{date(repo.lastSyncedAt)}</dd>
              </div>
              <div>
                <dt>Последний успешный commit</dt>
                <dd>
                  <Commit repository={repo} commit={repo.lastCommit} />
                </dd>
              </div>
            </dl>
            <ErrorNotice error={cmd.error} retry={repository.reload} widget={false} />
            <ErrorNotice
              error={update.error}
              retry={() => {
                void repository.reload()
                setEditing(null)
              }}
            />
            {repo.syncError && <ErrorNotice error={new Error(repo.syncError)} />}
            {repo.warnings.map((warning, index) => (
              <div className="notice" key={index}>
                {warning}
              </div>
            ))}
            <div className="repository-policy">
              <span>Автопроверка каждые 10 минут · неизменившийся SHA берётся из кеша</span>
              {canSync && (
                <Checkbox className="desktop-control" checked={force} onUpdate={setForce}>
                  Повторное сканирование без кеша
                </Checkbox>
              )}
            </div>
            {editing && (
              <p className="repository-edit-hint">
                Ветка, тег или SHA. Пустое поле — default branch. Сохранение запускает
                синхронизацию.
              </p>
            )}
          </section>
          <section className="repository-history" aria-labelledby="repository-history-title">
            <div className="repository-history-heading">
              <h2 id="repository-history-title">Синхронизации</h2>
              <span className="secondary">Последние {historyLimit}</span>
            </div>
            <ErrorNotice error={tracked.error} retry={tracked.reload} />
            <ErrorNotice error={history.error} retry={history.reload} stale={!!history.data} />
            {history.loading && !history.data ? (
              <Busy />
            ) : jobs.length ? (
              <div>
                {jobs.slice(0, historyLimit).map((item) => (
                  <details className="repository-history-item" key={item.id}>
                    <summary>
                      <RepositoryStatus status={item.status} detail={item.error} />
                      <div className="repository-job-outcome">
                        <span>{syncOutcome(item)}</span>
                        <time dateTime={item.requestedAt}>{date(item.requestedAt)}</time>
                      </div>
                      <span className="repository-job-duration">{duration(item)}</span>
                      <Icon data={ChevronDown} size={14} />
                    </summary>
                    <div className="repository-job-detail">
                      <dl>
                        <div>
                          <dt>Задача</dt>
                          <dd className="mono">{item.id}</dd>
                        </div>
                        <div>
                          <dt>Режим</dt>
                          <dd>
                            {item.force ? 'Повторное сканирование без кеша' : 'Проверка SHA и кеша'}
                          </dd>
                        </div>
                        <div>
                          <dt>Commit</dt>
                          <dd>
                            <Commit repository={repo} commit={item.commit} />
                          </dd>
                        </div>
                        <div>
                          <dt>Завершена</dt>
                          <dd>{item.finishedAt ? date(item.finishedAt) : 'Ещё выполняется'}</dd>
                        </div>
                      </dl>
                      {item.error && <ErrorNotice error={new Error(item.error)} />}
                      {item.warnings.map((warning, index) => (
                        <p className="notice" key={index}>
                          {warning}
                        </p>
                      ))}
                    </div>
                  </details>
                ))}
              </div>
            ) : (
              !history.error && <Empty>Синхронизаций пока нет.</Empty>
            )}
          </section>
        </>
      )}
    </div>
  )
}
