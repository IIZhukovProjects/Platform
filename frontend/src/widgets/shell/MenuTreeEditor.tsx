import { createPortal } from 'react-dom'
import { useEffect, useLayoutEffect, useRef, useState } from 'react'
import { Icon } from '@gravity-ui/uikit'
import {
  DragDropContext,
  Draggable,
  Droppable,
  type DropResult,
  type DragUpdate,
} from '@hello-pangea/dnd'
import {
  ChevronRight,
  Eye,
  EyeOff,
  Folder,
  FolderOpen,
  FolderPlus,
  GripVertical,
  Trash2,
} from 'lucide-react'
import type { SidebarEntry } from './SidebarMenu'
import type { MenuFolder, MenuPreference } from './preferences'
import './menu-tree.css'

type Props = {
  entries: SidebarEntry[]
  preference: MenuPreference
  onChange: (value: MenuPreference) => void
  onDraggingChange?: (dragging: boolean) => void
}
type TreeRow = { id: string; kind: 'folder' | 'page'; parent?: string }
const listId = 'menu-tree'

// Reorder editable slots while retaining ids temporarily unavailable to this user.
function preserveSlots(raw: string[], ordered: string[], editable: Set<string>) {
  const values = ordered.values()
  const result: string[] = []
  for (const id of raw) {
    if (!editable.has(id)) result.push(id)
    else {
      const next = values.next()
      if (!next.done) result.push(next.value)
    }
  }
  for (const id of values) result.push(id)
  return [...new Set(result)]
}

