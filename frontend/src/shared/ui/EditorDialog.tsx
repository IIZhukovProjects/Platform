import { useEffect, useId, useRef, type ReactNode } from 'react'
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
  const ref = useRef<HTMLDialogElement>(null)
  useEffect(() => {
    const dialog = ref.current
    dialog?.showModal()
    return () => dialog?.close()
  }, [])
  return (
    <dialog
      ref={ref}
      className="section-editor-dialog"
      aria-labelledby={id}
      onCancel={(event) => {
        event.preventDefault()
        if (!busy) close()
      }}
    >
      <h2 id={id}>{title}</h2>
      {children}
    </dialog>
  )
}
