import { createPortal } from 'react-dom'
import { useCallback, useEffect, useId, useRef, useState, type ReactNode } from 'react'
import { Link } from 'react-router-dom'
import { Icon, Popup, type IconProps, type PopupAnchorElement } from '@gravity-ui/uikit'
import { DragDropContext, Draggable, Droppable, type DropResult } from '@hello-pangea/dnd'
import {
  ChevronRight,
  Folder,
  FolderPlus,
  GripVertical,
  Plus,
  Trash2,
  Pencil,
  EyeOff,
} from 'lucide-react'
import type { MenuFolder, MenuPreference } from './preferences'
import './sidebar-menu.css'

export type SidebarEntry = { to: string; label: string; icon: IconProps['data']; current?: boolean }
type Props = {
  entries: SidebarEntry[]
  preference: MenuPreference
  onChange: (value: MenuPreference) => void
  editing: boolean
  compact?: boolean
  onNavigate?: () => void
  onDraggingChange?: (dragging: boolean) => void
}
const rootList = 'sidebar-root'
const folderList = (id: string) => 'sidebar-folder/' + id

// Reorder the visible slots without discarding or repositioning hidden routes.
// A newly visible item is appended when no existing editable slot remains.
function mergeVisibleOrder(raw: string[], visible: string[], editable: Set<string>) {
  const pending = visible.values()
  const result: string[] = []
  for (const id of raw) {
    if (!editable.has(id)) result.push(id)
    else {
      const next = pending.next()
      if (!next.done) result.push(next.value)
    }
  }
  for (const id of pending) result.push(id)
  return [...new Set(result)]
}

function FolderNavigation({
  folder,
  entries,
  compact,
  onNavigate,
}: {
  folder: MenuFolder
  entries: SidebarEntry[]
  compact: boolean
  onNavigate?: () => void
}) {
  const headingId = useId()
  // UIKit forwards standard aria props to the inner content. Label the actual
  // floating dialog through its supported ref, keeping default dismiss handling.
  const labelPopup = useCallback(
    (element: HTMLDivElement | null) => {
      element?.setAttribute('aria-labelledby', headingId)
    },
    [headingId],
  )
  const [open, setOpen] = useState(false)
  const [mobile, setMobile] = useState(false)
  const anchor = useRef<HTMLButtonElement>(null)
  useEffect(() => {
    const query = matchMedia('(max-width: 760px)')
    const sync = () => {
      setMobile(query.matches)
      setOpen(false)
    }
    sync()
    query.addEventListener('change', sync)
    return () => query.removeEventListener('change', sync)
  }, [])
  const content = (
    <nav aria-label={'Папка ' + folder.name} className="sidebar-folder-links">
      {!entries.length && <span className="sidebar-folder-empty">Папка пуста</span>}
      {entries.map((item) => (
        <Link
          key={item.to}
          to={item.to}
          className={'sidebar-link' + (item.current ? ' is-current' : '')}
          aria-current={item.current ? 'page' : undefined}
          onClick={() => {
            setOpen(false)
            onNavigate?.()
          }}
        >
          <Icon data={item.icon} size={18} />
          <span>{item.label}</span>
        </Link>
      ))}
    </nav>
  )
  return (
    <div className="sidebar-folder">
      <button
        ref={anchor}
        type="button"
        className={
          'sidebar-link sidebar-folder-toggle' +
          (entries.some((item) => item.current) ? ' is-current' : '')
        }
        aria-label={folder.name}
        title={compact ? folder.name : undefined}
        aria-expanded={open}
        aria-haspopup={mobile ? undefined : 'dialog'}
        onClick={() => setOpen((value) => !value)}
      >
        <Folder size={18} />
        {!compact && (
          <>
            <span>{folder.name}</span>
            <ChevronRight size={15} />
          </>
        )}
      </button>
      {mobile ? (
        open && <div className="sidebar-folder-inline">{content}</div>
      ) : (
        <Popup
          open={open}
          onOpenChange={setOpen}
          anchorElement={anchor.current}
          placement={['right-start', 'right-end']}
          offset={6}
          className="sidebar-folder-popup"
          role="dialog"
          floatingRef={labelPopup}
          initialFocus={0}
          returnFocus={anchor}
          disableLayer={false}
        >
          <div className="sidebar-folder-popover">
            <h3 id={headingId}>{folder.name}</h3>
            {content}
          </div>
        </Popup>
      )}
    </div>
  )
}

