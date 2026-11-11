import { useState } from 'react'
import { Link } from 'react-router-dom'
import { useUnit } from 'effector-react'
import { $session, allows } from '../../entities/session/model'
import { useResource } from '../../shared/api/model'
import { values, type Envelope, type Operation } from '../../shared/api/types'
import { OperationReceipt } from '../../entities/operation/ui'
import {
  Heading,
  Panel,
  Table,
  Status,
  ErrorNotice,
  Busy,
  date,
  useCommand,
  CommandFeedback,
  Field,
  Submit,
  formData,
} from '../../shared/ui'

export function OperationsList({
  vpsId,
  commandsEnabled = false,
}: {
  vpsId?: string
  commandsEnabled?: boolean
}) {
  const session = useUnit($session),
    [status, setStatus] = useState(''),
    [cursor, setCursor] = useState(''),
    [previous, setPrevious] = useState<string[]>([])
  const p = new URLSearchParams({ limit: '25' })
  if (vpsId) p.set('vpsId', vpsId)
  if (status) p.set('status', status)
  if (cursor) p.set('cursor', cursor)
  const query = useResource<Envelope<Operation>>(
    allows(session, 'vps.operations.read', []) ? '/operations?' + p : null,
    3000,
  )
  return (
    <>
      {!vpsId && <Heading title="Операции" subtitle="Действия платформы и результаты выполнения" />}
      <div className="filters">
        <select
          aria-label="Статус операций"
          value={status}
          onChange={(e) => {
            setStatus(e.target.value)
            setCursor('')
            setPrevious([])
          }}
        >
          <option value="">Все статусы</option>
          {['queued', 'running', 'succeeded', 'failed', 'cancelled', 'needs_attention'].map((s) => (
            <option key={s} value={s}>
              {s}
            </option>
          ))}
        </select>
      </div>
      <ErrorNotice error={query.error} retry={query.reload} />
      {!allows(session, 'vps.operations.read', []) ? (
        <div className="empty">Недостаточно прав для просмотра операций.</div>
      ) : (
        <Panel title="История операций">
          {query.loading && !query.data ? (
            <Busy />
          ) : (
            <Table
              heads={['Операция', 'VPS', 'Статус', 'Создана']}
              rows={values(query.data, 'operations').map((o) => [
                <Link className="name" to={'/operations/' + o.id}>
                  {o.kind}
                  <span className="secondary mono">{o.id}</span>
                </Link>,
                <Link className="text-link" to={'/vps/' + o.target.id}>
                  {o.target.id}
                </Link>,
                <Status value={o.status} />,
                date(o.queuedAt),
              ])}
            />
          )}
          <div className="panel-footer">
            <span>Действия VPS</span>
            <span className="row-actions">
              <button
                className="btn"
                disabled={!previous.length}
                onClick={() => {
                  setCursor(previous.at(-1) ?? '')
                  setPrevious(previous.slice(0, -1))
                }}
              >
                Назад
              </button>
              <button
                className="btn"
                disabled={!query.data?.page?.hasMore}
                onClick={() => {
                  setPrevious([...previous, cursor])
                  setCursor(query.data?.page?.nextCursor ?? '')
                }}
              >
                Далее
              </button>
            </span>
          </div>
        </Panel>
      )}
      {vpsId && commandsEnabled && allows(session, 'vps.command', []) && (
        <CommandForm vpsId={vpsId} />
      )}
    </>
  )
}
function CommandForm({ vpsId }: { vpsId: string }) {
  const cmd = useCommand(),
    [error, setError] = useState<unknown>()
  return (
    <div className="desktop-control">
      <Panel title="Выполнить команду">
        <form
          className="form"
          onSubmit={async (e) => {
            const d = formData(e)
            setError(undefined)
            let argv
            try {
              argv = JSON.parse(d.argv)
              if (!Array.isArray(argv) || !argv.length || !argv.every((x) => typeof x === 'string'))
                throw new Error()
            } catch {
              setError(new Error('Укажите argv в виде JSON-массива строк.'))
              return
            }
            await cmd.run(
              '/vps/' + vpsId + '/commands',
              {
                method: 'POST',
                body: {
                  argv,
                  cwd: d.cwd || undefined,
                  timeoutSeconds: Number(d.timeout),
                  maxOutputBytes: 65536,
                },
              },
              true,
            )
          }}
        >
          <Field label="argv" hint="Аргументы передаются без shell-интерпретации.">
            <input name="argv" required placeholder={'["uname", "-a"]'} />
          </Field>
          <Field label="Рабочая директория">
            <input name="cwd" placeholder="/opt" />
          </Field>
          <Field label="Таймаут (секунды)">
            <input name="timeout" type="number" min={1} max={3600} defaultValue={60} required />
          </Field>
          <ErrorNotice error={error} />
          <CommandFeedback command={cmd} />
          <Submit busy={cmd.busy}>Выполнить</Submit>
        </form>
      </Panel>
      <OperationReceipt response={cmd.result} />
    </div>
  )
}
