import { ControlButton, ControlInput, ControlSelect } from '../../shared/ui/controls'
import { useState } from 'react'
import { useUnit } from 'effector-react'
import { $session, allows } from '../../entities/session/model'
import { Link } from 'react-router-dom'
import { secretPath } from '../../entities/secret/types'
import { Plus, Trash2 } from 'lucide-react'
import type { Application, Environment, Service } from '../../entities/catalog/types'
import type { DataCluster, DataResource } from '../../entities/data/types'
import {
  deliveryRoot,
  type DeliveryConfiguration,
  type DeliveryEnvironment,
  type Release,
  type ResourceKind,
  type PlacementMode,
} from '../../entities/delivery/types'
import type { ManagedSecret } from '../../entities/secret/types'
import type { Zone } from '../../entities/observability/types'
import type { ProxyPool } from '../../entities/traffic/types'
import { useResource } from '../../shared/api/model'
import { ApiError } from '../../shared/api/client'
import { Busy, Empty, ErrorNotice, Field, KV, Panel, Submit, useCommand } from '../../shared/ui'
import { HostName, useDeliveryHosts } from './Shared'

const emptyConfiguration: DeliveryConfiguration = {
  hosts: [],
  resources: {},
  secrets: {},
  ingressPoolId: null,
  publicIpIngress: false,
  observabilityZoneId: null,
}
const clusterKinds = { postgres: 'postgresql', s3: 's3', kv: 'kv' }
const resourceKinds = { postgres: 'postgresql-database', s3: 's3-bucket', kv: 'kv-namespace' }
type Row = { id: number; key: string; value: string }
const scopeMatches = (
  binding: ManagedSecret['bindings'][number],
  app: Application,
  env: Environment,
) =>
  binding.projectId === app.projectId &&
  (!binding.applicationId || binding.applicationId === app.id) &&
  (!binding.environmentId || binding.environmentId === env.id)
const initialRows = (record: Record<string, string>) =>
  Object.entries(record).map(([key, value], id) => ({ id, key, value }))
type Option = { id: string; name: string }
function Options({ items, value }: { items: Option[]; value: string }) {
  return (
    <>
      <option value="">Не выбрано</option>
      {value && !items.some((item) => item.id === value) && <option value={value}>{value}</option>}
      {items.map((item) => (
        <option key={item.id} value={item.id}>
          {item.name}
        </option>
      ))}
    </>
  )
}

export function ConfigurationSummary({
  configuration,
  projectId,
}: {
  configuration: DeliveryConfiguration | null
  projectId?: string
}) {
  const session = useUnit($session)
  const canReadSecrets = allows(session, 'secret.read', projectId ? [projectId] : [])
  const hosts = useDeliveryHosts(configuration?.placementMode === 'auto' ? null : '/vps')
  return (
    <Panel title="Настройки окружения">
      {configuration ? (
        <>
          <KV label="VPS">
            <span className="delivery-hosts">
              {configuration.placementMode === 'auto'
                ? 'Автоматический подбор при расчёте плана'
                : configuration.hosts.map((id) => (
                    <HostName key={id} id={id} hosts={hosts.hosts} />
                  ))}
            </span>
          </KV>
          <KV label="Ingress-пул">{configuration.ingressPoolId ?? '—'}</KV>
          <KV label="Публичный вход по IP">
            {configuration.publicIpIngress ? 'Включён' : 'Выключен'}
          </KV>
          <KV label="Observability-зона">{configuration.observabilityZoneId ?? '—'}</KV>
          <KV label="Ресурсы">
            {Object.entries(configuration.resources).map(([key, id]) => (
              <small className="secondary" key={key}>
                {key} → {id}
              </small>
            ))}
          </KV>
          <KV label="Переменные и секреты">
            {Object.entries(configuration.secrets).map(([key, id]) => (
              <small className="secondary" key={key}>
                {key} → {canReadSecrets ? <Link to={secretPath(id)}>{id}</Link> : id}
              </small>
            ))}
          </KV>
        </>
      ) : (
        <Empty>Окружение ещё не настроено</Empty>
      )}
    </Panel>
  )
}

