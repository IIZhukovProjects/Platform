import { ControlButton, ControlInput } from '../../shared/ui/controls'
import { useState } from 'react'
import { useUnit } from 'effector-react'
import { $session, allows } from '../../entities/session/model'
import type { Application, Environment, Service } from '../../entities/catalog/types'
import type { Identity } from '../../entities/observability/types'
import { useResource } from '../../shared/api/model'
import { Panel, Empty, ErrorNotice, Table, Busy, Submit, useCommand } from '../../shared/ui'
export function ObservabilityIdentities({ application }: { application: Application }) {
  const session = useUnit($session),
    can = allows(session, 'application.deploy', [application.projectId]),
    root = '/applications/' + encodeURIComponent(application.id)
  const query = useResource<Identity[]>(can ? root + '/observability-identities' : null)
  const envs = useResource<Environment[]>(can ? root + '/environments' : null),
    services = useResource<Service[]>(can ? root + '/services' : null)
  const [revoking, setRevoking] = useState<Identity | null>(null),
    cmd = useCommand()
  if (!can)
    return (
      <Panel>
        <Empty>Нет права application.deploy в проекте.</Empty>
      </Panel>
    )
  return (
    <>
      <Panel title="Сервисные учётные записи observability">
        <p className="form-hint padded">
          После отзыва новые ключи не выдаются. Выданный OTLP-ключ действует до истечения срока, не
          более пяти минут.
        </p>
        <ErrorNotice error={query.error} retry={query.reload} />
        {query.loading && !query.data ? (
          <Busy />
        ) : (
          <Table
            heads={['Учётная запись', 'Окружение', 'Сервис', 'Зона', 'Состояние', '']}
            rows={(query.data ?? []).map((i) => [
              <code>{i.id}</code>,
              envs.data?.find((e) => e.id === i.environmentId)?.kind ?? i.environmentId,
              services.data?.find((s) => s.id === i.serviceId)?.name ?? i.serviceId,
              i.zoneId,
              i.revoked ? 'Отозвана' : 'Активна',
              !i.revoked && (
                <ControlButton
                  className="btn danger"
                  onClick={() => {
                    cmd.reset()
                    setRevoking(i)
                  }}
                >
                  Отозвать
                </ControlButton>
              ),
            ])}
          />
        )}
        <ErrorNotice error={envs.error} />
        <ErrorNotice error={services.error} />
      </Panel>
      {revoking && (
        <Panel title="Отозвать учётную запись">
          <form
            className="form"
            onSubmit={async (e) => {
              e.preventDefault()
              if (
                await cmd.run(
                  root + '/observability-identities/' + encodeURIComponent(revoking.id),
                  { method: 'DELETE' },
                )
              )
                setRevoking(null)
            }}
          >
            <code>{revoking.id}</code>
            <ControlInput type="checkbox" required className="check-field">
              Подтверждаю отзыв учётной записи
            </ControlInput>
            <ErrorNotice error={cmd.error} />
            <div className="row-actions">
              <Submit busy={cmd.busy}>Отозвать</Submit>
              <ControlButton className="btn" type="button" onClick={() => setRevoking(null)}>
                Отмена
              </ControlButton>
            </div>
          </form>
        </Panel>
      )}
    </>
  )
}
