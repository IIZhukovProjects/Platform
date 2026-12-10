import { Label } from '@gravity-ui/uikit'
import { ControlButton, ControlInput } from '../../shared/ui/controls'
import { useState } from 'react'
import { useUnit } from 'effector-react'
import { RefreshCw, GitBranch } from 'lucide-react'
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
import {
  Panel,
  KV,
  Status,
  ErrorNotice,
  Busy,
  Table,
  date,
  Field,
  Submit,
  formData,
  useCommand,
} from '../../shared/ui'

export function RepositoryPanel({ application }: { application: Application }) {
  const root = catalogPath('repositories', application.repositoryId),
    session = useUnit($session)
  const repository = useResource<Repository>(root, 10000),
    history = useResource<SyncJob[]>(root + '/syncs', 10000),
    cmd = useCommand(),
    update = useCommand()
  const [force, setForce] = useState(false),
    [editing, setEditing] = useState<Repository | null>(null)
  const accepted = cmd.result as SyncJob | undefined,
    seed = latestSync(history.data ?? [], accepted),
    tracked = useSyncJob(seed),
    job = tracked.job
  const canSync = allows(session, 'project.sync', [application.projectId]),
    canUpdate = allows(session, 'project.update', [application.projectId])
  const jobs = (history.data ?? []).map((j) => (j.id === job?.id ? job : j))
  if (job && !jobs.some((j) => j.id === job.id)) jobs.unshift(job)
  return (
    <>
      <ErrorNotice error={repository.error} retry={repository.reload} />
      {repository.loading && !repository.data ? (
        <Busy />
      ) : (
        repository.data && (
          <Panel title="Репозиторий" action={<Status value={repository.data.syncStatus} />}>
            <KV label="GitHub">
              <a
                className="text-link catalog-repository"
                href={repository.data.url}
                target="_blank"
                rel="noreferrer"
              >
                {repository.data.url.replace('https://github.com/', '')} ↗
              </a>
            </KV>
            <KV label="Ref">
              <span className="mono">{repository.data.ref ?? 'Default branch'}</span>
            </KV>
            <KV label="Последний успешный commit">
              <code className="mono commit" title={repository.data.lastCommit ?? undefined}>
                {repository.data.lastCommit ?? 'Ещё нет'}
              </code>
            </KV>
            <KV label="Последняя синхронизация">{date(repository.data.lastSyncedAt)}</KV>
            <KV label="Последняя проверка">{date(repository.data.lastCheckedAt)}</KV>
            {repository.data.syncError && (
              <ErrorNotice error={new Error(repository.data.syncError)} />
            )}{' '}
            {repository.data.warnings.map((warning, i) => (
              <div key={i} className="notice">
                {warning}
              </div>
            ))}
            <div className="catalog-repo-controls desktop-control">
              {canSync && (
                <form
                  className="row-actions"
                  onSubmit={async (e) => {
                    e.preventDefault()
                    await cmd.run(root + '/sync', {
                      method: 'POST',
                      body: { force },
                    })
                  }}
                >
                  <ControlButton
                    type="submit"
                    className="btn primary"
                    disabled={cmd.busy || (!!job && syncActive(job))}
                  >
                    <RefreshCw className={cmd.busy ? 'spin' : ''} />
                    Обновить репозиторий
                  </ControlButton>
                  <ControlInput
                    type="checkbox"
                    checked={force}
                    onChange={(e) => setForce(e.target.checked)}
                    className="check-field"
                  >
                    Force · без SHA-кеша
                  </ControlInput>
                </form>
              )}
              {canUpdate && (
                <ControlButton
                  type="button"
                  className="btn"
                  onClick={() => {
                    update.reset()
                    setEditing(repository.data!)
                  }}
                >
                  <GitBranch />
                  Изменить ref
                </ControlButton>
              )}
              <ErrorNotice error={cmd.error} retry={repository.reload} widget={false} />
            </div>
            <p className="catalog-note">
              Автопроверка — каждые 10 минут по умолчанию. При неизменном SHA используется кеш;
              Force запускает повторное сканирование.
            </p>
          </Panel>
        )
      )}
      {editing && canUpdate && (
        <Panel
          title="Изменить ref"
          className="desktop-control"
          action={
            <ControlButton className="btn" onClick={() => setEditing(null)}>
              Закрыть
            </ControlButton>
          }
        >
          <form
            className="form"
            onSubmit={async (e) => {
              const d = formData(e)
              const result = await update.run(root, {
                method: 'PATCH',
                revision: editing.revision,
                body: { ref: d.ref.trim() || null },
              })
              if (result) setEditing(null)
            }}
          >
            <Field
              label="Ref"
              hint="Ветка, тег или commit. Пустое поле — default branch. Сохранение запускает синхронизацию."
            >
              <ControlInput autoFocus name="ref" defaultValue={editing.ref ?? ''} maxLength={256} />
            </Field>
            <ErrorNotice
              error={update.error}
              retry={() => {
                void repository.reload()
                setEditing(null)
              }}
            />
            <Submit busy={update.busy} />
          </form>
        </Panel>
      )}
      {job && (
        <Panel title="Последняя задача" action={<Status value={job.status} />}>
          <ErrorNotice error={tracked.error} retry={tracked.reload} />
          <KV label="Результат">{syncOutcome(job)}</KV>
          <KV label="Commit задачи">
            <code className="mono commit">{job.commit ?? '—'}</code>
          </KV>
          <KV label="Запрошена">{date(job.requestedAt)}</KV>
          <KV label="Завершена">{date(job.finishedAt)}</KV>
          {job.error && <ErrorNotice error={new Error(job.error)} />}{' '}
          {job.warnings.map((w, i) => (
            <div className="notice" key={i}>
              {w}
            </div>
          ))}
        </Panel>
      )}
      <Panel
        title="История синхронизации"
        action={
          <Label size="xs" theme="normal">
            Последние 50
          </Label>
        }
      >
        <ErrorNotice error={history.error} retry={history.reload} />
        {history.loading && !history.data ? (
          <Busy />
        ) : (
          <Table
            heads={['Запрошена', 'Режим', 'Статус', 'Результат', 'Commit']}
            rows={jobs.map((j) => [
              <span>
                {date(j.requestedAt)}
                <span className="secondary mono">{j.id}</span>
              </span>,
              j.force ? 'Force' : 'SHA-кеш',
              <Status value={j.status} />,
              <span className="catalog-description">
                {syncOutcome(j)}
                {j.error && <span className="secondary text-red">{j.error}</span>}
                {j.warnings.length > 0 && (
                  <details>
                    <summary>Предупреждения ({j.warnings.length})</summary>
                    {j.warnings.map((w, i) => (
                      <p key={i}>{w}</p>
                    ))}
                  </details>
                )}
              </span>,
              <code className="mono" title={j.commit ?? undefined}>
                {j.commit?.slice(0, 10) ?? '—'}
              </code>,
            ])}
          />
        )}
      </Panel>
    </>
  )
}
