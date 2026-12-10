import { ControlInput, ControlTextarea } from '../../shared/ui/controls'
import { useEffect, useState } from 'react'
import { Link } from 'react-router-dom'
import { Route } from 'lucide-react'
import {
  Empty,
  ErrorNotice,
  Field,
  JsonView,
  Panel,
  Submit,
  Table,
  formData,
  useCommand,
} from '../../shared/ui'
import { logsInterval, metricsInterval } from '../../features/observability/model'

const localTime = (value: number) => {
  const d = new Date(value)
  return new Date(value - d.getTimezoneOffset() * 60000).toISOString().slice(0, 16)
}

export function Telemetry({
  root,
  kind,
  traceId,
}: {
  root: string
  kind: 'metrics' | 'logs' | 'traces'
  traceId?: string
}) {
  const [range, setRange] = useState(false),
    [validation, setValidation] = useState<Error | null>(null),
    cmd = useCommand()
  const run = cmd.run
  useEffect(() => {
    if (kind === 'traces' && traceId && /^[a-f0-9]{32}$/.test(traceId))
      void run(root + '/traces/' + traceId)
  }, [kind, traceId, run, root])
  return (
    <Panel
      title={{ metrics: 'Запрос PromQL', logs: 'Запрос LogQL', traces: 'Поиск по Trace ID' }[kind]}
    >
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
            let endpoint: 'metrics' | 'metrics/range' | 'logs' = kind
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
            <ControlInput
              required
              name="traceId"
              defaultValue={traceId}
              pattern="[a-fA-F0-9]{32}"
              maxLength={32}
              placeholder="32 шестнадцатеричных символа"
            />
          </Field>
        ) : (
          <>
            <Field label={kind === 'metrics' ? 'PromQL' : 'LogQL'}>
              <ControlTextarea required maxLength={4096} name="query" rows={3} spellCheck={false} />
            </Field>
            {kind === 'metrics' && (
              <ControlInput
                type="checkbox"
                checked={range}
                onChange={(e) => {
                  setRange(e.target.checked)
                  cmd.reset()
                }}
                className="check-field"
              >
                Запрос за период
              </ControlInput>
            )}
            {(kind === 'logs' || range) && (
              <>
                <div className="obs-columns">
                  <Field label="Начало">
                    <ControlInput
                      required
                      type="datetime-local"
                      name="start"
                      defaultValue={localTime(Date.now() - 1800000)}
                    />
                  </Field>
                  <Field label="Конец">
                    <ControlInput
                      required
                      type="datetime-local"
                      name="end"
                      defaultValue={localTime(Date.now())}
                    />
                  </Field>
                </div>
                {kind === 'logs' ? (
                  <Field label="Лимит записей">
                    <ControlInput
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
                    <ControlInput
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
        <Submit busy={cmd.busy}>
          {kind === 'traces' ? 'Найти трассировку' : 'Выполнить запрос'}
        </Submit>
      </form>
      {cmd.result && <QueryResult result={cmd.result} root={root} kind={kind} />}
    </Panel>
  )
}
function QueryResult({
  result,
  root,
  kind,
}: {
  result: any
  root: string
  kind: 'metrics' | 'logs' | 'traces'
}) {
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
    return <LogResults streams={rows} root={root} />
  return (
    <div className="padded">
      {kind === 'traces' && <h3>Данные трассировки</h3>}
      <JsonView value={result} />
    </div>
  )
}

type LogStream = { stream?: Record<string, string>; values?: [string, string][] }

function traceFromLog(labels: Record<string, string>, message: string) {
  const keys = ['trace_id', 'traceId', 'traceID', 'otel_trace_id', 'otelTraceID']
  for (const key of keys) {
    const value = labels[key]
    if (/^[a-f0-9]{32}$/i.test(value ?? '')) return value.toLowerCase()
  }
  if (message.trimStart().startsWith('{')) {
    try {
      const parsed = JSON.parse(message) as Record<string, unknown>
      for (const key of keys) {
        const value = parsed[key]
        if (typeof value === 'string' && /^[a-f0-9]{32}$/i.test(value)) return value.toLowerCase()
      }
    } catch {
      // Plain text logs can start with a brace.
    }
  }
  return message
    .match(
      /(?:^|\s)(?:trace_id|traceId|traceID|otel_trace_id)=["']?([a-f0-9]{32})(?![a-f0-9])/i,
    )?.[1]
    .toLowerCase()
}

function LogResults({ streams, root }: { streams: LogStream[]; root: string }) {
  const entries = streams
    .flatMap(({ stream = {}, values = [] }) =>
      values.flatMap(([raw, message]) =>
        typeof message === 'string' && /^\d{1,20}$/.test(raw)
          ? [{ timestamp: BigInt(raw), message, stream }]
          : [],
      ),
    )
    .sort((a, b) => (a.timestamp === b.timestamp ? 0 : a.timestamp > b.timestamp ? -1 : 1))
  return entries.length ? (
    <ol className="obs-log-results" aria-label="Результаты LogQL">
      {entries.map(({ timestamp, message, stream }, index) => {
        const trace = traceFromLog(stream, message)
        const time = new Date(Number(timestamp / 1000000n))
        const subject = stream.service_name ?? stream.service ?? stream.job
        return (
          <li key={timestamp.toString() + ':' + index}>
            <div className="obs-log-meta">
              <time dateTime={time.toISOString()}>{time.toLocaleString('ru-RU')}</time>
              {subject && <strong>{subject}</strong>}
              {trace && (
                <Link className="text-link" to={root + '/traces?traceId=' + trace}>
                  <Route size={14} aria-hidden="true" /> Открыть трассировку
                </Link>
              )}
            </div>
            <pre className="obs-log">{message}</pre>
            {Object.keys(stream).length > 0 && (
              <details>
                <summary>Метки записи</summary>
                <JsonView value={stream} />
              </details>
            )}
          </li>
        )
      })}
    </ol>
  ) : (
    <Empty>Нет записей за выбранный период.</Empty>
  )
}
