import { useId, type ReactNode } from 'react'
import { Dialog } from '@gravity-ui/uikit'
import './section.css'

export function EditorDialog({
  title,
  close,
  busy,
  children,
}: {
  title: string
  close: () => void
  busy?: boolean
  children: ReactNode
}) {
  const id = useId()
  return (
    <Dialog
      open
      onOpenChange={(open) => {
        if (!open && !busy) close()
      }}
      disableEscapeKeyDown={busy}
      disableOutsideClick={busy}
      hasCloseButton={!busy}
      className="ui-editor-dialog"
      aria-labelledby={id}
      maxWidth="m"
      fullWidth
      contentOverflow="auto"
    >
      <Dialog.Header caption={title} id={id} />
      <Dialog.Body>{children}</Dialog.Body>
    </Dialog>
  )
}
