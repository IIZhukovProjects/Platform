import { ControlSelect } from './controls'
import { useState } from 'react'
import { useResource } from '../api/model'
import { values, type Envelope, type MetricSeries } from '../api/types'
import { Busy, Empty, ErrorNotice, Panel, bytes, date, percent } from './index'

export function MetricChart({ series: s }: { series: MetricSeries }) {
  const points = s.points,
    valid = points.filter((p): p is [string, number] => p[1] !== null),
    max = ['ratio', 'bool'].includes(s.unit) ? 1 : Math.max(...valid.map((p) => p[1]), 1) * 1.1
  const first = valid[0],
    last = valid.at(-1),
    timeStart = points[0] ? Date.parse(points[0][0]) : 0,
    timeEnd = points.at(-1) ? Date.parse(points.at(-1)![0]) : 1
  const segments: string[] = []
  let segment = ''
  for (const [timestamp, value] of points) {
    if (value === null) {
      if (segment) segments.push(segment)
      segment = ''
      continue
    }
    const x = ((Date.parse(timestamp) - timeStart) / Math.max(timeEnd - timeStart, 1)) * 300,
      y = 90 - (value / max) * 80
    segment += (segment ? ' L' : 'M') + x.toFixed(2) + ',' + y.toFixed(2)
  }
  if (segment) segments.push(segment)
  const names: Record<string, string> = {
    cpu_usage_ratio: 'CPU',
    memory_used_bytes: 'RAM',
    disk_used_bytes: 'Диск',
    database_up: 'Доступность БД',
    database_cpu: 'CPU кластера',
    database_memory: 'Память кластера',
    database_connections: 'Соединения PostgreSQL',
    database_transactions: 'Транзакции PostgreSQL',
    database_engine_memory: 'Память KV',
    database_operations: 'Операции KV',
    ingress_rps: 'HTTP-запросы',
    ingress_connections: 'Активные соединения',
    ingress_healthy_nodes: 'Доступные узлы',
  }
  return (
    <Panel title={names[s.metric] ?? s.metric}>
      <div className="chart">
        <div className="chart-value">{last ? metricValue(s.unit, last[1]) : '—'}</div>
        {valid.length ? (
          <svg
            viewBox="0 0 300 100"
            preserveAspectRatio="none"
            role="img"
            aria-label={names[s.metric] ?? s.metric}
          >
            {segments.map((d, i) => (
              <path key={i} d={d} stroke="#7498df" fill="none" vectorEffect="non-scaling-stroke" />
            ))}
          </svg>
        ) : (
          <Empty>{String(s.missingReason ?? 'Нет измерений')}</Empty>
        )}
        <div className="chart-bottom">
          <span>{first ? date(first[0]) : '—'}</span>
          <span>{last ? date(last[0]) : '—'}</span>
        </div>
      </div>
    </Panel>
  )
}
function metricValue(unit: string, value: number) {
  if (unit === 'ratio') return percent(value)
  if (unit === 'bytes') return bytes(value)
  if (unit === 'bool') return value ? 'Доступна' : 'Недоступна'
  const display = new Intl.NumberFormat('ru', { maximumFractionDigits: 2 }).format(value)
  return display + (unit === 'rate' ? ' / с' : unit === 'cores' ? ' ядр.' : '')
}

export function ResourceMetrics({ path }: { path: string }) {
  const [period, setPeriod] = useState('3600')
  const query = useResource<Envelope<MetricSeries>>(path + '?seconds=' + period, 60_000)
  const series = values(query.data, 'metricSeries')
  return (
    <>
      <Panel
        title="Метрики"
        action={
          <ControlSelect
            aria-label="Период метрик"
            value={period}
            onChange={(event) => setPeriod(event.target.value)}
          >
            <option value="3600">Последний час</option>
            <option value="21600">6 часов</option>
            <option value="86400">24 часа</option>
          </ControlSelect>
        }
      >
        <ErrorNotice error={query.error} retry={query.reload} stale={!!query.data} />
        {query.loading && !query.data && <Busy />}
        {query.data && !series.length && !query.error && (
          <Empty>Нет измерений за выбранный период.</Empty>
        )}
      </Panel>
      {series.length > 0 && (
        <div className="chart-grid">
          {series.map((item) => (
            <MetricChart key={item.id} series={item} />
          ))}
        </div>
      )}
    </>
  )
}
