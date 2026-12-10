import { createPortal } from 'react-dom'
import { useEffect, useRef, useState } from 'react'
import { DragDropContext, Draggable, Droppable, type DropResult } from '@hello-pangea/dnd'
import { Button, Dialog, Icon, type IconProps } from '@gravity-ui/uikit'
import { Grip, Plus, TrashBin } from '@gravity-ui/icons'
import { defaultMenuPreference, type MenuPreference } from './preferences'

type Entry = { to: string; label: string; icon: IconProps['data'] }
export function MenuSettings({
  open,
  entries,
  draft,
  onChange,
  onClose,
  onSave,
}: {
  open: boolean
  entries: Entry[]
  draft: MenuPreference
  onChange: (value: MenuPreference) => void
  onClose: () => void
  onSave: () => void
}) {
  const dragEndedAt = useRef(0)
  const trashElement = useRef<HTMLDivElement | null>(null)
  const pointerOverTrash = useRef(false)
  const [overTrash, setOverTrash] = useState(false)
  const [dragging, setDragging] = useState(false)
  useEffect(() => {
    if (!dragging) return
    const move = (event: PointerEvent) => {
      const box = trashElement.current?.getBoundingClientRect()
      const over = Boolean(
        box &&
        event.clientX >= box.left &&
        event.clientX <= box.right &&
        event.clientY >= box.top &&
        event.clientY <= box.bottom,
      )
      pointerOverTrash.current = over
      setOverTrash(over)
    }
    window.addEventListener('pointermove', move)
    return () => window.removeEventListener('pointermove', move)
  }, [dragging])
  const [adding, setAdding] = useState(false)
  const visible = entries.filter((item) => !draft.hidden.includes(item.to))
  const hidden = entries.filter((item) => draft.hidden.includes(item.to))
  const hide = (id: string) => onChange({ ...draft, hidden: [...new Set([...draft.hidden, id])] })
  const drop = ({ source, destination, draggableId, reason }: DropResult) => {
    dragEndedAt.current = performance.now()
    setDragging(false)
    const remove =
      reason === 'DROP' && (pointerOverTrash.current || destination?.droppableId === 'menu-trash')
    pointerOverTrash.current = false
    setOverTrash(false)
    if (remove) {
      hide(draggableId)
      return
    }
    if (!destination) return
    const order = visible.map((item) => item.to)
    const [item] = order.splice(source.index, 1)
    order.splice(destination.index, 0, item)
    onChange({ ...draft, order: [...order, ...draft.order.filter((id) => !order.includes(id))] })
  }
  return (
    <Dialog
      open={open}
      disableEscapeKeyDown={dragging}
      disableOutsideClick={dragging}
      onOpenChange={(value, _event, reason) => {
        if (!value && !(reason === 'escape-key' && performance.now() - dragEndedAt.current < 100)) {
          setAdding(false)
          onClose()
        }
      }}
      className="orange-menu-dialog"
      aria-labelledby="menu-settings-title"
      maxWidth="s"
      hasCloseButton
    >
      <Dialog.Header caption="Настройка меню" id="menu-settings-title" />
      <Dialog.Body>
        <DragDropContext
          onBeforeCapture={() => setDragging(true)}
          onDragEnd={drop}
          dragHandleUsageInstructions="Нажмите пробел, перемещайте пункт стрелками и нажмите пробел для сохранения позиции. Escape — отмена. Delete на пункте — скрыть."
        >
          <Droppable droppableId="menu-visible">
            {(provided) => (
              <div
                className="orange-menu-sortable"
                ref={provided.innerRef}
                {...provided.droppableProps}
              >
                {visible.map((item, index) => (
                  <Draggable
                    key={item.to}
                    draggableId={item.to}
                    index={index}
                    disableInteractiveElementBlocking
                  >
                    {(drag, state) => {
                      const row = (
                        <div
                          className={
                            'orange-menu-sortable-row' + (state.isDragging ? ' is-dragging' : '')
                          }
                          ref={drag.innerRef}
                          {...drag.draggableProps}
                        >
                          <button
                            className="orange-menu-grip"
                            {...drag.dragHandleProps}
                            aria-label={`Переместить: ${item.label}`}
                            type="button"
                            onKeyDown={(event) => {
                              if (
                                !dragging &&
                                (event.key === 'Delete' || event.key === 'Backspace')
                              ) {
                                event.preventDefault()
                                hide(item.to)
                              }
                            }}
                          >
                            <Icon data={Grip} size={16} />
                          </button>
                          <Icon data={item.icon} size={18} />
                          <span>{item.label}</span>
                        </div>
                      )
                      return state.isDragging ? createPortal(row, document.body) : row
                    }}
                  </Draggable>
                ))}
                {provided.placeholder}
                {!visible.length && (
                  <div className="orange-menu-hint">Добавьте разделы кнопкой ниже</div>
                )}
              </div>
            )}
          </Droppable>
          <Droppable droppableId="menu-trash">
            {(provided, state) => (
              <div
                ref={(element) => {
                  provided.innerRef(element)
                  trashElement.current = element
                }}
                {...provided.droppableProps}
                className={
                  'orange-menu-trash' +
                  (dragging ? ' is-dragging' : '') +
                  (state.isDraggingOver || overTrash ? ' is-over' : '')
                }
              >
                <Icon data={TrashBin} size={18} />
                <span>Перетащите сюда, чтобы скрыть</span>
                <div className="orange-trash-placeholder">{provided.placeholder}</div>
              </div>
            )}
          </Droppable>
        </DragDropContext>
        <div className="orange-menu-tools">
          <Button
            view="outlined"
            disabled={!hidden.length}
            onClick={() => setAdding(!adding)}
            aria-expanded={adding}
          >
            <Icon data={Plus} size={16} />
            Добавить раздел
          </Button>
          <Button
            view="flat-secondary"
            onClick={() => {
              onChange(defaultMenuPreference)
              setAdding(false)
            }}
          >
            Сбросить
          </Button>
        </div>
        {adding && hidden.length > 0 && (
          <div className="orange-menu-additions">
            {hidden.map((item) => (
              <Button
                key={item.to}
                view="flat"
                onClick={() =>
                  onChange({ ...draft, hidden: draft.hidden.filter((id) => id !== item.to) })
                }
              >
                <Icon data={item.icon} size={16} />
                {item.label}
                <Icon data={Plus} size={14} />
              </Button>
            ))}
          </div>
        )}
      </Dialog.Body>
      <Dialog.Footer
        textButtonCancel="Отмена"
        textButtonApply="Сохранить"
        onClickButtonCancel={onClose}
        onClickButtonApply={onSave}
      />
    </Dialog>
  )
}
