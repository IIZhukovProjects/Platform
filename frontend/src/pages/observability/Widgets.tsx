import { confirmAction } from '../../shared/ui/Confirmations'
import {
  ControlButton,
  ControlInput,
  ControlSelect,
  ControlTextarea,
} from '../../shared/ui/controls'
import { useState } from 'react'
import { useResource } from '../../shared/api/model'
import {
  Busy,
  Empty,
  ErrorNotice,
  Field,
  Panel,
  Submit,
  bytes,
  formData,
  percent,
  useCommand,
} from '../../shared/ui'

const units = {
  number: 'Число',
  ratio: 'Доля (0–1)',
  percent: 'Процент',
  bytes: 'Байты',
  seconds: 'Секунды',
}
type Widget = {
  id: string
  title: string
  query: string
  seconds: number
  step: number
  kind: 'line' | 'value'
  unit: keyof typeof units
  revision: number
}
type Series = {
  metric: Record<string, string>
  value?: [number, string]
  values?: [number, string][]
}

function format(value: number, unit: Widget['unit']) {
  if (unit === 'bytes') return bytes(value)
  if (unit === 'ratio') return percent(value)
  return (
    new Intl.NumberFormat('ru', { maximumFractionDigits: 3 }).format(value) +
    (unit === 'percent' ? ' %' : unit === 'seconds' ? ' с' : '')
  )
}

function Result({ widget, path }: { widget: Widget; path: string }) {
  const query = useResource<{ data: { result: Series[] } }>(path + '/result', 30000)
  if (query.error) return <ErrorNotice error={query.error} retry={query.reload} />
  if (!query.data) return <Busy />
  const rows = query.data.data?.result ?? []
  const series = rows
    .map((row) => ({
      title: Object.entries(row.metric ?? {})
        .map(([key, value]) => key + '=' + value)
        .join(' · '),
      points: (row.values ?? (row.value ? [row.value] : []))
        .map(([t, v]) => [t, Number(v)] as const)
        .filter(([t, v]) => Number.isFinite(t) && Number.isFinite(v)),
    }))
    .filter((row) => row.points.length)
  if (!series.length) return <Empty>Нет измерений</Empty>
  let minX = Infinity,
    maxX = -Infinity,
    minY = Infinity,
    maxY = -Infinity
  for (const { points } of series) {
    for (const [x, y] of points) {
      minX = Math.min(minX, x)
      maxX = Math.max(maxX, x)
      minY = Math.min(minY, y)
      maxY = Math.max(maxY, y)
    }
  }
  const spanX = maxX - minX || 1
  const spanY = maxY - minY || 1
  return (
    <div className="chart">
      {widget.kind === 'line' && (
        <svg viewBox="0 0 300 100" preserveAspectRatio="none" role="img" aria-label={widget.title}>
          {series.map(({ points, title }, i) => {
            const stroke = ['#376cd0', '#bd603c', '#218466', '#8058ad'][i % 4]
            const coords = points.map(([x, y]) => [
              5 + ((x - minX) * 290) / spanX,
              92 - ((y - minY) * 82) / spanY,
            ])
            return coords.length === 1 ? (
              <circle key={i} cx={coords[0][0]} cy={coords[0][1]} r="3" fill={stroke}>
                <title>{title}</title>
              </circle>
            ) : (
              <polyline
                key={i}
                points={coords.map((v) => v.join(',')).join(' ')}
                stroke={stroke}
                fill="none"
                vectorEffect="non-scaling-stroke"
              >
                <title>{title}</title>
              </polyline>
            )
          })}
        </svg>
      )}
      {series.map(({ points, title }, i) => (
        <div key={i} title={title}>
          {title && <span className="secondary">{title} · </span>}
          {format(points.at(-1)![1], widget.unit)}
        </div>
      ))}
    </div>
  )
}

