import { deliveryKinds, deliveryRoot, type DeliveryOperation } from '../../entities/delivery/types'
import { ErrorNotice, useCommand } from '../../shared/ui'
import { confirmAction } from '../../shared/ui/Confirmations'
import { ControlButton } from '../../shared/ui/controls'

export function CancelFailedDelivery({
  operation,
  context,
}: {
  operation: DeliveryOperation
  context?: string
}) {
  const command = useCommand()
  if (operation.canCancel !== true || operation.status !== 'failed') return null
  return (
    <div className="delivery-cancel">
      <ControlButton
        className="btn"
        aria-label={context ? 'Отменить операцию · ' + context : undefined}
        disabled={command.busy || !!command.result}
        onClick={async () => {
          if (
            !(await confirmAction(
              'Перевести операцию «' +
                deliveryKinds[operation.kind] +
                '» в статус «Отменено»? Логи останутся в истории.',
            ))
          )
            return
          void command.run(
            deliveryRoot(operation.applicationId) +
              '/delivery/operations/' +
              encodeURIComponent(operation.id) +
              '/cancel',
            { method: 'POST' },
          )
        }}
      >
        Отменить
      </ControlButton>
      <ErrorNotice error={command.error} />
    </div>
  )
}
