import {
  ButtonLink,
  ControlButton,
  ControlInput,
  ControlSelect,
  ControlTextarea,
} from '../../shared/ui/controls'
import { useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { useUnit } from 'effector-react'
import type {
  BackupTarget,
  DataCluster,
  DataNode,
  DataResource,
  DeploymentPlan,
} from '../../entities/data/types'
import { dataPath } from '../../entities/data/types'
import { $session, allows } from '../../entities/session/model'
import { useResource } from '../../shared/api/model'
import { values, type Envelope, type Vps } from '../../shared/api/types'
import {
  Busy,
  Empty,
  ErrorNotice,
  Field,
  Heading,
  KV,
  Panel,
  Submit,
  Table,
  bytes,
  date,
  formData,
  useCommand,
} from '../../shared/ui'
import { clusterUrl, DataBreadcrumb } from './Navigation'
import { Warnings } from './Shared'
import { TargetChoices } from './Targets'

const engineOptions = {
  postgresql: {
    label: 'PostgreSQL',
    engine: 'postgresql',
    profile: 'ha',
    profileLabel: 'Высокая доступность',
  },
  s3: {
    label: 'S3 · Garage',
    engine: 'garage',
    profile: 'replicated',
    profileLabel: 'С репликацией',
  },
  kv: {
    label: 'KV · Valkey',
    engine: 'valkey',
    profile: 'ha',
    profileLabel: 'Высокая доступность',
  },
} as const

export function NewClusterPage() {
  const session = useUnit($session)
  const navigate = useNavigate()
  const cmd = useCommand()
  const [kind, setKind] = useState<DataCluster['kind']>('postgresql')
  const [profile, setProfile] = useState<DataCluster['profile']>('single')
  const option = engineOptions[kind]

  return (
    <>
      <DataBreadcrumb items={[{ label: 'Данные', to: '/data' }, { label: 'Новый кластер' }]} />
      <Heading title="Новый кластер" />
      {allows(session, 'data.cluster.create', []) ? (
        <Panel className="catalog-editor">
          <form
            className="form"
            onSubmit={async (event) => {
              const d = formData(event)
              const result = await cmd.run('/data-clusters', {
                method: 'POST',
                body: {
                  name: d.name.trim(),
                  description: d.description.trim(),
                  kind,
                  engine: option.engine,
                  management: 'managed',
                  profile,
                },
              })
              if (result) navigate(clusterUrl(result.id), { replace: true })
            }}
          >
            <Field label="Название">
              <ControlInput name="name" required maxLength={128} pattern=".*\S.*" />
            </Field>
            <Field label="Тип">
              <ControlSelect
                value={kind}
                onChange={(event) => {
                  setKind(event.target.value as DataCluster['kind'])
                  setProfile('single')
                }}
              >
                {Object.entries(engineOptions).map(([value, item]) => (
                  <option key={value} value={value}>
                    {item.label}
                  </option>
                ))}
              </ControlSelect>
            </Field>
            <Field label="Профиль">
              <ControlSelect
                value={profile}
                onChange={(event) => setProfile(event.target.value as DataCluster['profile'])}
              >
                <option value="single">Один узел</option>
                <option value={option.profile}>{option.profileLabel} · 3 узла</option>
              </ControlSelect>
            </Field>
            <Field label="Описание">
              <ControlTextarea name="description" rows={2} maxLength={4096} />
            </Field>
            <p className="form-hint">
              После создания выберите размещение и запустите установку в карточке кластера.
            </p>
            <ErrorNotice error={cmd.error} />
            <div className="row-actions">
              <Submit busy={cmd.busy}>Создать кластер</Submit>
              <ButtonLink className="btn" to="/data">
                Отмена
              </ButtonLink>
            </div>
          </form>
        </Panel>
      ) : (
        <Panel>
          <Empty>Нет права на создание кластера.</Empty>
        </Panel>
      )}
    </>
  )
}

export function ClusterSetup({
  cluster,
  targets,
}: {
  cluster: DataCluster
  targets: BackupTarget[]
}) {
  const path = dataPath('data-clusters', cluster.id)
  const nodes = useResource<DataNode[]>(path + '/nodes')
  const [editing, setEditing] = useState(false)
  if (nodes.data?.length) return null
  return (
    <Panel
      title="Размещение кластера"
      className="catalog-editor desktop-control"
      action={
        nodes.data && (
          <ControlButton className="btn" onClick={() => setEditing(!editing)}>
            {editing ? 'Закрыть' : 'Настроить размещение'}
          </ControlButton>
        )
      }
    >
      <ErrorNotice error={nodes.error} retry={nodes.reload} />
      {nodes.loading && !nodes.data ? (
        <Busy />
      ) : editing && nodes.data ? (
        <PlacementForm cluster={cluster} targets={targets} onApplied={() => setEditing(false)} />
      ) : (
        nodes.data && <Empty>У этого кластера пока нет узлов.</Empty>
      )}
    </Panel>
  )
}

function PlacementForm({
  cluster,
  targets,
  onApplied,
}: {
  cluster: DataCluster
  targets: BackupTarget[]
  onApplied: () => void
}) {
  const session = useUnit($session)
  const vpsRead = allows(session, 'vps.read')
  const vps = useResource<Envelope<Vps>>(vpsRead ? '/vps' : null)
  const resources = useResource<DataResource[]>(
    targets.some((t) => t.kind === 's3') ? '/data-resources' : null,
  )
  const hosts = values(vps.data, 'vps')
  const ready = hosts.filter((host) => host.preparationState === 'ready')
  const [machines, setMachines] = useState<string[]>([])
  const [destinations, setDestinations] = useState<string[]>([])
  const [plan, setPlan] = useState<DeploymentPlan | null>(null)
  const request = useCommand()
  const apply = useCommand()
  const count = cluster.profile === 'single' ? 1 : 3
  const canApply = allows(session, 'data.placement.approve', [])
  const availableTargets = targets.filter(
    (t) =>
      t.kind === 'vps' ||
      resources.data?.some(
        (r) =>
          r.id === t.resourceId &&
          r.clusterId !== cluster.id &&
          r.status !== 'archived' &&
          r.writeConnectionId,
      ),
  )
  const expired = plan && Date.parse(plan.expiresAt) <= Date.now()

  return (
    <>
      <form
        style={plan ? { display: 'none' } : undefined}
        className="form"
        onSubmit={async (event) => {
          const d = formData(event)
          const result = await request.run(
            dataPath('data-clusters', cluster.id) + '/placement-plans',
            {
              method: 'POST',
              body: {
                vpsIds: machines,
                cpu: Number(d.cpu),
                memoryBytes: Math.round(Number(d.memory) * 1073741824),
                diskBytes: Math.round(Number(d.disk) * 1073741824),
                backupTargetIds: destinations,
              },
            },
          )
          if (result) {
            apply.reset()
            setPlan(result)
          }
        }}
      >
        {vpsRead && (
          <fieldset className="backup-choices">
            <legend>
              VPS · {machines.length}/{count}
            </legend>
            <p className="form-hint">
              Выберите {count === 1 ? 'одну VPS' : 'три VPS'} или оставьте автоматический подбор.
            </p>
            {ready.map((host) => (
              <ControlInput
                type="checkbox"
                checked={machines.includes(host.id)}
                disabled={!machines.includes(host.id) && machines.length >= count}
                onChange={(event) =>
                  setMachines(
                    event.target.checked
                      ? [...machines, host.id]
                      : machines.filter((id) => id !== host.id),
                  )
                }
                className="check-field"
                key={host.id}
              >
                {host.name}
              </ControlInput>
            ))}
            <ErrorNotice error={vps.error} retry={vps.reload} />
          </fieldset>
        )}
        <div className="backup-sizing">
          <Field label="CPU на узел">
            <ControlInput
              name="cpu"
              type="number"
              required
              min={0.25}
              max={64}
              step={0.25}
              defaultValue={1}
            />
          </Field>
          <Field label="RAM, ГиБ">
            <ControlInput
              name="memory"
              type="number"
              required
              min={0.125}
              step={0.125}
              defaultValue={1}
            />
          </Field>
          <Field label="Диск, ГиБ">
            <ControlInput name="disk" type="number" required min={1} defaultValue={10} />
          </Field>
        </div>
        {availableTargets.some((t) => t.status === 'active') && (
          <TargetChoices
            targets={availableTargets}
            value={destinations}
            onChange={setDestinations}
            optional
            optionalHint="Назначения можно добавить позже при настройке бэкапов."
          />
        )}
        <ErrorNotice error={resources.error} retry={resources.reload} />
        {request.error && (
          <p className="text-red" role="alert">
            {request.error.message}
          </p>
        )}
        <ControlButton
          className="btn primary"
          disabled={request.busy || (machines.length > 0 && machines.length !== count)}
          type="submit"
        >
          {request.busy ? 'Расчёт…' : 'Рассчитать план'}
        </ControlButton>
      </form>
      {plan && (
        <form
          className="form"
          onSubmit={async (event) => {
            event.preventDefault()
            if (!canApply) return
            const result = await apply.run(
              dataPath('data-placement-plans', plan.id) + '/apply',
              {
                method: 'POST',
                revision: plan.revision,
                body: { specHash: plan.specHash },
              },
              true,
            )
            if (result) onApplied()
          }}
        >
          <KV label="План действителен до">{date(plan.expiresAt)}</KV>
          <Table
            heads={['VPS', 'Зона', 'CPU', 'RAM', 'Диск']}
            rows={plan.assignments.map((node) => [
              hosts.find((host) => host.id === node.vpsId)?.name ?? node.vpsId,
              node.zone,
              String(node.cpu),
              bytes(node.memoryBytes),
              bytes(node.diskBytes),
            ])}
          />
          {plan.backupTargetIds.length > 0 && (
            <KV label="Назначения бэкапов">
              {plan.backupTargetIds
                .map((id) => targets.find((t) => t.id === id)?.name ?? id)
                .join(', ')}
            </KV>
          )}
          <Warnings values={plan.warnings} targets={targets} />
          {canApply && (
            <ControlInput type="checkbox" required className="check-field">
              Подтверждаю размещение
            </ControlInput>
          )}
          {!canApply && (
            <p className="form-hint">Для запуска требуется право подтверждать размещение.</p>
          )}
          {expired && (
            <p className="text-red">Срок действия плана истёк. Рассчитайте его заново.</p>
          )}
          {apply.error && (
            <p className="text-red" role="alert">
              {apply.error.message}
            </p>
          )}
          <div className="row-actions">
            {canApply && (
              <ControlButton
                className="btn primary"
                type="submit"
                disabled={apply.busy || Boolean(expired)}
              >
                Запустить установку
              </ControlButton>
            )}
            <ControlButton
              className="btn"
              type="button"
              disabled={apply.busy}
              onClick={() => setPlan(null)}
            >
              Изменить размещение
            </ControlButton>
          </div>
        </form>
      )}
    </>
  )
}
