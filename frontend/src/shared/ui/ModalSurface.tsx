import {
  useImperativeHandle,
  useRef,
  useState,
  type DialogHTMLAttributes,
  type Ref,
  type SyntheticEvent,
} from 'react'
import { Dialog } from '@gravity-ui/uikit'

export interface ModalHandle {
  readonly open: boolean
  showModal(): void
  close(): void
}
type Props = Omit<DialogHTMLAttributes<HTMLDialogElement>, 'ref'> & {
  ref?: Ref<ModalHandle>
  size?: 's' | 'm' | 'l'
}

/** Imperative bridge for existing data-browser scenarios. The surface, focus trap,
 * backdrop, Escape handling and scroll lock are owned by Gravity Dialog. */
export function ModalSurface({
  ref,
  children,
  className = '',
  size = 'm',
  onCancel,
  onClose,
  'aria-labelledby': labelledBy,
  'aria-label': label,
}: Props) {
  const [open, setOpen] = useState(false)
  const opened = useRef(false)
  const close = () => {
    if (!opened.current) return
    opened.current = false
    setOpen(false)
    onClose?.(new Event('close') as unknown as SyntheticEvent<HTMLDialogElement>)
  }
  useImperativeHandle(ref, () => ({
    get open() {
      return opened.current
    },
    showModal() {
      opened.current = true
      setOpen(true)
    },
    close,
  }))
  return (
    <Dialog
      open={open}
      onOpenChange={(next) => {
        if (next) return
        const event = new Event('cancel', { cancelable: true })
        onCancel?.(event as unknown as SyntheticEvent<HTMLDialogElement>)
        if (!event.defaultPrevented) close()
      }}
      className={'ui-dialog ' + className}
      aria-labelledby={labelledBy}
      aria-label={label}
      hasCloseButton={false}
      maxWidth={size}
      fullWidth
      contentOverflow="auto"
    >
      <Dialog.Body>{children}</Dialog.Body>
    </Dialog>
  )
}