export function ConfigurationEditor({
  application,
  environment,
  state,
  release,
  onReload,
  placementModes,
}: {
  application: Application
  environment: Environment
  state: DeliveryEnvironment
  release?: Release
  placementModes?: PlacementMode[]
  onReload: () => Promise<DeliveryEnvironment | undefined>
}) {
  const root = deliveryRoot(application.id)
  const supportsAuto = placementModes?.includes('auto') ?? false
  const initial = () =>
    state.configuration ?? {
      ...emptyConfiguration,
      ...(supportsAuto ? { placementMode: 'auto' as const } : {}),
    }
  const [draft, setDraft] = useState(initial)
  const automatic = draft.placementMode === 'auto'
  const [revision, setRevision] = useState(state.configurationRevision)
  const [resources, setResources] = useState(() => initialRows(draft.resources))
  const [secrets, setSecrets] = useState(() => initialRows(draft.secrets))
  const [nextRow, setNextRow] = useState(resources.length + secrets.length)
  const [formError, setFormError] = useState('')
  const [reloading, setReloading] = useState(false)
  const [cursor, setCursor] = useState<string | null>(null)
  const hostPath = cursor ? '/vps?cursor=' + encodeURIComponent(cursor) : '/vps'
  const hosts = useDeliveryHosts(automatic ? null : hostPath)
  const clusters = useResource<DataCluster[]>('/data-clusters')
  const catalog = useResource<DataResource[]>('/data-resources')
  const secretCatalog = useResource<ManagedSecret[]>('/secrets')
  const zones = useResource<Zone[]>('/observability/zones')
  const pools = useResource<ProxyPool[]>('/traffic/pools')
  const services = useResource<Service[]>(root + '/services')
  const command = useCommand()
  const saved = command.result as DeliveryEnvironment | undefined
  const failedRevision = command.error instanceof ApiError && command.error.status === 412
  const stale = state.configurationRevision > revision
  const dependencies = new Map<string, ResourceKind>()
  for (const component of Object.values(release?.manifest.components ?? {})) {
    for (const [kind, dependency] of Object.entries(component.resources)) {
      if (!dependency) continue
      dependencies.set(
        dependency.resource + (dependency.database ? '/' + dependency.database : ''),
        kind as ResourceKind,
      )
    }
  }
  const requiredSecrets = Object.entries(
    release?.manifest.environments[environment.kind]?.variables ?? {},
  ).flatMap(([component, variables]) =>
    Object.entries(variables).flatMap(([name, value]) =>
      typeof value === 'string' ? [] : [component + '/' + name],
    ),
  )
  const duplicateKeys = (rows: Row[]) =>
    new Set(rows.map((row) => row.key.trim())).size !== rows.length
  const changeRow = (setter: typeof setResources, row: Row, patch: Partial<Row>) => {
    setter((rows) => rows.map((item) => (item.id === row.id ? { ...item, ...patch } : item)))
    setFormError('')
  }
  const add = (setter: typeof setResources) => {
    setter((rows) => [...rows, { id: nextRow, key: '', value: '' }])
    setNextRow(nextRow + 1)
  }
  const availableResources = (key: string) => {
    const kind = dependencies.get(key)
    return [
      ...(catalog.data ?? []).filter(
        (r) => r.status === 'registered' && (!kind || resourceKinds[kind] === r.kind),
      ),
      ...(clusters.data ?? []).filter(
        (c) =>
          c.management === 'managed' &&
          ['ready', 'registered'].includes(c.phase) &&
          (!kind || clusterKinds[kind] === c.kind) &&
          c.bindings.some((binding) => scopeMatches(binding, application, environment)),
      ),
    ]
  }
  const availableSecrets = (key: string) => {
    const serviceId = services.data?.find((service) => service.key === key.split('/')[0])?.id
    return (secretCatalog.data ?? []).filter(
      (secret) =>
        secret.status === 'active' &&
        secret.bindings.some(
          (binding) =>
            scopeMatches(binding, application, environment) &&
            (!binding.serviceId || binding.serviceId === serviceId),
        ),
    )
  }
  const catalogError =
    hosts.error ||
    clusters.error ||
    catalog.error ||
    secretCatalog.error ||
    zones.error ||
    pools.error ||
    services.error
  const locked = !!state.operationId
  return (
    <Panel
      title="Настройки окружения"
      action={<span className="secondary">Ревизия {state.configurationRevision}</span>}
    >
      <form
        className="form delivery-config"
        onSubmit={async (event) => {
          event.preventDefault()
          if (stale || locked || command.busy || failedRevision) return
          if (duplicateKeys(resources) || duplicateKeys(secrets)) {
            setFormError('Каждый ключ ресурса и сопоставление сервис/ENV должны быть уникальными.')
            return
          }
          const configuration: DeliveryConfiguration = {
            ...draft,
            ...(automatic ? { hosts: [] } : {}),
            resources: Object.fromEntries(
              resources.map((row) => [row.key.trim(), row.value.trim()]),
            ),
            secrets: Object.fromEntries(secrets.map((row) => [row.key.trim(), row.value.trim()])),
          }
          if (
            Object.keys(configuration.resources).some((key) => !key) ||
            Object.keys(configuration.secrets).some(
              (key) => !/^[a-z][a-z0-9_-]*\/[A-Z][A-Z0-9_]{0,127}$/.test(key),
            ) ||
            [
              ...Object.values(configuration.resources),
              ...Object.values(configuration.secrets),
            ].some((value) => !value)
          ) {
            setFormError(
              'Заполните ключи привязок и ID. Для секретов используйте формат сервис/ENV.',
            )
            return
          }
          const result = (await command.run(
            root +
              '/environments/' +
              encodeURIComponent(environment.id) +
              '/delivery-configuration',
            { method: 'PUT', body: { configuration, expectedRevision: revision } },
          )) as DeliveryEnvironment | undefined
          if (result) {
            setRevision(result.configurationRevision)
            void onReload()
          }
        }}
      >
        <ErrorNotice error={catalogError} />
        <ErrorNotice error={command.error} />
        {formError && (
          <p className="delivery-message" role="alert">
            {formError}
          </p>
        )}
        {(stale || failedRevision) && (
          <div className="row-actions">
            <p className="subtitle">
              Конфигурация изменилась. Загрузите актуальную версию перед сохранением.
            </p>
            <ControlButton
              className="btn"
              type="button"
              disabled={reloading}
              onClick={async () => {
                setReloading(true)
                const latest = await onReload()
                setReloading(false)
                if (!latest) return
                const current = latest.configuration ?? {
                  ...emptyConfiguration,
                  ...(supportsAuto ? { placementMode: 'auto' as const } : {}),
                }
                setDraft(current)
                setResources(initialRows(current.resources))
                setSecrets(initialRows(current.secrets))
                setNextRow(
                  Object.keys(current.resources).length + Object.keys(current.secrets).length,
                )
                setRevision(latest.configurationRevision)
                setFormError('')
                command.reset()
              }}
            >
              Загрузить актуальную
            </ControlButton>
          </div>
        )}
        {locked && (
          <p className="subtitle">Изменения доступны после завершения операции окружения.</p>
        )}
        <fieldset disabled={command.busy || locked} className="delivery-fields">
          <legend>Размещение VPS</legend>
          {supportsAuto && (
            <Field label="Выбор серверов">
              <ControlSelect
                value={automatic ? 'auto' : 'manual'}
                onChange={(event) =>
                  setDraft((current) => ({
                    ...current,
                    placementMode: event.target.value as PlacementMode,
                  }))
                }
              >
                <option value="auto">Подобрать автоматически</option>
                <option value="manual">Выбрать вручную</option>
              </ControlSelect>
            </Field>
          )}
          {automatic ? (
            <p className="form-hint">
              Платформа подберёт доступные серверы приложения по ресурсам и правилам размещения.
              Конкретные серверы и распределение реплик появятся в плане выкладки.
            </p>
          ) : (
            <>
              {hosts.loading && !hosts.data && <Busy />}
              <div className="delivery-host-options">
                {[
                  ...new Map(
                    [
                      ...hosts.hosts,
                      ...draft.hosts
                        .filter((id) => !hosts.hosts.some((host) => host.id === id))
                        .map((id) => ({ id, name: id })),
                    ].map((host) => [host.id, host]),
                  ).values(),
                ].map((host) => (
                  <ControlInput
                    type="checkbox"
                    checked={draft.hosts.includes(host.id)}
                    disabled={!draft.hosts.includes(host.id) && draft.hosts.length >= 32}
                    onChange={(event) =>
                      setDraft((current) => ({
                        ...current,
                        hosts: event.target.checked
                          ? [...current.hosts, host.id]
                          : current.hosts.filter((id) => id !== host.id),
                      }))
                    }
                    className="delivery-check"
                    key={host.id}
                  >
                    {host.name}
                  </ControlInput>
                ))}
              </div>
              {hosts.data?.page?.nextCursor && (
                <ControlButton
                  type="button"
                  className="btn"
                  onClick={() => setCursor(hosts.data?.page?.nextCursor ?? null)}
                >
                  Следующие VPS
                </ControlButton>
              )}
              {cursor && (
                <ControlButton type="button" className="btn" onClick={() => setCursor(null)}>
                  К первым VPS
                </ControlButton>
              )}
            </>
          )}
        </fieldset>
        <fieldset disabled={command.busy || locked} className="delivery-fields">
          <legend>Привязки PostgreSQL, S3 и KV</legend>
          <datalist id="delivery-resource-keys">
            {[...dependencies].map(([key, kind]) => (
              <option key={key} value={key} label={kind} />
            ))}
          </datalist>
          {resources.map((row) => (
            <div className="delivery-binding" key={row.id}>
              <Field label="Ключ из манифеста">
                <ControlInput
                  required
                  list="delivery-resource-keys"
                  placeholder="postgres/demo"
                  value={row.key}
                  onChange={(e) => changeRow(setResources, row, { key: e.target.value })}
                />
              </Field>
              <Field label="Ресурс или кластер">
                <ControlSelect
                  required
                  value={row.value}
                  onChange={(e) => changeRow(setResources, row, { value: e.target.value })}
                >
                  <Options items={availableResources(row.key)} value={row.value} />
                </ControlSelect>
              </Field>
              <ControlButton
                className="btn"
                type="button"
                aria-label="Удалить привязку ресурса"
                onClick={() => setResources((rows) => rows.filter((item) => item.id !== row.id))}
              >
                <Trash2 />
              </ControlButton>
            </div>
          ))}
          <ControlButton className="btn" type="button" onClick={() => add(setResources)}>
            <Plus />
            Привязать ресурс
          </ControlButton>
        </fieldset>
        <fieldset disabled={command.busy || locked} className="delivery-fields">
          <legend>Секреты</legend>
          <p className="form-hint">
            Выберите сервис и переменную окружения, в которую будет передан секрет. Можно указать
            переменную вручную, даже если её нет в YAML. Ручная переменная применяется при релизе.
            Сохранение сопоставления не изменяет YAML.
          </p>
          <datalist id="delivery-secret-services">
            {services.data?.map((service) => (
              <option key={service.id} value={service.key} />
            ))}
          </datalist>
          {secrets.map((row) => (
            <div className="delivery-binding delivery-secret-binding" key={row.id}>
              <Field label="Сервис">
                <ControlInput
                  required
                  list="delivery-secret-services"
                  placeholder="api"
                  value={row.key.split('/')[0]}
                  onChange={(e) =>
                    changeRow(setSecrets, row, {
                      key: e.target.value + '/' + row.key.split('/').slice(1).join('/'),
                    })
                  }
                />
              </Field>
              <Field label="Переменная окружения">
                <ControlInput
                  required
                  list={'delivery-secret-variables-' + row.id}
                  aria-label="Переменная окружения"
                  placeholder="API_TOKEN"
                  value={row.key.split('/').slice(1).join('/')}
                  onChange={(e) =>
                    changeRow(setSecrets, row, {
                      key: row.key.split('/')[0] + '/' + e.target.value,
                    })
                  }
                />
                <datalist id={'delivery-secret-variables-' + row.id}>
                  {requiredSecrets
                    .filter((key) => key.split('/')[0] === row.key.split('/')[0])
                    .map((key) => (
                      <option key={key} value={key.split('/')[1]} />
                    ))}
                </datalist>
                {row.key && !requiredSecrets.includes(row.key) && (
                  <small className="form-hint">
                    Переменная добавлена вручную и отсутствует в YAML
                  </small>
                )}
              </Field>
              <Field label="ID секрета">
                <ControlSelect
                  required
                  value={row.value}
                  onChange={(e) => changeRow(setSecrets, row, { value: e.target.value })}
                >
                  <Options
                    items={availableSecrets(row.key).map((s) => ({
                      id: s.id,
                      name: s.name + ' · ' + s.id,
                    }))}
                    value={row.value}
                  />
                </ControlSelect>
              </Field>
              <ControlButton
                className="btn"
                type="button"
                aria-label="Удалить сопоставление секрета"
                onClick={() => setSecrets((rows) => rows.filter((item) => item.id !== row.id))}
              >
                <Trash2 />
              </ControlButton>
            </div>
          ))}
          <ControlButton className="btn" type="button" onClick={() => add(setSecrets)}>
            <Plus />
            Сопоставить секрет
          </ControlButton>
        </fieldset>
        <fieldset disabled={command.busy || locked} className="delivery-fields">
          <legend>Сеть и наблюдаемость</legend>
          <div className="delivery-selectors">
            <Field label="Ingress-пул">
              <ControlSelect
                value={draft.ingressPoolId ?? ''}
                onChange={(e) =>
                  setDraft({
                    ...draft,
                    ingressPoolId: e.target.value || null,
                    publicIpIngress: !!e.target.value && draft.publicIpIngress,
                  })
                }
              >
                <Options
                  items={(pools.data ?? [])
                    .filter((pool) => pool.spec.nodes.length)
                    .map((pool) => ({ id: pool.id, name: pool.spec.name }))}
                  value={draft.ingressPoolId ?? ''}
                />
              </ControlSelect>
            </Field>
            <Field label="Observability-зона">
              <ControlSelect
                value={draft.observabilityZoneId ?? ''}
                onChange={(e) =>
                  setDraft({ ...draft, observabilityZoneId: e.target.value || null })
                }
              >
                <Options items={zones.data ?? []} value={draft.observabilityZoneId ?? ''} />
              </ControlSelect>
            </Field>
          </div>
          <ControlInput
            type="checkbox"
            disabled={!draft.ingressPoolId}
            checked={draft.publicIpIngress}
            onChange={(e) => setDraft({ ...draft, publicIpIngress: e.target.checked })}
            className="delivery-check"
          >
            Публичный вход по IP (HTTP)
          </ControlInput>
        </fieldset>
        <div className="row-actions">
          <Submit
            busy={command.busy}
            disabled={stale || failedRevision || locked || (!automatic && !draft.hosts.length)}
          >
            Сохранить настройки
          </Submit>
          {saved && !stale && (
            <span className="subtitle" role="status">
              Сохранена ревизия {saved.configurationRevision}
            </span>
          )}
        </div>
      </form>
    </Panel>
  )
}
