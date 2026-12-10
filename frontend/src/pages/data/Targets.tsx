import { ControlButton, ControlInput, ControlSelect } from '../../shared/ui/controls'
import { useState } from 'react'
import { useUnit } from 'effector-react'
import { EditorDialog } from '../../shared/ui/EditorDialog'
import { PageBreadcrumb } from '../../shared/ui/PageBreadcrumb'
import { $session, allows } from '../../entities/session/model'
import type { BackupTarget, DataResource, DataCluster } from '../../entities/data/types'
import { dataPath } from '../../entities/data/types'
import { values as list, type Envelope, type Vps } from '../../shared/api/types'
import { useResource } from '../../shared/api/model'
import {
  Heading,
  Panel,
  Table,
  Field,
  Submit,
  ErrorNotice,
  Busy,
  formData,
  useCommand,
} from '../../shared/ui'

export function TargetChoices({
  targets,
  value,
  onChange,
  exclude = [],
  optional = false,
  optionalHint = 'Можно завершить восстановление без настройки будущих бэкапов.',
}: {
  targets: BackupTarget[]
  value: string[]
  onChange: (ids: string[]) => void
  exclude?: string[]
  optional?: boolean
  optionalHint?: string
}) {
  return (
    <fieldset className="backup-choices">
      <legend>Назначения хранения · {value.length}/8</legend>
      {targets
        .filter((t) => t.status === 'active' && !exclude.includes(t.id))
        .map((t) => (
          <ControlInput
            type="checkbox"
            checked={value.includes(t.id)}
            disabled={!value.includes(t.id) && value.length >= 8}
            onChange={(e) =>
              onChange(e.target.checked ? [...value, t.id] : value.filter((id) => id !== t.id))
            }
            className="check-field"
            key={t.id}
          >
            <span>
              {t.name}
              <small className="secondary">
                {t.kind === 'vps' ? 'VPS · ' + t.directory : 'S3 · ' + t.prefix}
              </small>
            </span>
          </ControlInput>
        ))}
      {value
        .filter((id) => !targets.some((t) => t.id === id && t.status === 'active'))
        .map((id) => (
          <ControlInput
            type="checkbox"
            checked
            onChange={() => onChange(value.filter((v) => v !== id))}
            className="check-field"
            key={id}
          >
            <span>{id} · недоступно</span>
          </ControlInput>
        ))}
      {!value.length && (
        <p className="form-hint">{optional ? optionalHint : 'Выберите хотя бы одно назначение.'}</p>
      )}
    </fieldset>
  )
}
export function TargetForm({ onClose }: { onClose: () => void }) {
  const [kind, setKind] = useState<'vps' | 's3'>('vps'),
    cmd = useCommand()
  const vps = useResource<Envelope<Vps>>('/vps'),
    resources = useResource<DataResource[]>('/data-resources'),
    clusters = useResource<DataCluster[]>('/data-clusters')
  const hosts = list(vps.data, 'vps').filter(
    (v) => v.preparationState === 'ready' && v.availability !== 'offline',
  )
  const buckets =
    resources.data?.filter(
      (r) =>
        r.kind === 's3-bucket' &&
        r.status !== 'archived' &&
        r.writeConnectionId &&
        r.readConnectionId &&
        r.allowedActions.includes('data.content.read') &&
        r.allowedActions.includes('data.content.write'),
    ) ?? []
  return (
    <Panel
      title="Новое назначение"
      className="catalog-editor desktop-control"
      action={
        <ControlButton className="btn" onClick={onClose}>
          Закрыть
        </ControlButton>
      }
    >
      <form
        className="form"
        onSubmit={async (e) => {
          const d = formData(e)
          const result = await cmd.run('/backup-targets', {
            method: 'POST',
            body:
              kind === 'vps'
                ? { kind, name: d.name, vpsId: d.vpsId, directory: d.directory }
                : { kind, name: d.name, resourceId: d.resourceId, prefix: d.prefix },
          })
          if (result) onClose()
        }}
      >
        <Field label="Название">
          <ControlInput autoFocus required name="name" maxLength={128} />
        </Field>
        <Field label="Тип">
          <ControlSelect value={kind} onChange={(e) => setKind(e.target.value as 'vps' | 's3')}>
            <option value="vps">Диск VPS</option>
            <option value="s3">S3 bucket</option>
          </ControlSelect>
        </Field>
        {kind === 'vps' ? (
          <>
            <Field label="VPS">
              <ControlSelect name="vpsId" required defaultValue="">
                <option value="" disabled>
                  Выберите ready VPS
                </option>
                {hosts.map((v) => (
                  <option value={v.id} key={v.id}>
                    {v.name}
                  </option>
                ))}
              </ControlSelect>
            </Field>
            <Field
              label="Каталог"
              hint="Подкаталог в data-runtime/backups агента. Буквы, цифры, _ и -."
            >
              <ControlInput
                name="directory"
                defaultValue="platform-backups"
                required
                maxLength={64}
                pattern="[a-zA-Z0-9_\-]+"
              />
            </Field>
            <p className="form-hint">
              VPS самого кластера разрешена. Такой бэкап не защищает от потери этой VPS.
            </p>
            <ErrorNotice error={vps.error} retry={vps.reload} />
          </>
        ) : (
          <>
            <Field label="Bucket resource">
              <ControlSelect name="resourceId" required defaultValue="">
                <option value="" disabled>
                  Выберите существующий bucket
                </option>
                {buckets.map((r) => (
                  <option key={r.id} value={r.id}>
                    {clusters.data?.find((c) => c.id === r.clusterId)?.name ?? r.clusterId} /{' '}
                    {r.name}
                  </option>
                ))}
              </ControlSelect>
            </Field>
            <Field label="Prefix">
              <ControlInput
                name="prefix"
                defaultValue="platform-backups"
                required
                maxLength={512}
                pattern="[a-zA-Z0-9][a-zA-Z0-9_/\-]*"
                onInput={(e) =>
                  e.currentTarget.setCustomValidity(
                    e.currentTarget.value.split('/').some((p) => !p || p === '.' || p === '..')
                      ? 'Prefix не должен содержать пустые части, . или ..'
                      : '',
                  )
                }
              />
            </Field>
            <p className="form-hint">
              Подключение и доступ берутся из write connection bucket. Пароли не требуются.
            </p>
            {!buckets.length && !resources.loading && (
              <p className="form-hint">Нет доступных bucket с read/write connection.</p>
            )}
            <ErrorNotice error={resources.error} retry={resources.reload} />
          </>
        )}
        <ErrorNotice error={cmd.error} />
        <Submit busy={cmd.busy}>Создать назначение</Submit>
      </form>
    </Panel>
  )
}
export function TargetsPage() {
  const session = useUnit($session),
    can = allows(session, 'data.backup-target.manage', []),
    read = can || allows(session, 'data.backup-target.read', []),
    resource = useResource<BackupTarget[]>(read ? '/backup-targets' : null)
  const hosts = useResource<Envelope<Vps>>(read ? '/vps' : null),
    buckets = useResource<DataResource[]>(read ? '/data-resources' : null)
  const [creating, setCreating] = useState(false),
    [archive, setArchive] = useState<BackupTarget | null>(null),
    cmd = useCommand()
  return (
    <>
      <PageBreadcrumb items={[{ label: 'Данные', to: '/data' }]} />
      <Heading
        title="Назначения бэкапов"
        actions={
          <>
            {can && (
              <ControlButton
                className="btn primary desktop-control"
                onClick={() => setCreating(!creating)}
              >
                Создать назначение
              </ControlButton>
            )}
          </>
        }
      />
      {!read ? (
        <Panel>
          <p className="empty">Нет доступа к назначениям хранения.</p>
        </Panel>
      ) : (
        <>
          {creating && <TargetForm onClose={() => setCreating(false)} />}
          <ErrorNotice error={resource.error} retry={resource.reload} />
          <Panel>
            {!resource.data && resource.loading ? (
              <Busy />
            ) : (
              <Table
                heads={['Название', 'Тип', 'Расположение', 'Статус', '']}
                rows={(resource.data ?? []).map((t) => [
                  t.name,
                  t.kind === 'vps' ? 'VPS' : 'S3',
                  t.kind === 'vps'
                    ? `${list(hosts.data, 'vps').find((v) => v.id === t.vpsId)?.name ?? t.vpsId} / ${t.directory}`
                    : `${buckets.data?.find((r) => r.id === t.resourceId)?.name ?? t.resourceId} / ${t.prefix}`,
                  t.status === 'active' ? 'Активно' : 'В архиве',
                  can && t.status === 'active' && (
                    <ControlButton
                      className="text-link desktop-control"
                      onClick={() => {
                        cmd.reset()
                        setArchive(t)
                      }}
                    >
                      Архивировать
                    </ControlButton>
                  ),
                ])}
              />
            )}
          </Panel>

          {archive && (
            <EditorDialog
              title="Архивировать назначение"
              busy={cmd.busy}
              close={() => setArchive(null)}
            >
              <form
                className="form"
                onSubmit={async (e) => {
                  e.preventDefault()
                  if (
                    await cmd.run(dataPath('backup-targets', archive.id), {
                      method: 'DELETE',
                      revision: archive.revision,
                    })
                  )
                    setArchive(null)
                }}
              >
                <p>
                  {archive.name}: сначала отключите использующие его политики и удалите
                  verified-копии. Сервер проверит ограничения.
                </p>
                <ControlInput type="checkbox" required className="check-field">
                  Подтверждаю архивирование назначения
                </ControlInput>
                {cmd.error && (
                  <p className="text-red" role="alert">
                    {cmd.error.message}
                  </p>
                )}
                <div className="row-actions">
                  <Submit busy={cmd.busy}>Архивировать</Submit>
                  <ControlButton type="button" className="btn" onClick={() => setArchive(null)}>
                    Отмена
                  </ControlButton>
                </div>
              </form>
            </EditorDialog>
          )}
        </>
      )}
    </>
  )
}