function Editor({ root, widget, onClose }: { root: string; widget?: Widget; onClose: () => void }) {
  const command = useCommand()
  const path = widget ? root + '/' + widget.id + '?revision=' + widget.revision : root
  return (
    <form
      className="form"
      onSubmit={async (event) => {
        const data = formData(event)
        const result = await command.run(path, {
          method: widget ? 'PUT' : 'POST',
          body: {
            title: data.title.trim(),
            query: data.query.trim(),
            seconds: Number(data.seconds),
            step: Number(data.step),
            unit: data.unit,
            kind: data.kind,
          },
        })
        if (result) onClose()
      }}
    >
      <Field label="Название">
        <ControlInput name="title" required maxLength={120} defaultValue={widget?.title} />
      </Field>
      <Field label="PromQL">
        <ControlTextarea
          name="query"
          required
          maxLength={4096}
          defaultValue={widget?.query}
          spellCheck={false}
        />
      </Field>
      <div className="form-row">
        <Field label="Период">
          <ControlSelect name="seconds" defaultValue={widget?.seconds ?? 3600}>
            {Object.entries({
              900: '15 минут',
              3600: '1 час',
              21600: '6 часов',
              86400: '24 часа',
            }).map(([value, label]) => (
              <option key={value} value={value}>
                {label}
              </option>
            ))}
          </ControlSelect>
        </Field>
        <Field label="Шаг, секунд">
          <ControlInput
            name="step"
            type="number"
            required
            min={1}
            max={86400}
            defaultValue={widget?.step ?? 120}
          />
        </Field>
      </div>
      <div className="form-row">
        <Field label="Единица">
          <ControlSelect name="unit" defaultValue={widget?.unit ?? 'number'}>
            {Object.entries(units).map(([value, label]) => (
              <option key={value} value={value}>
                {label}
              </option>
            ))}
          </ControlSelect>
        </Field>
        <Field label="Отображение">
          <ControlSelect name="kind" defaultValue={widget?.kind ?? 'line'}>
            <option value="line">График</option>
            <option value="value">Значение</option>
          </ControlSelect>
        </Field>
      </div>
      <ErrorNotice error={command.error} />
      <div className="row-actions">
        <Submit busy={command.busy} />
        <ControlButton type="button" className="btn" onClick={onClose}>
          Отмена
        </ControlButton>
      </div>
    </form>
  )
}
export function MetricWidgets({ root, manage }: { root: string; manage: boolean }) {
  const query = useResource<Widget[]>(root)
  const remove = useCommand()
  const [editor, setEditor] = useState<Widget | 'new'>()
  return (
    <Panel
      title="Метрики проекта"
      action={
        manage && (
          <ControlButton className="btn" type="button" onClick={() => setEditor('new')}>
            Добавить виджет
          </ControlButton>
        )
      }
    >
      <ErrorNotice error={query.error} retry={query.reload} />
      <ErrorNotice error={remove.error} />
      {editor && (
        <Editor
          key={editor === 'new' ? editor : editor.id}
          root={root}
          widget={editor === 'new' ? undefined : editor}
          onClose={() => setEditor(undefined)}
        />
      )}
      {query.loading && !query.data && <Busy />}
      {query.data?.length === 0 && !editor && <Empty>Нет сохранённых виджетов</Empty>}
      <div className="chart-grid">
        {query.data?.map((widget) => (
          <Panel
            key={widget.id}
            title={widget.title}
            action={
              manage && (
                <div className="row-actions">
                  <ControlButton className="btn" type="button" onClick={() => setEditor(widget)}>
                    Изменить
                  </ControlButton>
                  <ControlButton
                    className="btn danger"
                    type="button"
                    disabled={remove.busy}
                    onClick={async () => {
                      if (await confirmAction('Удалить виджет «' + widget.title + '»?'))
                        void remove.run(root + '/' + widget.id + '?revision=' + widget.revision, {
                          method: 'DELETE',
                        })
                    }}
                  >
                    Удалить
                  </ControlButton>
                </div>
              )
            }
          >
            <Result key={widget.revision} widget={widget} path={root + '/' + widget.id} />
          </Panel>
        ))}
      </div>
    </Panel>
  )
}