export function SidebarMenu({
  entries,
  preference,
  onChange,
  editing,
  compact = false,
  onNavigate,
  onDraggingChange,
}: Props) {
  const folders = preference.folders ?? []
  const [newName, setNewName] = useState('')
  const [draggedFolder, setDraggedFolder] = useState(false)
  const [renaming, setRenaming] = useState<string>()
  const renameButtons = useRef(new Map<string, HTMLButtonElement>())
  const finishRename = () => {
    const id = renaming
    setRenaming(undefined)
    if (id) renameButtons.current.get(id)?.focus()
  }
  const [renameValue, setRenameValue] = useState('')
  const [addingFolder, setAddingFolder] = useState(false)
  const [restoreOpen, setRestoreOpen] = useState(false)
  const [contextAnchor, setContextAnchor] = useState<PopupAnchorElement | null>(null)
  const treeRef = useRef<HTMLDivElement>(null)
  const newFolderInput = useRef<HTMLInputElement>(null)
  const newFolderButton = useRef<HTMLButtonElement>(null)
  const dragCallback = useRef(onDraggingChange)
  dragCallback.current = onDraggingChange
  useEffect(() => () => dragCallback.current?.(false), [editing])
  useEffect(() => {
    if (addingFolder) newFolderInput.current?.focus()
  }, [addingFolder])
  const startFolder = () => {
    setContextAnchor(null)
    setNewName('')
    setAddingFolder(true)
  }
  const cancelNewFolder = () => {
    setAddingFolder(false)
    setNewName('')
    newFolderButton.current?.focus()
  }
  const openContextMenu = (x: number, y: number) => {
    setContextAnchor({
      getBoundingClientRect: () => new DOMRect(x, y, 0, 0),
      contextElement: treeRef.current ?? undefined,
    })
  }
  const labelContext = useCallback((element: HTMLDivElement | null) => {
    element?.setAttribute('aria-label', 'Действия с меню')
  }, [])
  const available = new Map(entries.map((entry) => [entry.to, entry]))
  const hidden = new Set(preference.hidden)
  const inFolders = new Set(folders.flatMap((folder) => folder.items))
  const loose = entries.filter((entry) => !hidden.has(entry.to) && !inFolders.has(entry.to))
  const rootIds = [
    ...new Set([
      ...preference.order,
      ...loose.map((entry) => entry.to),
      ...folders.map((folder) => folder.id),
    ]),
  ].filter(
    (id) => folders.some((folder) => folder.id === id) || loose.some((entry) => entry.to === id),
  )
  const children = (folder: MenuFolder) =>
    folder.items
      .map((id) => available.get(id))
      .filter((entry): entry is SidebarEntry => !!entry && !hidden.has(entry.to))
  const restore = entries.filter((entry) => hidden.has(entry.to))
  const rootOrder = (ids: string[]) =>
    mergeVisibleOrder(preference.order, ids, new Set([...rootIds, ...ids]))
  const hide = (id: string) =>
    onChange({ ...preference, hidden: [...new Set([...preference.hidden, id])] })
  const movePage = (id: string, destination: string, index?: number) => {
    const nextFolders = folders.map((folder) => ({
      ...folder,
      items: folder.items.filter((item) => item !== id),
    }))
    const nextRoots = rootIds.filter((item) => item !== id)
    if (destination === rootList) nextRoots.splice(index ?? nextRoots.length, 0, id)
    else {
      const folder = nextFolders.find((item) => folderList(item.id) === destination)
      if (!folder) return
      const visible = folder.items.filter((item) => available.has(item) && !hidden.has(item))
      visible.splice(index ?? visible.length, 0, id)
      folder.items = mergeVisibleOrder(folder.items, visible, new Set(visible))
    }
    onChange({
      ...preference,
      order: rootOrder(nextRoots).filter((item) => item !== id || destination === rootList),
      folders: nextFolders,
      hidden: preference.hidden.filter((item) => item !== id),
    })
  }
  const onDrop = ({ source, destination, draggableId }: DropResult) => {
    setDraggedFolder(false)
    dragCallback.current?.(false)
    if (!destination) return
    const folder = folders.find((item) => item.id === draggableId)
    if (folder) {
      if (destination.droppableId !== rootList) return
      const ids = rootIds.filter((item) => item !== draggableId)
      ids.splice(destination.index, 0, draggableId)
      onChange({ ...preference, order: rootOrder(ids) })
    } else if (available.has(draggableId)) {
      if (source.droppableId === destination.droppableId && source.index === destination.index)
        return
      movePage(draggableId, destination.droppableId, destination.index)
    }
  }
  const removeFolder = (folder: MenuFolder) => {
    const ids = rootIds.flatMap((id) =>
      id === folder.id
        ? folder.items.filter((item) => available.has(item) && !hidden.has(item))
        : [id],
    )
    onChange({
      ...preference,
      folders: folders.filter((item) => item.id !== folder.id),
      // Children that are temporarily hidden or inaccessible return to the root too.
      order: [...new Set([...rootOrder(ids).filter((id) => id !== folder.id), ...folder.items])],
    })
    treeRef.current?.focus({ preventScroll: true })
  }
  const createFolder = () => {
    const name = newName.trim()
    if (!name) return
    const id = 'folder:' + crypto.randomUUID()
    onChange({
      ...preference,
      folders: [...folders, { id, name, items: [] }],
      order: rootOrder([...rootIds, id]),
    })
    setNewName('')
    setAddingFolder(false)
    newFolderButton.current?.focus()
  }
  const rename = () => {
    const name = renameValue.trim()
    if (!name) return
    onChange({
      ...preference,
      folders: folders.map((folder) => (folder.id === renaming ? { ...folder, name } : folder)),
    })
    finishRename()
  }
  const pageRow = (entry: SidebarEntry, handle?: ReactNode) => (
    <>
      {handle}
      <Icon data={entry.icon} size={18} />
      <span className="sidebar-edit-label">{entry.label}</span>
      <select
        aria-label={'Переместить ' + entry.label}
        className="sidebar-move-select"
        value={folders.find((folder) => folder.items.includes(entry.to))?.id ?? rootList}
        onChange={(event) =>
          movePage(
            entry.to,
            event.target.value === rootList ? rootList : folderList(event.target.value),
          )
        }
      >
        <option value={rootList}>В меню</option>
        {folders.map((folder) => (
          <option key={folder.id} value={folder.id}>
            {folder.name}
          </option>
        ))}
      </select>
      <button
        type="button"
        className="sidebar-small-button"
        title="Скрыть раздел"
        aria-label={'Скрыть ' + entry.label}
        onClick={() => hide(entry.to)}
      >
        <EyeOff size={14} />
      </button>
    </>
  )
  const draggableRow = (id: string, index: number) => {
    const folder = folders.find((item) => item.id === id)
    const entry = available.get(id)
    if (!folder && !entry) return null
    return (
      <Draggable key={id} draggableId={id} index={index} disableInteractiveElementBlocking>
        {(provided, state) => {
          const row = (
            <div
              ref={provided.innerRef}
              {...provided.draggableProps}
              className={'sidebar-edit-row' + (state.isDragging ? ' is-dragging' : '')}
            >
              {folder ? (
                <>
                  <button
                    {...provided.dragHandleProps}
                    type="button"
                    className="sidebar-grip"
                    aria-label={'Переместить папку ' + folder.name}
                  >
                    <GripVertical size={15} />
                  </button>
                  <Folder size={18} />
                  <span className="sidebar-edit-label">{folder.name}</span>
                </>
              ) : (
                pageRow(
                  entry!,
                  <button
                    {...provided.dragHandleProps}
                    type="button"
                    className="sidebar-grip"
                    aria-label={'Переместить ' + entry!.label}
                  >
                    <GripVertical size={15} />
                  </button>,
                )
              )}
            </div>
          )
          return state.isDragging ? createPortal(row, document.body) : row
        }}
      </Draggable>
    )
  }
  if (!editing)
    return (
      <nav
        className={'sidebar-menu' + (compact ? ' is-compact' : '')}
        aria-label="Разделы платформы"
      >
        {rootIds.map((id) => {
          const folder = folders.find((item) => item.id === id)
          if (folder)
            return (
              <FolderNavigation
                key={id}
                folder={folder}
                entries={children(folder)}
                compact={compact}
                onNavigate={onNavigate}
              />
            )
          const entry = available.get(id)!
          return (
            <Link
              key={id}
              to={entry.to}
              className={'sidebar-link' + (entry.current ? ' is-current' : '')}
              aria-label={entry.label}
              title={compact ? entry.label : undefined}
              aria-current={entry.current ? 'page' : undefined}
              onClick={onNavigate}
            >
              <Icon data={entry.icon} size={18} />
              {!compact && <span>{entry.label}</span>}
            </Link>
          )
        })}
      </nav>
    )
  return (
    <div
      className="sidebar-menu is-editing"
      ref={treeRef}
      tabIndex={-1}
      onContextMenu={(event) => {
        if ((event.target as HTMLElement).closest('input, select, button, a')) return
        event.preventDefault()
        openContextMenu(event.clientX, event.clientY)
      }}
      onKeyDown={(event) => {
        if ((event.target as HTMLElement).closest('input, select')) return
        if (event.shiftKey && event.key === 'F10') {
          event.preventDefault()
          const box = event.currentTarget.getBoundingClientRect()
          openContextMenu(box.left + 24, box.top + 44)
        }
      }}
    >
      <div className="sidebar-editor-toolbar">
        <h3>Пункты меню</h3>
        <div>
          {!!restore.length && (
            <button
              type="button"
              className="sidebar-restore-toggle"
              onClick={() => setRestoreOpen((value) => !value)}
              aria-expanded={restoreOpen}
            >
              <Plus size={14} aria-hidden="true" />
              Добавить раздел
            </button>
          )}
          <button
            type="button"
            ref={newFolderButton}
            className="sidebar-icon-button"
            aria-label="Новая папка"
            title="Новая папка"
            onClick={startFolder}
          >
            <FolderPlus size={18} />
          </button>
        </div>
      </div>
      {addingFolder && (
        <form
          className="sidebar-folder-form sidebar-folder-create"
          onSubmit={(event) => {
            event.preventDefault()
            createFolder()
          }}
        >
          <Folder size={18} aria-hidden="true" />
          <input
            ref={newFolderInput}
            aria-label="Название папки"
            value={newName}
            onChange={(event) => setNewName(event.target.value)}
            maxLength={60}
            placeholder="Название папки"
            required
            onKeyDown={(event) => {
              if (event.key === 'Escape') {
                event.preventDefault()
                event.stopPropagation()
                cancelNewFolder()
              }
            }}
          />
        </form>
      )}
      <DragDropContext
        onBeforeCapture={({ draggableId }) => {
          dragCallback.current?.(true)
          setDraggedFolder(folders.some((folder) => folder.id === draggableId))
        }}
        onDragEnd={onDrop}
        dragHandleUsageInstructions="Пробел — начать и завершить перенос, стрелки — перемещать. Escape — отменить. Для выбора папки используйте список «Переместить»."
      >
        <Droppable droppableId={rootList}>
          {(provided, state) => (
            <div
              ref={provided.innerRef}
              {...provided.droppableProps}
              className={'sidebar-drop-list' + (state.isDraggingOver ? ' is-over' : '')}
              aria-label="Порядок основного меню"
            >
              {rootIds.map(draggableRow)}
              {provided.placeholder}
              {!rootIds.length && <p className="sidebar-folder-empty">Перетащите разделы сюда</p>}
            </div>
          )}
        </Droppable>
        {folders.map((folder) => (
          <section className="sidebar-folder-editor" key={folder.id}>
            <div className="sidebar-folder-editor-heading">
              <Folder size={16} />
              <strong>{folder.name}</strong>
              <button
                type="button"
                className="sidebar-small-button"
                aria-label={'Переименовать папку ' + folder.name}
                ref={(element) => {
                  if (element) renameButtons.current.set(folder.id, element)
                  else renameButtons.current.delete(folder.id)
                }}
                onClick={() => {
                  setRenaming(folder.id)
                  setRenameValue(folder.name)
                }}
              >
                <Pencil size={14} />
              </button>
              <button
                type="button"
                className="sidebar-small-button"
                aria-label={'Удалить папку ' + folder.name}
                onClick={() => removeFolder(folder)}
              >
                <Trash2 size={14} />
              </button>
            </div>
            {renaming === folder.id && (
              <form
                className="sidebar-folder-form"
                onSubmit={(event) => {
                  event.preventDefault()
                  rename()
                }}
              >
                <input
                  autoFocus
                  value={renameValue}
                  onChange={(event) => setRenameValue(event.target.value)}
                  onKeyDown={(event) => {
                    if (event.key === 'Escape') {
                      event.preventDefault()
                      event.stopPropagation()
                      finishRename()
                    }
                  }}
                  aria-label="Новое имя папки"
                  maxLength={60}
                  required
                />
                <button type="submit">Готово</button>
              </form>
            )}
            <Droppable droppableId={folderList(folder.id)} isDropDisabled={draggedFolder}>
              {(provided, state) => (
                <div
                  ref={provided.innerRef}
                  {...provided.droppableProps}
                  className={
                    'sidebar-drop-list sidebar-folder-drop' +
                    (state.isDraggingOver ? ' is-over' : '')
                  }
                  aria-label={'Содержимое папки ' + folder.name}
                >
                  {children(folder).map((entry, index) => draggableRow(entry.to, index))}
                  {provided.placeholder}
                  {!children(folder).length && (
                    <p className="sidebar-folder-empty">Перетащите разделы в папку</p>
                  )}
                </div>
              )}
            </Droppable>
          </section>
        ))}
      </DragDropContext>
      {restoreOpen && (
        <div className="sidebar-restore-list">
          {restore.map((entry) => (
            <button
              type="button"
              key={entry.to}
              onClick={() =>
                onChange({
                  ...preference,
                  hidden: preference.hidden.filter((id) => id !== entry.to),
                })
              }
            >
              <Icon data={entry.icon} size={16} />
              {entry.label}
              <Plus size={14} />
            </button>
          ))}
        </div>
      )}
      <Popup
        open={contextAnchor !== null}
        anchorElement={contextAnchor}
        onOpenChange={(open, _event, reason) => {
          if (!open) {
            setContextAnchor(null)
            if (reason === 'escape-key') treeRef.current?.focus()
          }
        }}
        placement={['bottom-start', 'top-start']}
        offset={2}
        role="menu"
        className="sidebar-tree-context"
        initialFocus={0}
        returnFocus={false}
        floatingRef={labelContext}
        disableLayer={false}
      >
        <div
          className="sidebar-tree-context-content"
          onKeyDown={(event) => {
            if (!['ArrowDown', 'ArrowUp', 'Home', 'End'].includes(event.key)) return
            event.preventDefault()
            const items = [
              ...event.currentTarget.querySelectorAll<HTMLButtonElement>('[role="menuitem"]'),
            ]
            const current = items.indexOf(document.activeElement as HTMLButtonElement)
            const next =
              event.key === 'Home'
                ? 0
                : event.key === 'End'
                  ? items.length - 1
                  : (current + (event.key === 'ArrowDown' ? 1 : -1) + items.length) % items.length
            items[next]?.focus()
          }}
        >
          <button type="button" role="menuitem" onClick={startFolder}>
            <FolderPlus size={16} aria-hidden="true" />
            Новая папка
          </button>
          {!!restore.length && (
            <button
              type="button"
              role="menuitem"
              onClick={() => {
                setContextAnchor(null)
                setRestoreOpen(true)
              }}
            >
              <Plus size={16} aria-hidden="true" />
              Добавить раздел
            </button>
          )}
        </div>
      </Popup>
    </div>
  )
}
