import { Link } from 'react-router-dom'
import { ControlButton, ControlInput, ControlSelect } from '../../shared/ui/controls'
import { useUnit } from 'effector-react'
import { $session, allows } from '../../entities/session/model'
import type { Binding } from '../../entities/secret/types'
import type { Project, Application, Environment, Service } from '../../entities/catalog/types'
import { catalogPath } from '../../entities/catalog/types'
import { useResource } from '../../shared/api/model'
import { ErrorNotice, Field, Busy } from '../../shared/ui'

export function BindingRule({
  value,
  onChange,
  onRemove,
  index,
}: {
  value: Binding
  onChange: (b: Binding) => void
  onRemove: () => void
  index: number
}) {
  const session = useUnit($session)
  const projects = useResource<Project[]>('/projects')
  const apps = useResource<Application[]>(
    value.projectId ? catalogPath('projects', value.projectId) + '/applications' : null,
  )
  const envs = useResource<Environment[]>(
    value.applicationId ? catalogPath('applications', value.applicationId) + '/environments' : null,
  )
  const services = useResource<Service[]>(
    value.applicationId ? catalogPath('applications', value.applicationId) + '/services' : null,
  )
  const available = projects.data?.filter((p) => allows(session, 'project.update', [p.id])) ?? []
  const canReadAtRuntime = Boolean(value.environmentId && value.serviceId)
  return (
    <fieldset className="secret-rule">
      <legend>Правило {index + 1}</legend>
      <div className="secret-rule-grid">
        <Field label="Проект">
          <ControlSelect
            required
            value={value.projectId}
            onChange={(e) => onChange({ projectId: e.target.value })}
          >
            <option value="">Выберите проект</option>
            {available.map((p) => (
              <option key={p.id} value={p.id}>
                {p.name}
              </option>
            ))}
            {value.projectId && !available.some((p) => p.id === value.projectId) && (
              <option value={value.projectId}>{value.projectId} · недоступен</option>
            )}
          </ControlSelect>
        </Field>
        <Field label="Приложение">
          <ControlSelect
            disabled={!value.projectId || apps.loading || !!apps.error}
            value={value.applicationId ?? ''}
            onChange={(e) =>
              onChange({ projectId: value.projectId, applicationId: e.target.value || null })
            }
          >
            <option value="">Любое</option>
            {apps.data?.map((a) => (
              <option key={a.id} value={a.id}>
                {a.name}
              </option>
            ))}
            {value.applicationId &&
              apps.data &&
              !apps.data.some((a) => a.id === value.applicationId) && (
                <option value={value.applicationId}>{value.applicationId} · удалено</option>
              )}
          </ControlSelect>
        </Field>
        <Field label="Окружение">
          <ControlSelect
            disabled={!value.applicationId || envs.loading || !!envs.error}
            value={value.environmentId ?? ''}
            onChange={(e) =>
              onChange({
                ...value,
                environmentId: e.target.value || null,
                runtime: Boolean(e.target.value && value.runtime),
              })
            }
          >
            <option value="">Любое</option>
            {envs.data?.map((a) => (
              <option key={a.id} value={a.id}>
                {a.kind}
              </option>
            ))}
            {value.environmentId &&
              envs.data &&
              !envs.data.some((a) => a.id === value.environmentId) && (
                <option value={value.environmentId}>{value.environmentId} · удалено</option>
              )}
          </ControlSelect>
        </Field>
        <Field label="Сервис">
          <ControlSelect
            disabled={!value.applicationId || services.loading || !!services.error}
            value={value.serviceId ?? ''}
            onChange={(e) =>
              onChange({
                ...value,
                serviceId: e.target.value || null,
                runtime: Boolean(e.target.value && value.runtime),
              })
            }
          >
            <option value="">Любой</option>
            {services.data?.map((a) => (
              <option key={a.id} value={a.id}>
                {a.name}
                {a.discoveryStatus === 'missing' ? ' · missing' : ''}
              </option>
            ))}
            {value.serviceId &&
              services.data &&
              !services.data.some((a) => a.id === value.serviceId) && (
                <option value={value.serviceId}>{value.serviceId} · удалён</option>
              )}
          </ControlSelect>
        </Field>
      </div>
      {canReadAtRuntime && (
        <ControlInput
          type="checkbox"
          checked={value.runtime ?? false}
          onChange={(e) => onChange({ ...value, runtime: e.target.checked })}
          className="secret-runtime-access"
        >
          Сервис может читать секрет во время работы
        </ControlInput>
      )}
      <ErrorNotice error={projects.error || apps.error || envs.error || services.error} />
      {projects.loading && <Busy />}
      <ControlButton className="text-link text-red" type="button" onClick={onRemove}>
        Удалить правило {index + 1}
      </ControlButton>
    </fieldset>
  )
}
export function BindingsEditor({
  value,
  onChange,
}: {
  value: Binding[]
  onChange: (b: Binding[]) => void
}) {
  return (
    <div className="secret-rules">
      <p className="form-hint">
        Внутри правила — все условия вместе. Между правилами — ИЛИ. Без правил — только уровень
        платформы. Эти правила определяют доступ к секрету. Переменная окружения задаётся отдельно в
        настройках окружения приложения, в разделе «Секреты».
      </p>
      {value.map((b, i) => (
        <BindingRule
          key={i}
          index={i}
          value={b}
          onChange={(next) => onChange(value.map((old, j) => (i === j ? next : old)))}
          onRemove={() => onChange(value.filter((_, j) => i !== j))}
        />
      ))}
      <ControlButton
        type="button"
        className="btn"
        disabled={value.length >= 100}
        onClick={() => onChange([...value, { projectId: '' }])}
      >
        Добавить правило
      </ControlButton>
    </div>
  )
}
export function BindingSummary({ binding }: { binding: Binding }) {
  const session = useUnit($session)
  const canRead = allows(session, 'project.read', [binding.projectId])
  const project = useResource<Project>(canRead ? catalogPath('projects', binding.projectId) : null)
  const app = useResource<Application>(
    canRead && binding.applicationId ? catalogPath('applications', binding.applicationId) : null,
  )
  const envs = useResource<Environment[]>(
    canRead && binding.applicationId && binding.environmentId
      ? catalogPath('applications', binding.applicationId) + '/environments'
      : null,
  )
  const services = useResource<Service[]>(
    canRead && binding.applicationId && binding.serviceId
      ? catalogPath('applications', binding.applicationId) + '/services'
      : null,
  )
  return (
    <span className="secret-binding">
      {canRead && project.data ? (
        <Link to={catalogPath('projects', binding.projectId)}>{project.data.name}</Link>
      ) : (
        (project.data?.name ?? binding.projectId)
      )}
      {binding.applicationId && (
        <>
          {' '}
          /{' '}
          {canRead && app.data ? (
            <Link to={catalogPath('applications', binding.applicationId)}>{app.data.name}</Link>
          ) : (
            binding.applicationId
          )}
        </>
      )}
      {binding.environmentId && (
        <>
          {' '}
          / {envs.data?.find((e) => e.id === binding.environmentId)?.kind ?? binding.environmentId}
        </>
      )}
      {binding.serviceId && (
        <>
          {' '}
          /{' '}
          {canRead && app.data && services.data?.some((s) => s.id === binding.serviceId) ? (
            <Link
              to={
                catalogPath('applications', app.data.id) +
                '/services/' +
                encodeURIComponent(binding.serviceId)
              }
            >
              {services.data.find((s) => s.id === binding.serviceId)?.name}
            </Link>
          ) : (
            binding.serviceId
          )}
        </>
      )}
      {binding.runtime && <> · Доступ во время работы</>}
    </span>
  )
}