export function MenuTreeEditor({ entries, preference, onChange, onDraggingChange }: Props) {
  const folders = preference.folders ?? []
  const available = new Map(entries.map((entry) => [entry.to, entry]))
  const folderById = new Map(folders.map((folder) => [folder.id, folder]))
  const assigned = new Set(folders.flatMap((folder) => folder.items))
  const loose = entries.filter((entry) => !assigned.has(entry.to))
  const rootIds = [
    ...new Set([
      ...preference.order,
      ...loose.map((entry) => entry.to),
      ...folders.map((folder) => folder.id),
    ]),
  ].filter((id) => folderById.has(id) || loose.some((entry) => entry.to === id))
  const [collapsed, setCollapsed] = useState<Set<string>>(new Set())
  const [adding, setAdding] = useState(false)
  const [newName, setNewName] = useState('')
  const [renaming, setRenaming] = useState<string>()
  const [renameValue, setRenameValue] = useState('')
  const [pendingFocus, setPendingFocus] = useState<string>()
  const [combineTarget, setCombineTarget] = useState<string>()
  const [draggingFolder, setDraggingFolder] = useState(false)
  const tree = useRef<HTMLDivElement>(null)
  const newInput = useRef<HTMLInputElement>(null)
  const renameInput = useRef<HTMLInputElement>(null)
  const newButton = useRef<HTMLButtonElement>(null)
  const titles = useRef(new Map<string, HTMLButtonElement>())
  const dragCallback = useRef(onDraggingChange)
  dragCallback.current = onDraggingChange
  useEffect(() => () => dragCallback.current?.(false), [])
  useLayoutEffect(() => {
    if (adding) newInput.current?.focus()
  }, [adding])
  useLayoutEffect(() => {
    if (renaming) {
      renameInput.current?.focus()
      renameInput.current?.select()
    }
  }, [renaming])
  useLayoutEffect(() => {
    if (!pendingFocus) return
    const node = titles.current.get(pendingFocus)
    if (node) {
      node.focus()
      setPendingFocus(undefined)
    }
  }, [pendingFocus, preference])
  const rows: TreeRow[] = rootIds.flatMap<TreeRow>((id) => {
    const folder = folderById.get(id)
    return folder
      ? [
          { id, kind: 'folder' as const },
          ...(!collapsed.has(id)
            ? folder.items
                .filter((item) => available.has(item))
                .map((item) => ({ id: item, kind: 'page' as const, parent: id }))
            : []),
        ]
      : [{ id, kind: 'page' as const }]
  })
  const orderedRoots = (ids: string[]) =>
    preserveSlots(preference.order, ids, new Set([...rootIds, ...ids]))
  const openFolder = (id: string) =>
    setCollapsed((previous) => {
      const next = new Set(previous)
      next.delete(id)
      return next
    })
  const toggleFolder = (id: string) =>
    setCollapsed((previous) => {
      const next = new Set(previous)
      next.has(id) ? next.delete(id) : next.add(id)
      return next
    })
  function movePage(id: string, parent: string | undefined, index: number) {
    const nextFolders = folders.map((folder) => ({
      ...folder,
      items: folder.items.filter((item) => item !== id),
    }))
    const nextRoot = rootIds.filter((item) => item !== id)
    if (parent) {
      const destination = nextFolders.find((folder) => folder.id === parent)
      if (!destination) return
      const visible = destination.items.filter((item) => available.has(item))
      visible.splice(Math.min(index, visible.length), 0, id)
      destination.items = preserveSlots(destination.items, visible, new Set(visible))
      openFolder(parent)
    } else nextRoot.splice(Math.min(index, nextRoot.length), 0, id)
    onChange({
      ...preference,
      folders: nextFolders,
      order: orderedRoots(nextRoot).filter((item) => item !== id || !parent),
    })
  }
  function finishDrag(result: DropResult) {
    dragCallback.current?.(false)
    setCombineTarget(undefined)
    setDraggingFolder(false)
    const { draggableId, combine, source } = result
    const destination = result.destination
    if (result.reason !== 'DROP') return
    if (combine) {
      const target = folderById.get(combine.draggableId)
      if (target && available.has(draggableId)) {
        movePage(
          draggableId,
          target.id,
          target.items.filter((id) => id !== draggableId && available.has(id)).length,
        )
        return
      }
      // A page is an ordinary reorder target in its own container.
      const targetRow = rows.find((row) => row.id === combine.draggableId)
      if (!targetRow || !available.has(draggableId)) return
      const siblings = targetRow.parent
        ? folders
            .find((folder) => folder.id === targetRow.parent)!
            .items.filter((id) => available.has(id))
        : rootIds
      const from = siblings.indexOf(draggableId)
      const to = siblings.indexOf(targetRow.id)
      const withoutSource = siblings.filter((id) => id !== draggableId)
      const insertion = withoutSource.indexOf(targetRow.id) + (from >= 0 && from < to ? 1 : 0)
      movePage(draggableId, targetRow.parent, insertion)
      return
    }
    if (!destination) return
    if (source.droppableId === destination.droppableId && source.index === destination.index) return
    const sourceRow = rows.find((row) => row.id === draggableId)
    if (!sourceRow) return
    const remaining = rows.filter((row) => row.id !== draggableId)
    if (sourceRow.kind === 'folder') {
      const before = remaining.slice(0, destination.index).filter((row) => !row.parent)
      const next = rootIds.filter((id) => id !== draggableId)
      next.splice(before.length, 0, draggableId)
      onChange({ ...preference, order: orderedRoots(next) })
      return
    }
    const nextRow = remaining[destination.index]
    const previousRow = remaining[destination.index - 1]
    const parent =
      nextRow?.parent ??
      (previousRow?.parent && previousRow.parent === sourceRow.parent
        ? previousRow.parent
        : undefined)
    const before = remaining.slice(0, destination.index)
    const index = parent
      ? before.filter((row) => row.parent === parent).length
      : before.filter((row) => !row.parent).length
    movePage(draggableId, parent, index)
  }
  const updateDrag = (update: DragUpdate) => {
    const target = update.combine?.draggableId
    setCombineTarget(target && folderById.has(target) ? target : undefined)
  }
  function createFolder() {
    const name = newName.trim()
    if (!name) return
    const id = 'folder:' + crypto.randomUUID()
    onChange({
      ...preference,
      folders: [...folders, { id, name, items: [] }],
      order: orderedRoots([...rootIds, id]),
    })
    setAdding(false)
    setNewName('')
    setPendingFocus(id)
  }
  function finishRename(save: boolean) {
    const id = renaming
    if (save && id && renameValue.trim())
      onChange({
        ...preference,
        folders: folders.map((folder) =>
          folder.id === id ? { ...folder, name: renameValue.trim() } : folder,
        ),
      })
    setRenaming(undefined)
    if (id) setPendingFocus(id)
  }
  function deleteFolder(folder: MenuFolder) {
    const roots = rootIds.flatMap((id) =>
      id === folder.id ? folder.items.filter((item) => available.has(item)) : [id],
    )
    onChange({
      ...preference,
      folders: folders.filter((item) => item.id !== folder.id),
      order: [
        ...new Set([...orderedRoots(roots).filter((id) => id !== folder.id), ...folder.items]),
      ],
    })
    tree.current?.focus({ preventScroll: true })
  }
  function togglePage(id: string) {
    onChange({
      ...preference,
      hidden: preference.hidden.includes(id)
        ? preference.hidden.filter((item) => item !== id)
        : [...preference.hidden, id],
    })
  }
  function beginRename(folder: MenuFolder) {
    setRenameValue(folder.name)
    setRenaming(folder.id)
  }
  return (
    <div className="menu-tree-editor" ref={tree} tabIndex={-1}>
      <div className="menu-tree-toolbar">
        <span>Пункты меню</span>
        <button
          ref={newButton}
          type="button"
          aria-label="Новая папка"
          title="Новая папка"
          onClick={() => {
            setNewName('')
            setAdding(true)
          }}
        >
          <FolderPlus size={17} />
        </button>
      </div>
      <DragDropContext
        onBeforeCapture={({ draggableId }) => {
          dragCallback.current?.(true)
          setDraggingFolder(folderById.has(draggableId))
        }}
        onDragUpdate={updateDrag}
        onDragEnd={finishDrag}
        dragHandleUsageInstructions="Нажмите пробел для переноса. Стрелки перемещают пункт, повторный пробел подтверждает. Поместите страницу на папку, чтобы добавить её. Escape отменяет перенос."
      >
        <Droppable droppableId={listId} isCombineEnabled={!draggingFolder}>
          {(provided) => (
            <div
              ref={provided.innerRef}
              {...provided.droppableProps}
              className="menu-tree-list"
              aria-label="Дерево меню"
            >
              {rows.map((row, index) => {
                const folder = folderById.get(row.id)
                const page = available.get(row.id)
                if (!folder && !page) return null
                const hidden = preference.hidden.includes(row.id)
                return (
                  <Draggable
                    key={row.id}
                    draggableId={row.id}
                    index={index}
                    disableInteractiveElementBlocking
                    isDragDisabled={renaming === row.id}
                  >
                    {(drag, state) => {
                      const node = (
                        <div
                          ref={drag.innerRef}
                          {...drag.draggableProps}
                          data-menu-id={row.id}
                          data-parent={row.parent ?? ''}
                          className={
                            'menu-tree-row' +
                            (row.parent ? ' is-child' : '') +
                            (folder ? ' is-folder' : '') +
                            (hidden ? ' is-hidden' : '') +
                            (combineTarget === row.id ? ' is-folder-target' : '') +
                            (state.isDragging ? ' is-dragging' : '')
                          }
                        >
                          <button
                            type="button"
                            className="menu-tree-grip"
                            {...drag.dragHandleProps}
                            aria-label={'Переместить ' + (folder?.name ?? page!.label)}
                          >
                            <GripVertical size={15} />
                          </button>
                          {folder ? (
                            <>
                              <button
                                type="button"
                                className="menu-tree-toggle"
                                aria-label={
                                  (collapsed.has(row.id) ? 'Раскрыть папку ' : 'Свернуть папку ') +
                                  folder.name
                                }
                                aria-expanded={!collapsed.has(row.id)}
                                onClick={() => toggleFolder(row.id)}
                              >
                                <ChevronRight size={14} />
                              </button>
                              {collapsed.has(row.id) ? (
                                <Folder size={17} />
                              ) : (
                                <FolderOpen size={17} />
                              )}
                              {renaming === row.id ? (
                                <form
                                  className="menu-tree-name-form"
                                  onSubmit={(event) => {
                                    event.preventDefault()
                                    finishRename(true)
                                  }}
                                >
                                  <input
                                    ref={renameInput}
                                    aria-label="Имя папки"
                                    maxLength={60}
                                    value={renameValue}
                                    onChange={(event) => setRenameValue(event.target.value)}
                                    onKeyDown={(event) => {
                                      if (event.key === 'Escape') {
                                        event.preventDefault()
                                        event.stopPropagation()
                                        finishRename(false)
                                      }
                                    }}
                                  />
                                </form>
                              ) : (
                                <button
                                  ref={(element) => {
                                    if (element) titles.current.set(row.id, element)
                                    else titles.current.delete(row.id)
                                  }}
                                  type="button"
                                  className="menu-tree-title"
                                  aria-label={folder.name}
                                  title="Двойной клик или F2 — переименовать"
                                  onDoubleClick={() => beginRename(folder)}
                                  onKeyDown={(event) => {
                                    if (event.key === 'F2') {
                                      event.preventDefault()
                                      beginRename(folder)
                                    }
                                  }}
                                >
                                  {folder.name}
                                </button>
                              )}
                              <button
                                type="button"
                                className="menu-tree-action"
                                aria-label={'Удалить папку ' + folder.name}
                                title="Удалить папку"
                                onClick={() => deleteFolder(folder)}
                              >
                                <Trash2 size={15} />
                              </button>
                            </>
                          ) : (
                            <>
                              <span className="menu-tree-chevron-space" />
                              <Icon data={page!.icon} size={17} />
                              <span className="menu-tree-title">{page!.label}</span>
                              <button
                                type="button"
                                className="menu-tree-action"
                                aria-label={(hidden ? 'Показать ' : 'Скрыть ') + page!.label}
                                title={hidden ? 'Показать в меню' : 'Скрыть из меню'}
                                aria-pressed={!hidden}
                                onClick={() => togglePage(row.id)}
                              >
                                {hidden ? <EyeOff size={16} /> : <Eye size={16} />}
                              </button>
                            </>
                          )}
                        </div>
                      )
                      return state.isDragging ? createPortal(node, document.body) : node
                    }}
                  </Draggable>
                )
              })}
              {provided.placeholder}
            </div>
          )}
        </Droppable>
      </DragDropContext>
      {adding && (
        <form
          className="menu-tree-new-folder"
          onSubmit={(event) => {
            event.preventDefault()
            createFolder()
          }}
        >
          <Folder size={17} />
          <input
            ref={newInput}
            value={newName}
            aria-label="Название папки"
            placeholder="Название папки"
            maxLength={60}
            onChange={(event) => setNewName(event.target.value)}
            onKeyDown={(event) => {
              if (event.key === 'Escape') {
                event.preventDefault()
                event.stopPropagation()
                setAdding(false)
                setNewName('')
                newButton.current?.focus()
              }
            }}
          />
        </form>
      )}
    </div>
  )
}
