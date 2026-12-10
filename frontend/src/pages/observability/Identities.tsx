import { Button, Dialog, Icon, Label, Switch } from '@gravity-ui/uikit'
import { TrashBin } from '@gravity-ui/icons'
import { useState } from 'react'
import { useUnit } from 'effector-react'
import { $session, allows } from '../../entities/session/model'
import type { Application, Environment, Service } from '../../entities/catalog/types'
import type { Identity } from '../../entities/observability/types'
import { useResource } from '../../shared/api/model'
import { Empty, ErrorNotice, Table, Busy, useCommand } from '../../shared/ui'
export function ObservabilityIdentities({
  application,
  serviceId,
}: {
  application: Application
  serviceId?: string
}) {
  const session = useUnit($session),
    can = allows(session, 'application.deploy', [application.projectId]),
    root = '/applications/' + encodeURIComponent(application.id)
  const query = useResource<Identity[]>(can ? root + '/observability-identities' : null)
  const envs = useResource<Environment[]>(can ? root + '/environments' : null),
    services = useResource<Service[]>(can ? root + '/services' : null)
  const [revoking, setRevoking] = useState<Identity | null>(null),
    [showRevoked, setShowRevoked] = useState(false),
    cmd = useCommand()
  const identities = (query.data ?? []).filter((i) => !serviceId || i.serviceId === serviceId)
  const active = identities.filter((i) => !i.revoked),
    revoked = identities.filter((i) => i.revoked)
  if (!can) return <Empty>Нет права application.deploy в проекте.</Empty>
  return (
    <section className="identity-page">
      <div className="identity-heading">
        <h2>
          Учётные записи <Label size="xs">{active.length}</Label>
        </h2>
        <Switch checked={showRevoked} onUpdate={setShowRevoked}>
          Показать отозванные ({revoked.length})
        </Switch>
      </div>
      <p className="subtitle">
        Доступ сервисов к сбору метрик, логов и трассировок. После отзыва выданный OTLP-ключ
        действует до истечения срока, не более пяти минут.
      </p>
      <ErrorNotice error={query.error} retry={query.reload} stale={!!query.data} />
      {query.loading && !query.data ? (
        <Busy />
      ) : identities.filter((i) => showRevoked || !i.revoked).length ? (
        <Table
          heads={['Сервис / окружение', 'Зона', 'Состояние', '']}
          rows={identities
            .filter((i) => showRevoked || !i.revoked)
            .map((i) => [
              <span>
                {services.data?.find((s) => s.id === i.serviceId)?.name ?? i.serviceId}
                <span className="secondary">
                  {envs.data?.find((e) => e.id === i.environmentId)?.kind ?? i.environmentId}
                </span>
                <code className="secondary mono">{i.id}</code>
              </span>,
              i.zoneId ?? '—',
              <Label size="xs" theme={i.revoked ? 'normal' : 'success'}>
                {i.revoked ? 'Отозвана' : 'Активна'}
              </Label>,
              !i.revoked && (
                <Button
                  view="flat-danger"
                  aria-label={'Отозвать ' + i.id}
                  onClick={() => {
                    cmd.reset()
                    setRevoking(i)
                  }}
                >
                  <Icon data={TrashBin} size={16} />
                </Button>
              ),
            ])}
        />
      ) : (
        !query.error && (
          <Empty>
            {showRevoked ? 'Учётных записей пока нет.' : 'Активных учётных записей нет.'}
          </Empty>
        )
      )}
      <ErrorNotice error={envs.error} />
      <ErrorNotice error={services.error} />
      <Dialog
        open={!!revoking}
        className="identity-revoke-dialog"
        aria-label="Отозвать учётную запись"
        maxWidth="s"
        hasCloseButton={!cmd.busy}
        disableOutsideClick={cmd.busy}
        disableEscapeKeyDown={cmd.busy}
        onOpenChange={(open) => {
          if (!open && !cmd.busy) setRevoking(null)
        }}
      >
        <Dialog.Header caption="Отозвать учётную запись?" />
        <Dialog.Body>
          <p>Новые ключи для этой записи выдаваться не будут.</p>
          <code className="mono">{revoking?.id}</code>
          <ErrorNotice error={cmd.error} />
        </Dialog.Body>
        <Dialog.Footer
          textButtonCancel="Отмена"
          textButtonApply="Отозвать"
          propsButtonApply={{ view: 'outlined-danger' }}
          propsButtonCancel={{ disabled: cmd.busy }}
          loading={cmd.busy}
          onClickButtonCancel={() => setRevoking(null)}
          onClickButtonApply={async () => {
            if (
              revoking &&
              (await cmd.run(
                root + '/observability-identities/' + encodeURIComponent(revoking.id),
                { method: 'DELETE' },
              ))
            ) {
              setRevoking(null)
              void query.reload()
            }
          }}
        />
      </Dialog>
    </section>
  )
}
