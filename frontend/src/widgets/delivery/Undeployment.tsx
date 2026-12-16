import { useEffect } from 'react'
import { useNavigate } from 'react-router-dom'
import { Square } from 'lucide-react'
import type { Application, Environment } from '../../entities/catalog/types'
import {
  deliveryRoot,
  deploymentOperationLink,
  type DeliveryEnvironment,
  type DeliveryOperation,
} from '../../entities/delivery/types'
import { ErrorNotice, useCommand } from '../../shared/ui'
import { ControlButton } from '../../shared/ui/controls'
import { confirmAction } from '../../shared/ui/Confirmations'

export function Undeployment({
  application,
  environment,
  state,
  allowed,
}: {
  application: Application
  environment: Environment
  state: DeliveryEnvironment
  allowed: boolean
}) {
  const command = useCommand()
  const navigate = useNavigate()
  const result = command.result as DeliveryOperation | undefined
  useEffect(() => {
    if (result?.id) navigate(deploymentOperationLink(application.id, result.id))
  }, [application.id, navigate, result])
  if (!allowed || !state.active) return null
  const deploymentId = state.active.deploymentId
  return (
    <div>
      <ControlButton
        type="button"
        className="btn danger"
        disabled={command.busy || !!state.operationId || state.needsAttention}
        onClick={async () => {
          if (
            await confirmAction(
              `Снять «${application.name}» (${environment.kind}) с эксплуатации? Приложение станет недоступно: его маршруты, контейнеры и runtime-доступы будут убраны. База данных, секреты и исходники сохранятся.`,
            )
          ) {
            void command.run(
              deliveryRoot(application.id) +
                '/environments/' +
                encodeURIComponent(environment.id) +
                '/undeployments',
              { method: 'POST', body: { expectedRevision: state.revision, deploymentId } },
              'delivery:undeploy:' + environment.id + ':' + state.revision + ':' + deploymentId,
            )
          }
        }}
      >
        <Square size={16} />
        Снять с эксплуатации
      </ControlButton>
      <ErrorNotice error={command.error} />
    </div>
  )
}
