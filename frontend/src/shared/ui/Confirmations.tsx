import { useEffect, useId } from 'react'
import { createEvent, createStore } from 'effector'
import { useUnit } from 'effector-react'
import { useLocation } from 'react-router-dom'
import { Dialog } from '@gravity-ui/uikit'

interface Confirmation {
  id: number
  message: string
}
const requested = createEvent<Confirmation>(),
  resolved = createEvent<number>(),
  cleared = createEvent()
const $queue = createStore<Confirmation[]>([])
  .on(requested, (queue, item) => [...queue, item])
  .on(resolved, (queue, id) => queue.filter((item) => item.id !== id))
  .reset(cleared)
const callbacks = new Map<number, (value: boolean) => void>()
let sequence = 0
export function confirmAction(message: string): Promise<boolean> {
  const id = ++sequence
  return new Promise((resolve) => {
    callbacks.set(id, resolve)
    requested({ id, message })
  })
}
function answer(id: number, value: boolean) {
  callbacks.get(id)?.(value)
  callbacks.delete(id)
  resolved(id)
}
function cancelAll() {
  for (const resolve of callbacks.values()) resolve(false)
  callbacks.clear()
  cleared()
}
export function Confirmations() {
  const location = useLocation(),
    queue = useUnit($queue),
    id = useId(),
    item = queue[0]
  useEffect(() => () => cancelAll(), [location.key])
  if (!item) return null
  const dangerous = /удал|отозв|деактив|останов|замен|без сохран/i.test(item.message)
  return (
    <Dialog
      open
      aria-labelledby={id}
      onOpenChange={(open) => {
        if (!open) answer(item.id, false)
      }}
      maxWidth="s"
      fullWidth
    >
      <Dialog.Header caption="Подтверждение" id={id} />
      <Dialog.Body>{item.message}</Dialog.Body>
      <Dialog.Footer
        textButtonCancel="Отмена"
        textButtonApply="Подтвердить"
        propsButtonApply={{ view: dangerous ? 'outlined-danger' : 'action' }}
        onClickButtonCancel={() => answer(item.id, false)}
        onClickButtonApply={() => answer(item.id, true)}
      />
    </Dialog>
  )
}
