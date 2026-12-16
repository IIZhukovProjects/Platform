import { Link } from 'react-router-dom'
import { ControlButton, ControlInput, ControlSelect } from '../../shared/ui/controls'
import { useState } from 'react'
import { useUnit } from 'effector-react'
import { $session, allows } from '../../entities/session/model'
import type {
  BackupArtifact,
  BackupTarget,
  DataCluster,
  DeploymentPlan,
  DataNode,
} from '../../entities/data/types'
import { dataPath } from '../../entities/data/types'
import { values as list, type Envelope, type Vps } from '../../shared/api/types'
import { useResource } from '../../shared/api/model'
import {
  Panel,
  Field,
  ErrorNotice,
  Table,
  KV,
  date,
  bytes,
  formData,
  useCommand,
} from '../../shared/ui'
import { TargetChoices } from './Targets'
import { Warnings } from './Shared'
export function RestoreForm({
  backup,
  source,
  targets,
  onClose,
  onApplied,
}: {
  backup: BackupArtifact
  source: DataCluster
  targets: BackupTarget[]
  onClose: () => void
  onApplied: (clusterId: string) => void
}) {
  const session = useUnit($session),
    cmd = useCommand(),
    create = useCommand(),
    apply = useCommand()
  const clusters = useResource<DataCluster[]>('/data-clusters'),
    vps = useResource<Envelope<Vps>>('/vps')
  const [targetId, setTargetId] = useState(''),
    [newCluster, setNewCluster] = useState<DataCluster | null>(null),
    [newName, setNewName] = useState('')
  const [destinations, setDestinations] = useState<string[]>([]),
    [machines, setMachines] = useState<string[]>([]),
    [plan, setPlan] = useState<DeploymentPlan | null>(null)
  const target =
    (clusters.data ?? []).find((c) => c.id === targetId) ??
    (newCluster?.id === targetId ? newCluster : null)
  const nodes = useResource<DataNode[]>(
    targetId ? dataPath('data-clusters', targetId) + '/nodes' : null,
  )
  const available = (clusters.data ?? []).filter(
    (c) =>
      c.kind === source.kind &&
      c.management === 'managed' &&
      ['draft', 'failed', 'stopped'].includes(c.phase),
  )
  const canApprove = allows(session, 'data.placement.approve', [])
  const readyHosts = list(vps.data, 'vps').filter((host) => host.preparationState === 'ready')
  const zones = [
    ...new Set(readyHosts.map((host) => host.labels.zone || host.region?.code || 'unknown')),
  ].sort()
  return (
    <Panel
      title="Восстановление из бэкапа"
      className="catalog-editor desktop-control"
      action={
        <ControlButton className="btn" onClick={onClose}>
          Закрыть
        </ControlButton>
      }
    >
      {!plan ? (
        <>
          <div className="form">
            <p>
              Восстановление создаёт размещение в отдельном управляемом кластере без существующих
              узлов. Исходный кластер не заменяется.
            </p>
            <Field label="Целевой кластер">
              <ControlSelect
                value={targetId}
                onChange={(e) => {
                  setTargetId(e.target.value)
                  setMachines([])
                  cmd.reset()
                }}
              >
                <option value="">Выберите кластер</option>
                {available.map((c) => (
                  <option value={c.id} key={c.id}>
                    {c.name} · {c.profile}
                  </option>
                ))}
                {newCluster && !available.some((c) => c.id === newCluster.id) && (
                  <option value={newCluster.id}>{newCluster.name}</option>
                )}
              </ControlSelect>
            </Field>
            {allows(session, 'data.cluster.create', []) && (
              <div className="backup-new-cluster">
                <Field label="Название нового кластера">
                  <ControlInput
                    value={newName}
                    onChange={(e) => setNewName(e.target.value)}
                    maxLength={128}
                  />
                </Field>
                <ControlButton
                  className="btn"
                  disabled={create.busy || !newName.trim()}
                  onClick={async () => {
                    const result = await create.run('/data-clusters', {
                      method: 'POST',
                      body: {
                        name: newName,
                        kind: source.kind,
                        engine: source.kind === 's3' ? 'garage' : source.engine,
                        management: 'managed',
                        profile: 'single',
                      },
                    })
                    if (result) {
                      setNewCluster(result)
                      setTargetId(result.id)
                      setNewName('')
                      cmd.reset()
                    }
                  }}
                >
                  Создать пустой кластер
                </ControlButton>
                <ErrorNotice error={create.error} />
              </div>
            )}
            <ErrorNotice error={clusters.error} retry={clusters.reload} />
          </div>
          {target && (
            <form
              className="form"
              onSubmit={async (e) => {
                const d = formData(e)
                const result = await cmd.run(dataPath('backups', backup.id) + '/restore-plans', {
                  method: 'POST',
                  body: {
                    targetClusterId: target.id,
                    placement: {
                      vpsIds: machines,
                      zone: d.zone.trim() || null,
                      cpu: Number(d.cpu),
                      memoryBytes: Math.round(Number(d.memory) * 1073741824),
                      diskBytes: Math.round(Number(d.disk) * 1073741824),
                      backupTargetIds: destinations,
                    },
                  },
                })
                if (result) setPlan(result)
              }}
            >
              {!!nodes.data?.length && (
                <p className="notice">
                  У кластера есть существующие узлы. Этот контракт не допускает неявную замену
                  томов; выберите пустой кластер.
                </p>
              )}
              <ErrorNotice error={nodes.error} retry={nodes.reload} />
              <fieldset>
                <legend>VPS размещения</legend>
                <p className="form-hint">
                  Пустой выбор — автоматический подбор сервером. Для single — одна VPS, для
                  HA/replicated — три.
                </p>
                {readyHosts.map((v) => (
                  <ControlInput
                    type="checkbox"
                    checked={machines.includes(v.id)}
                    onChange={(e) =>
                      setMachines(
                        e.target.checked
                          ? [...machines, v.id]
                          : machines.filter((id) => id !== v.id),
                      )
                    }
                    className="check-field"
                    key={v.id}
                  >
                    {v.name}
                  </ControlInput>
                ))}
              </fieldset>
              <ErrorNotice error={vps.error} retry={vps.reload} />
              <Field label="Зона размещения">
                <ControlSelect name="zone">
                  <option value="">Любая доступная зона</option>
                  {zones.map((zone) => (
                    <option key={zone} value={zone}>
                      {zone === 'unknown' ? 'Без указанной зоны' : zone}
                    </option>
                  ))}
                </ControlSelect>
              </Field>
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
              <TargetChoices
                targets={targets}
                value={destinations}
                onChange={setDestinations}
                optional
              />
              <ErrorNotice error={cmd.error} />
              <ControlButton
                className="btn primary"
                type="submit"
                disabled={
                  cmd.busy ||
                  nodes.loading ||
                  !!nodes.error ||
                  !!nodes.data?.length ||
                  machines.length > 3
                }
              >
                {cmd.busy ? 'Подготовка…' : 'Подготовить placement plan'}
              </ControlButton>
            </form>
          )}
        </>
      ) : (
        <form
          className="form"
          onSubmit={async (e) => {
            e.preventDefault()
            const result = await apply.run(
              dataPath('data-placement-plans', plan.id) + '/apply',
              {
                method: 'POST',
                revision: plan.revision,
                body: { specHash: plan.specHash },
              },
              true,
            )
            if (result) onApplied(plan.clusterId)
          }}
        >
          <KV label="Бэкап">{backup.id}</KV>
          <KV label="Целевой кластер">
            {target ? (
              <Link to={'/data/' + encodeURIComponent(plan.clusterId)}>{target.name}</Link>
            ) : (
              plan.clusterId
            )}
          </KV>
          <KV label="План действителен до">{date(plan.expiresAt)}</KV>
          <KV label="Hash">
            <code className="backup-hash">{plan.specHash}</code>
          </KV>
          <Warnings values={plan.warnings} />
          <Table
            heads={['VPS', 'Зона', 'CPU', 'RAM', 'Диск']}
            rows={plan.assignments.map((n) => [
              list(vps.data, 'vps').find((v) => v.id === n.vpsId)?.name ?? n.vpsId,
              n.zone,
              String(n.cpu),
              bytes(n.memoryBytes),
              bytes(n.diskBytes),
            ])}
          />
          <div>
            <strong>Хранилища целевого кластера</strong>
            <ul>
              {plan.backupTargetIds.map((id) => (
                <li key={id}>{targets.find((t) => t.id === id)?.name ?? id}</li>
              ))}
            </ul>
          </div>
          <p className="form-hint">
            Источник выбирает сервер из verified-копий с fallback между VPS и S3.
          </p>
          <ControlInput type="checkbox" required className="check-field">
            Подтверждаю размещение и восстановление, предупреждения прочитаны
          </ControlInput>
          <ErrorNotice error={apply.error} />
          <div className="row-actions">
            <ControlButton
              className="btn primary"
              disabled={!canApprove || apply.busy || Date.parse(plan.expiresAt) <= Date.now()}
              type="submit"
            >
              Подтвердить восстановление
            </ControlButton>
            <ControlButton
              type="button"
              className="btn"
              onClick={() => {
                setPlan(null)
                apply.reset()
                cmd.reset()
              }}
            >
              Пересоздать план
            </ControlButton>
          </div>
          {!canApprove && (
            <p className="form-hint">Для подтверждения требуется data.placement.approve.</p>
          )}
        </form>
      )}
    </Panel>
  )
}
