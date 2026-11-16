import { useState } from 'react'
import { useUnit } from 'effector-react'
import { $session, allows } from '../../entities/session/model'
import type { Zone } from '../../entities/observability/types'
import { useResource } from '../../shared/api/model'
import {
  Field,
  Panel,
  ErrorNotice,
  Submit,
  Busy,
  Empty,
  JsonView,
  Table,
  formData,
  useCommand,
} from '../../shared/ui'
import { GrafanaLink, useZoneRights } from './Shared'
import { MetricWidgets } from './Widgets'
import { ProjectAlerts } from './Alerts'
import { logsInterval, metricsInterval } from '../../features/observability/model'
const localTime = (value: number) => {
  const d = new Date(value)
  return new Date(value - d.getTimezoneOffset() * 60000).toISOString().slice(0, 16)
}
export function ProjectObservability({ projectId }: { projectId: string }) {
  const session = useUnit($session),
    manage = useZoneRights(),
    canRead = allows(session, 'observability.read', [projectId]),
    canManageAlerts = allows(session, 'observability.alerts.manage', [projectId]),
    canReceiveAlerts = allows(session, 'observability.alerts.receive', [projectId]),
    root = '/projects/' + encodeURIComponent(projectId)
  const assignment = useResource<{
    projectId: string
    zoneId: string | null
    zoneName?: string
    grafanaPublicUrl?: string | null
  }>(canRead ? root + '/observability-zone' : null)
  const zones = useResource<Zone[]>(manage ? '/observability/zones' : null)
  const assign = useCommand(),
    [zoneId, setZoneId] = useState('')
  if (!canRead && (canManageAlerts || canReceiveAlerts))
    return (
      <ProjectAlerts
        key={projectId}
        root={root + '/observability/alerts'}
        manage={canManageAlerts}
        receive={canReceiveAlerts}
      />
    )
  if (!canRead)
    return (
      <Panel>
        <Empty>Нет права observability.read в проекте.</Empty>
      </Panel>
    )
  return (
    <>
      <Panel
        title="Зона наблюдаемости"
        action={<GrafanaLink url={assignment.data?.grafanaPublicUrl} />}
      >
        <div className="form">
          <ErrorNotice error={assignment.error} retry={assignment.reload} />
          {assignment.loading && !assignment.data ? (
            <Busy />
          ) : (
            <p>
              {assignment.data?.zoneId
                ? (assignment.data.zoneName ?? 'Зона назначена')
                : 'Зона не назначена'}
            </p>
          )}
          {manage && assignment.data && !assignment.data.zoneId && (
            <form
              className="form obs-inline-form"
              onSubmit={async (e) => {
                e.preventDefault()
                await assign.run(root + '/observability-zone', { method: 'PUT', body: { zoneId } })
              }}
            >
              <Field label="Зона">
                <select required value={zoneId} onChange={(e) => setZoneId(e.target.value)}>
                  <option value="">Выберите зону</option>
                  {zones.data?.map((z) => (
                    <option key={z.id} value={z.id}>
                      {z.name}
                    </option>
                  ))}
                </select>
              </Field>
              <p className="form-hint">
                Проект закрепляется за одной зоной. API запрещает смену зоны после назначения.
              </p>
              <label className="check-field">
                <input required type="checkbox" />
                Подтверждаю назначение зоны проекту
              </label>
              <ErrorNotice error={zones.error} retry={zones.reload} />
              <ErrorNotice error={assign.error} />
              <Submit busy={assign.busy}>Назначить зону</Submit>
            </form>
          )}
        </div>
      </Panel>
      {assignment.data?.zoneId && (
        <>
          <ProjectAlerts
            key={'alerts-' + projectId}
            root={root + '/observability/alerts'}
            manage={canManageAlerts}
            receive={canReceiveAlerts}
          />
          <MetricWidgets
            key={projectId}
            root={root + '/observability/widgets'}
            manage={allows(session, 'observability.widgets.manage', [projectId])}
          />
          <Telemetry key={projectId} root={root + '/observability'} />
        </>
      )}
    </>
  )
}
function Telemetry({ root }: { root: string }) {
  const [kind, setKind] = useState('metrics'),
    [range, setRange] = useState(false),
    [validation, setValidation] = useState<Error | null>(null),
    cmd = useCommand()
  return (
    <Panel title="Телеметрия проекта">
      <div className="form">
        <Field label="Сигнал">
          <select
            value={kind}
            onChange={(e) => {
              setKind(e.target.value)
              cmd.reset()
              setValidation(null)
            }}
          >
            <option value="metrics">Метрики · PromQL</option>
            <option value="logs">Логи · LogQL</option>
            <option value="traces">Трассировка</option>
          </select>
        </Field>
      </div>
      <form
        key={kind}
        className="form"
        onSubmit={async (e) => {
          const d = formData(e)
          setValidation(null)
          cmd.reset()
          try {
            if (kind === 'traces') {
              await cmd.run(root + '/traces/' + encodeURIComponent(d.traceId.trim().toLowerCase()))
              return
            }
            let body: Record<string, unknown> = { query: d.query }
            let endpoint = kind
            if (kind === 'logs')
              body = { ...body, ...logsInterval(d.start, d.end), limit: Number(d.limit) }
            if (kind === 'metrics' && range) {
              body = { ...body, ...metricsInterval(d.start, d.end, Number(d.step)) }
              endpoint = 'metrics/range'
            }
            await cmd.run(root + '/' + endpoint, { method: 'POST', body })
          } catch (error) {
            setValidation(error as Error)
          }
        }}
      >
        {kind === 'traces' ? (
          <Field label="Trace ID">
            <input
              required
              name="traceId"
              pattern="[a-fA-F0-9]{32}"
              maxLength={32}
              placeholder="32 шестнадцатеричных символа"
            />
          </Field>
        ) : (
          <>
            <Field label={kind === 'metrics' ? 'PromQL' : 'LogQL'}>
              <textarea required maxLength={4096} name="query" rows={3} spellCheck={false} />
            </Field>
            {kind === 'metrics' && (
              <label className="check-field">
                <input
                  type="checkbox"
                  checked={range}
                  onChange={(e) => {
                    setRange(e.target.checked)
                    cmd.reset()
                  }}
                />
                Запрос за период
              </label>
            )}
            {(kind === 'logs' || range) && (
              <>
                <div className="obs-columns">
                  <Field label="Начало">
                    <input
                      required
                      type="datetime-local"
                      name="start"
                      defaultValue={localTime(Date.now() - 1800000)}
                    />
                  </Field>
                  <Field label="Конец">
                    <input
                      required
                      type="datetime-local"
                      name="end"
                      defaultValue={localTime(Date.now())}
                    />
                  </Field>
                </div>
                {kind === 'logs' ? (
                  <Field label="Лимит записей">
                    <input
                      name="limit"
                      type="number"
                      required
                      min={1}
                      max={100}
                      defaultValue={50}
                    />
                  </Field>
                ) : (
                  <Field label="Шаг, секунд">
                    <input
                      name="step"
                      type="number"
                      required
                      min={1}
                      max={86400}
                      defaultValue={60}
                    />
                  </Field>
                )}
              </>
            )}
          </>
        )}
        <ErrorNotice error={validation ?? cmd.error} />
        <Submit busy={cmd.busy}>Выполнить запрос</Submit>
      </form>
      {cmd.result && <QueryResult result={cmd.result} />}
    </Panel>
  )
}
function QueryResult({ result }: { result: any }) {
  const data = result.data,
    rows = data?.result
  if (Array.isArray(rows) && !rows.length) return <Empty>Нет данных за выбранный период.</Empty>
  if (Array.isArray(rows) && ['vector', 'matrix'].includes(data.resultType))
    return (
      <>
        <Table
          heads={['Ряд', 'Время', 'Значение']}
          rows={rows.flatMap((row: any) =>
            (row.values ?? [row.value])
              .filter(Boolean)
              .map((point: any) => [
                JSON.stringify(row.metric ?? {}),
                new Date(Number(point[0]) * 1000).toLocaleString('ru-RU'),
                String(point[1]),
              ]),
          )}
        />
        <details className="padded">
          <summary>Ответ API</summary>
          <JsonView value={result} />
        </details>
      </>
    )
  if (Array.isArray(rows) && data.resultType === 'streams')
    return (
      <Table
        heads={['Поток', 'Время', 'Сообщение']}
        rows={rows.flatMap((row: any) =>
          (row.values ?? []).map((point: any) => [
            JSON.stringify(row.stream ?? {}),
            new Date(Number(BigInt(point[0]) / 1000000n)).toLocaleString('ru-RU'),
            <pre className="obs-log">{point[1]}</pre>,
          ]),
        )}
      />
    )
  return <JsonView value={result} />
}
