import { useCallback, useEffect, useId, useRef, useState } from 'react'
import { Link } from 'react-router-dom'
import { Icon, Popup, type IconProps } from '@gravity-ui/uikit'
import { ChevronRight, Folder } from 'lucide-react'
import type { MenuFolder, MenuPreference } from './preferences'
import { MenuTreeEditor } from './MenuTreeEditor'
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
  const [mobile, setMobile] = useState(() => window.matchMedia('(max-width:760px)').matches)
  const [interaction, setInteraction] = useState<'hover' | 'click'>('click')
  const timer = useRef<ReturnType<typeof setTimeout> | undefined>(undefined)
  const popupContent = useRef<HTMLDivElement>(null)
  const cancelTimer = () => {
    if (timer.current !== undefined) clearTimeout(timer.current)
    timer.current = undefined
  }
  const enter = () => {
    cancelTimer()
    if (!mobile && !open)
      timer.current = setTimeout(() => {
        setInteraction('hover')
        setOpen(true)
      }, 120)
  }
  const leave = () => {
    cancelTimer()
    if (!mobile && interaction === 'hover') timer.current = setTimeout(() => setOpen(false), 200)
  }
  useEffect(
    () => () => {
      if (timer.current !== undefined) clearTimeout(timer.current)
    },
    [],
  )
  useEffect(() => {
    if (open && interaction === 'click' && !mobile) {
      const frame = requestAnimationFrame(() => {
        if (!popupContent.current?.contains(document.activeElement))
          popupContent.current?.querySelector<HTMLAnchorElement>('a')?.focus()
      })
      return () => cancelAnimationFrame(frame)
    }
  }, [open, interaction, mobile])
  const anchor = useRef<HTMLButtonElement>(null)
  useEffect(() => {
    const query = matchMedia('(max-width: 760px)')
    const sync = () => {
      cancelTimer()
      setMobile(query.matches)
      setOpen(false)
    }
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
    <div
      className="sidebar-folder"
      onPointerEnter={(event) => {
        if (event.pointerType === 'mouse') enter()
      }}
      onPointerLeave={(event) => {
        if (event.pointerType === 'mouse') leave()
      }}
    >
      <button
        ref={anchor}
        type="button"
        className={
          'sidebar-link sidebar-folder-toggle' +
          (entries.some((item) => item.current) ? ' is-current' : '')
        }
        aria-label={folder.name}
        title={compact && !open ? folder.name : undefined}
        aria-expanded={open}
        aria-haspopup={mobile ? undefined : 'dialog'}
        onClick={() => {
          cancelTimer()
          setInteraction('click')
          setOpen((value) => interaction === 'hover' || !value)
        }}
        onKeyDown={(event) => {
          if (event.key === 'ArrowRight' || event.key === 'ArrowDown') {
            event.preventDefault()
            cancelTimer()
            setInteraction('click')
            setOpen(true)
          }
        }}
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
          onOpenChange={(value) => {
            cancelTimer()
            setOpen(value)
          }}
          anchorElement={anchor.current}
          placement={['right-start', 'right-end']}
          offset={16}
          className="sidebar-folder-popup"
          role="dialog"
          floatingRef={labelPopup}
          initialFocus={interaction === 'hover' ? -1 : 0}
          disableFocusOut={interaction === 'hover'}
          returnFocus={interaction === 'click' ? anchor : false}
          disableLayer={false}
        >
          <div
            ref={popupContent}
            onFocusCapture={() => {
              cancelTimer()
              setInteraction('click')
            }}
            className="sidebar-folder-popover"
            onPointerEnter={(event) => {
              if (event.pointerType === 'mouse') cancelTimer()
            }}
            onPointerLeave={(event) => {
              if (event.pointerType === 'mouse') leave()
            }}
          >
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
  if (editing)
    return (
      <MenuTreeEditor
        entries={entries}
        preference={preference}
        onChange={onChange}
        onDraggingChange={onDraggingChange}
      />
    )
  const available = new Map(entries.map((entry) => [entry.to, entry]))
  const hidden = new Set(preference.hidden)
  const folders = preference.folders ?? []
  const inFolders = new Set(folders.flatMap((folder) => folder.items))
  const loose = entries.filter((entry) => !hidden.has(entry.to) && !inFolders.has(entry.to))
  const roots = [
    ...new Set([
      ...preference.order,
      ...loose.map((entry) => entry.to),
      ...folders.map((folder) => folder.id),
    ]),
  ].filter(
    (id) => folders.some((folder) => folder.id === id) || loose.some((entry) => entry.to === id),
  )
  return (
    <nav className={'sidebar-menu' + (compact ? ' is-compact' : '')} aria-label="Разделы платформы">
      {roots.map((id) => {
        const folder = folders.find((folder) => folder.id === id)
        if (folder)
          return (
            <FolderNavigation
              key={id}
              folder={folder}
              entries={folder.items
                .map((id) => available.get(id))
                .filter((entry): entry is SidebarEntry => !!entry && !hidden.has(entry.to))}
              compact={compact}
              onNavigate={onNavigate}
            />
          )
        const entry = available.get(id)!
        return (
          <Link
            key={entry.to}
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
}
