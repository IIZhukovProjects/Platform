import { JsonEditor } from '../../shared/ui/JsonCode'
import { Dialog } from '@gravity-ui/uikit'
import { ControlButton, ControlInput, ControlTextarea } from '../../shared/ui/controls'
import { useState, type FormEvent, type ReactNode } from 'react'
import {
  Field,
  Submit,
  Panel,
  ErrorNotice,
  formData,
  useCommand,
  validateJson,
} from '../../shared/ui'
import type { Project, Application, Environment, Service } from '../../entities/catalog/types'
import { catalogPath } from '../../entities/catalog/types'

interface FormProps {
  onClose: () => void
  onReload: () => void
}
function Editor({
  title,
  children,
  onClose,
  modal = false,
  busy = false,
}: {
  modal?: boolean
  busy?: boolean
  title: string
  children: ReactNode
  onClose: () => void
}) {
  if (modal)
    return (
      <Dialog
        open
        className="catalog-create-dialog"
        maxWidth="m"
        aria-label={title}
        onOpenChange={(open) => {
          if (!open && !busy) onClose()
        }}
        hasCloseButton={!busy}
        disableEscapeKeyDown={busy}
        disableOutsideClick={busy}
      >
        <Dialog.Header caption={title} />
        <Dialog.Body>{children}</Dialog.Body>
      </Dialog>
    )
  return (
    <Panel
      title={title}
      className="catalog-editor desktop-control"
      action={
        <ControlButton className="btn" type="button" onClick={onClose}>
          Закрыть
        </ControlButton>
      }
    >
      {children}
    </Panel>
  )
}
function Labels({ value = {} }: { value?: Record<string, string> }) {
  return (
    <Field label="Метки" hint="JSON-объект со строковыми значениями.">
      <JsonEditor
        name="labels"
        rows={3}
        defaultValue={JSON.stringify(value, null, 2)}
        onInput={validateJson}
      />
    </Field>
  )
}
function Metadata({ record, description = true }: { record?: Project; description?: boolean }) {
  return (
    <>
      <Field label="Название">
        <ControlInput autoFocus name="name" required maxLength={256} defaultValue={record?.name} />
      </Field>
      <Field
        label="Slug"
        hint={record ? undefined : 'Оставьте пустым при создании для автоматического значения.'}
      >
        <ControlInput
          name="slug"
          required={!!record}
          maxLength={80}
          pattern="[\p{L}\p{N}_\-]+"
          defaultValue={record?.slug}
        />
      </Field>
      {description && (
        <Field label="Описание">
          <ControlTextarea
            name="description"
            maxLength={10000}
            defaultValue={record?.description}
          />
        </Field>
      )}
    </>
  )
}
export function EnvironmentChoices({
  environments = ['prod'],
}: {
  environments?: Environment['kind'][]
}) {
  const [selected, setSelected] = useState(environments)
  return (
    <fieldset>
      <legend>Окружения</legend>
      <div className="row-actions">
        {(['prod', 'test'] as const).map((kind) => (
          <ControlInput
            type="checkbox"
            required={kind === 'prod' && !selected.length}
            name={kind}
            checked={selected.includes(kind)}
            onChange={(e) =>
              setSelected(
                e.target.checked ? [...selected, kind] : selected.filter((k) => k !== kind),
              )
            }
            className="check-field"
            key={kind}
          >
            <span className={'env ' + (kind === 'prod' ? 'prod' : '')}>{kind}</span>
          </ControlInput>
        ))}
      </div>
      {!selected.length && (
        <p className="text-red form-hint" role="alert">
          Выберите хотя бы одно окружение.
        </p>
      )}
    </fieldset>
  )
}
export function ProjectForm({
  record,
  onSaved,
  onClose,
  onReload,
}: FormProps & { record?: Project; onSaved: (project: Project) => void }) {
  const cmd = useCommand()
  return (
    <Editor
      title={record ? 'Изменить проект' : 'Новый проект'}
      onClose={onClose}
      modal
      busy={cmd.busy}
    >
      <form
        className="form"
        onSubmit={async (e) => {
          const d = formData(e)
          const result = await cmd.run(record ? catalogPath('projects', record.id) : '/projects', {
            method: record ? 'PATCH' : 'POST',
            revision: record?.revision,
            body: {
              name: d.name,
              slug: d.slug || undefined,
              description: d.description,
              labels: JSON.parse(d.labels || '{}'),
            },
          })
          if (result) onSaved(result)
        }}
      >
        <Metadata record={record} />
        <Labels value={record?.labels} />
        <ErrorNotice error={cmd.error} retry={onReload} widget={false} />
        <Submit busy={cmd.busy}>{record ? 'Сохранить' : 'Создать проект'}</Submit>
      </form>
    </Editor>
  )
}
function githubValidity(e: FormEvent<HTMLInputElement>) {
  const input = e.currentTarget
  try {
    const u = new URL(input.value)
    const parts = u.pathname.replace(/\/$/, '').split('/').filter(Boolean)
    if (
      u.protocol !== 'https:' ||
      u.hostname !== 'github.com' ||
      u.port ||
      u.username ||
      u.password ||
      u.search ||
      u.hash ||
      parts.length !== 2
    )
      throw new Error()
    input.setCustomValidity('')
  } catch {
    input.setCustomValidity(
      'Укажите HTTPS URL репозитория github.com без query, fragment и данных доступа.',
    )
  }
}
export function ApplicationForm({
  record,
  projectId,
  environments,
  onSaved,
  onClose,
  onReload,
}: FormProps & {
  record?: Application
  projectId: string
  environments?: Environment[]
  onSaved: (app: Application) => void
}) {
  const cmd = useCommand()
  return (
    <Editor
      title={record ? 'Изменить приложение' : 'Новое приложение'}
      onClose={onClose}
      modal
      busy={cmd.busy}
    >
      <form
        className="form"
        onSubmit={async (e) => {
          const d = formData(e)
          const kinds = (['prod', 'test'] as const).filter((k) => d[k] === 'on')
          if (!kinds.length) return
          const body = record
            ? {
                name: d.name,
                slug: d.slug || undefined,
                description: d.description,
                labels: JSON.parse(d.labels || '{}'),
                environments: kinds,
              }
            : {
                name: d.name,
                slug: d.slug || undefined,
                repository: {
                  provider: 'github',
                  url: d.url,
                  ref: d.ref.trim() || null,
                },
                environments: kinds,
              }
          const result = await cmd.run(
            record
              ? catalogPath('applications', record.id)
              : catalogPath('projects', projectId) + '/applications',
            {
              method: record ? 'PATCH' : 'POST',
              revision: record?.revision,
              body,
            },
          )
          if (result) onSaved(result)
        }}
      >
        <Metadata record={record} description={!!record} />
        {!record && (
          <>
            <Field label="GitHub URL">
              <ControlInput
                name="url"
                type="url"
                required
                maxLength={2048}
                onInput={githubValidity}
                placeholder="https://github.com/owner/repository"
              />
            </Field>
            <Field label="Ref" hint="Ветка, тег или commit. Пустое поле — текущая default branch.">
              <ControlInput name="ref" maxLength={256} placeholder="Default branch" />
            </Field>
          </>
        )}
        <EnvironmentChoices environments={environments?.map((e) => e.kind)} />
        {record && <Labels value={record.labels} />}
        <ErrorNotice error={cmd.error} retry={onReload} widget={false} />
        <Submit busy={cmd.busy}>{record ? 'Сохранить' : 'Добавить приложение'}</Submit>
      </form>
    </Editor>
  )
}
function definitionValidity(e: FormEvent<HTMLTextAreaElement>) {
  const input = e.currentTarget
  try {
    const data = JSON.parse(input.value || '{}')
    if (!data || typeof data !== 'object' || Array.isArray(data)) throw new Error()
    input.setCustomValidity('')
  } catch {
    input.setCustomValidity('Введите корректный JSON-объект.')
  }
}
export function ServiceForm({
  record,
  applicationId,
  onSaved,
  onClose,
  onReload,
}: FormProps & {
  record?: Service
  applicationId: string
  onSaved: () => void
}) {
  const cmd = useCommand()
  return (
    <Editor
      title={record ? 'Изменить ручной сервис' : 'Новый ручной сервис'}
      onClose={onClose}
      modal
      busy={cmd.busy}
    >
      <form
        className="form"
        onSubmit={async (e) => {
          const d = formData(e)
          const result = await cmd.run(
            record
              ? catalogPath('services', record.id)
              : catalogPath('applications', applicationId) + '/services',
            {
              method: record ? 'PATCH' : 'POST',
              revision: record?.revision,
              body: {
                key: d.key,
                name: d.name,
                description: d.description,
                sourcePath: d.sourcePath.trim() || null,
                labels: JSON.parse(d.labels || '{}'),
                definition: JSON.parse(d.definition || '{}'),
              },
            },
          )
          if (result) onSaved()
        }}
      >
        <Field label="Ключ сервиса" hint="Уникальный в пределах приложения.">
          <ControlInput autoFocus name="key" required maxLength={256} defaultValue={record?.key} />
        </Field>
        <Field label="Название">
          <ControlInput name="name" required maxLength={256} defaultValue={record?.name} />
        </Field>
        <Field label="Описание">
          <ControlTextarea
            name="description"
            maxLength={10000}
            defaultValue={record?.description}
          />
        </Field>
        <Field label="Путь исходников">
          <ControlInput
            name="sourcePath"
            maxLength={2048}
            defaultValue={record?.sourcePath ?? ''}
          />
        </Field>
        <details className="advanced-fields">
          <summary>Дополнительно</summary>
          <Labels value={record?.labels} />
          <Field label="Определение сервиса" hint="JSON-описание; сохранение ничего не запускает.">
            <JsonEditor
              name="definition"
              rows={6}
              defaultValue={JSON.stringify(record?.definition ?? {}, null, 2)}
              onInput={definitionValidity}
              spellCheck={false}
            />
          </Field>
        </details>
        <ErrorNotice error={cmd.error} retry={onReload} widget={false} />
        <Submit busy={cmd.busy} />
      </form>
    </Editor>
  )
}
