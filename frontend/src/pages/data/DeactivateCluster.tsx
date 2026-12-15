import { ModalSurface, type ModalHandle } from '../../shared/ui/ModalSurface'
import { ControlButton, ControlInput } from '../../shared/ui/controls'
import { useEffect, useRef, useState } from 'react'
import { InfraReceipt } from './Shared'
import { useResource } from '../../shared/api/model'
import type { DataCluster, InfrastructureJob } from '../../entities/data/types'
import { dataPath } from '../../entities/data/types'
import { ApiError } from '../../shared/api/client'
import { Field, useCommand } from '../../shared/ui'

const messages: Record<string, string> = {
  'Cluster operation requires inspection before decommission':
    'Деактивация не началась. Результат предыдущей операции неизвестен. Администратору нужно проверить состояние кластера и подтвердить результат. Затем обновите список и повторите деактивацию.',
  'Cluster decommission already in progress': 'Деактивация уже запущена. Обновите список.',
  'Cluster is already archived': 'Кластер уже архивирован.',
  'Cluster operation in progress': 'Дождитесь завершения текущей операции и обновите список.',
  'Archive dependent resources first': 'Сначала архивируйте ресурсы этого кластера.',
  'Archive backup destinations before removing their S3 resource':
    'Сначала перенесите или архивируйте назначения бэкапов, использующие этот кластер.',
  'Move or archive active S3 backup destinations before stopping their cluster':
    'Сначала перенесите или архивируйте назначения бэкапов, использующие этот кластер.',
  'Cluster confirmation or revision does not match':
    'Кластер изменился. Обновите список и подтвердите деактивацию заново.',
  'Resource changed; reload before editing':
    'Кластер изменился. Обновите список и подтвердите деактивацию заново.',
}

export function DeactivateCluster({
  cluster,
  onClose,
  onRefresh,
}: {
  cluster: DataCluster
  onClose: () => void
  onRefresh: () => void
}) {
  const dialog = useRef<ModalHandle>(null)
  const cmd = useCommand()
  const [confirmation, setConfirmation] = useState('')
  const managed = cluster.management === 'managed'
  const error = cmd.error
  const needsRefresh = error instanceof ApiError && [409, 412].includes(error.status)

  const blockerId =
    error instanceof ApiError && error.status === 409 ? error.operationId : undefined
  const blocker = useResource<InfrastructureJob>(
    blockerId && /^dij_[a-f0-9]{32}$/.test(blockerId)
      ? dataPath('data-infra-jobs', blockerId)
      : null,
  )

  useEffect(() => {
    const element = dialog.current
    element?.showModal()
    return () => element?.close()
  }, [])

  return (
    <ModalSurface
      ref={dialog}
      className="data-deactivate-dialog"
      aria-labelledby="data-deactivate-title"
      onCancel={(event) => {
        event.preventDefault()
        if (!cmd.busy) onClose()
      }}
    >
      <h2 id="data-deactivate-title">Деактивировать {cluster.name}?</h2>
      <form
        className="form"
        onSubmit={async (event) => {
          event.preventDefault()
          if (cmd.busy || needsRefresh || (managed && confirmation !== cluster.name)) return
          const path = dataPath('data-clusters', cluster.id)
          const result = managed
            ? await cmd.run(
                path + '/decommission',
                {
                  method: 'POST',
                  revision: cluster.revision,
                  body: { confirmName: confirmation, deleteData: false },
                },
                'decommission:' + cluster.id,
              )
            : await cmd.run(path, { method: 'DELETE', revision: cluster.revision })
          if (result) onClose()
        }}
      >
        <p>
          {managed
            ? 'Platform остановит кластер, архивирует его ресурсы и отключит расписание бэкапов. Данные на дисках сохранятся.'
            : 'Platform уберёт внешний кластер из списка и отключит его расписание бэкапов. Кластер у провайдера продолжит работать.'}
        </p>
        {managed && (
          <Field label="Введите название кластера">
            <ControlInput
              value={confirmation}
              onChange={(event) => setConfirmation(event.target.value)}
              autoComplete="off"
              spellCheck={false}
              required
              disabled={cmd.busy}
            />
          </Field>
        )}
        {error && (
          <p className="text-red" role="alert">
            {messages[error.message] ?? error.message}
          </p>
        )}
        <div className="row-actions">
          <ControlButton type="button" className="btn" disabled={cmd.busy} onClick={onClose}>
            Отмена
          </ControlButton>
          {needsRefresh ? (
            <ControlButton type="button" className="btn" onClick={onRefresh}>
              Обновить список
            </ControlButton>
          ) : (
            <ControlButton
              className="btn danger"
              type="submit"
              disabled={cmd.busy || (managed && confirmation !== cluster.name)}
            >
              {cmd.busy ? 'Отправка…' : 'Деактивировать'}
            </ControlButton>
          )}
        </div>
      </form>
      {blocker.data?.clusterId === cluster.id && blocker.data.id === blockerId && (
        <InfraReceipt initial={blocker.data} />
      )}
    </ModalSurface>
  )
}
