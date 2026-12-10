import { ControlButton, ControlInput, ControlSelect } from '../../shared/ui/controls'
import { useState } from 'react'
import { Link } from 'react-router-dom'
import { useUnit } from 'effector-react'
import { $session, allows } from '../../entities/session/model'
import { useResource } from '../../shared/api/model'
import { values, type Envelope, type Operation, type Vps } from '../../shared/api/types'
import { operationStatuses, operationTitle } from '../../entities/operation/labels'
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
  Empty,
  Submit,
  formData,
  validateJson,
} from '../../shared/ui'

import '../../shared/ui/section.css'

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
  const [operationId, setOperationId] = useState('')
  const [serverId, setServerId] = useState('')
  const read = allows(session, 'vps.operations.read', [])
  const hosts = useResource<Envelope<Vps>>(
    !vpsId && allows(session, 'vps.read') ? '/vps?limit=100' : null,
  )
  const servers = values(hosts.data, 'vps')
  const p = new URLSearchParams({ limit: '25', summary: 'true' })
  if (vpsId || serverId) p.set('vpsId', vpsId ?? serverId)
  if (status) p.set('status', status)
  if (cursor) p.set('cursor', cursor)
  const query = useResource<Envelope<Operation>>(read ? '/operations?' + p : null, 15000)
  const operations = values(query.data, 'operations')
  const resetPage = () => {
    setCursor('')
    setPrevious([])
  }
  return (
    <>
      {!vpsId && <Heading title="Операции" />}
      {!read ? (
        <Panel>
          <Empty>Недостаточно прав для просмотра операций.</Empty>
        </Panel>
      ) : (
        <Panel>
          <div className="section-filters">
            <Field label="ID операции">
              <ControlInput
                value={operationId}
                onChange={(event) => setOperationId(event.target.value)}
                onKeyDown={(event) => {
                  if (event.key === 'Enter' && operationId.trim())
                    location.assign('/operations/' + encodeURIComponent(operationId.trim()))
                }}
                placeholder="Введите ID и нажмите Enter"
              />
            </Field>
            <Field label="Статус">
              <ControlSelect
                aria-label="Статус операций"
                value={status}
                onChange={(e) => {
                  setStatus(e.target.value)
                  resetPage()
                }}
              >
                <option value="">Все статусы</option>
                {Object.entries(operationStatuses).map(([value, label]) => (
                  <option key={value} value={value}>
                    {label}
                  </option>
                ))}
              </ControlSelect>
            </Field>
            {servers.length > 0 && (
              <Field label="Сервер">
                <ControlSelect
                  aria-label="Сервер операций"
                  value={serverId}
                  onChange={(e) => {
                    setServerId(e.target.value)
                    resetPage()
                  }}
                >
                  <option value="">Все серверы</option>
                  {servers.map((server) => (
                    <option key={server.id} value={server.id}>
                      {server.name}
                    </option>
                  ))}
                </ControlSelect>
              </Field>
            )}
          </div>
          <ErrorNotice error={query.error} retry={query.reload} stale={!!query.data} />
          {query.loading && !query.data ? (
            <Busy />
          ) : (
            query.data &&
            (operations.length ? (
              <Table
                heads={['Операция', ...(!vpsId ? ['Сервер'] : []), 'Статус', 'Создана']}
                rowKeys={operations.map((operation) => operation.id)}
                rows={operations.map((operation) => {
                  const server = servers.find((item) => item.id === operation.target.id)
                  return [
                    <Link
                      className="text-link"
                      to={'/operations/' + encodeURIComponent(operation.id)}
                    >
                      {operationTitle(operation.kind)}
                      <span className="secondary mono">{operation.id}</span>
                    </Link>,
                    ...(!vpsId
                      ? [
                          server ? (
                            <Link
                              className="text-link"
                              to={'/vps/' + encodeURIComponent(server.id)}
                            >
                              {server.name}
                            </Link>
                          ) : (
                            operation.target.id || '—'
                          ),
                        ]
                      : []),
                    <Status value={operation.status} />,
                    date(operation.queuedAt),
                  ]
                })}
              />
            ) : (
              <Empty>Операций не найдено.</Empty>
            ))
          )}
          {(previous.length > 0 || query.data?.page?.hasMore) && (
            <div className="panel-footer">
              <span>
                {query.data?.page?.total != null
                  ? `Всего: ${query.data.page.total}`
                  : `Страница ${previous.length + 1}`}
              </span>
              <div className="row-actions">
                <ControlButton
                  className="btn"
                  disabled={query.loading || !previous.length}
                  onClick={() => {
                    setCursor(previous.at(-1) ?? '')
                    setPrevious(previous.slice(0, -1))
                  }}
                >
                  Назад
                </ControlButton>
                <ControlButton
                  className="btn"
                  disabled={query.loading || !query.data?.page?.nextCursor}
                  onClick={() => {
                    const next = query.data?.page?.nextCursor
                    if (!next) return
                    setPrevious([...previous, cursor])
                    setCursor(next)
                  }}
                >
                  Далее
                </ControlButton>
              </div>
            </div>
          )}
        </Panel>
      )}
      {vpsId && commandsEnabled && allows(session, 'vps.command', []) && (
        <CommandForm vpsId={vpsId} />
      )}
    </>
  )
}
function CommandForm({ vpsId }: { vpsId: string }) {
  const cmd = useCommand()
  return (
    <div className="desktop-control">
      <Panel title="Выполнить команду">
        <form
          className="form"
          onSubmit={async (e) => {
            const d = formData(e)
            await cmd.run(
              '/vps/' + vpsId + '/commands',
              {
                method: 'POST',
                body: {
                  argv: JSON.parse(d.argv),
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
            <ControlInput
              name="argv"
              required
              onInput={(e) => validateJson(e, 'arguments')}
              placeholder={'["uname", "-a"]'}
            />
          </Field>
          <Field label="Рабочая директория">
            <ControlInput name="cwd" placeholder="/opt" />
          </Field>
          <Field label="Таймаут (секунды)">
            <ControlInput
              name="timeout"
              type="number"
              min={1}
              max={3600}
              defaultValue={60}
              required
            />
          </Field>
          <CommandFeedback command={cmd} />
          <Submit busy={cmd.busy}>Выполнить</Submit>
        </form>
      </Panel>
      <OperationReceipt response={cmd.result} />
    </div>
  )
}
