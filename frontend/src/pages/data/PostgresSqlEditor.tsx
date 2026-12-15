import { createPortal } from 'react-dom'
import { useId, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { postgresSqlTokens } from './postgres-sql'
import { sqlCompletionContext, type SqlCompletionTable } from './postgres-completion'
import { SqlHistory, type SqlSnapshot } from './sql-history'
import './postgres-sql.css'

export function PostgresSqlEditor({
  value,
  onChange,
  busy,
  id,
  tables = [],
  columns = [],
  'aria-describedby': describedBy,
}: {
  value: string
  onChange: (value: string) => void
  busy: boolean
  id?: string
  tables?: SqlCompletionTable[]
  columns?: string[]
  'aria-describedby'?: string
}) {
  const input = useRef<HTMLTextAreaElement>(null)
  const backdrop = useRef<HTMLPreElement>(null)
  const popup = useRef<HTMLDivElement>(null)
  const tokens = useMemo(() => postgresSqlTokens(value), [value])
  const history = useRef(new SqlHistory())
  const current = useRef(value)
  const before = useRef<SqlSnapshot>({ value, start: 0, end: 0 })
  const pending = useRef<SqlSnapshot | undefined>(undefined)
  const composing = useRef(false)
  const [caret, setCaret] = useState(0)
  const [open, setOpen] = useState(false)
  const [selected, setSelected] = useState(0)
  const [position, setPosition] = useState({ left: 0, top: 0, maxHeight: 240 })
  const listId = useId()
  const completion = useMemo(
    () => sqlCompletionContext(value, caret, tables, columns),
    [value, caret, tables, columns],
  )
  const visible = open && !!completion?.items.length
  const activeIndex = Math.min(selected, Math.max(0, (completion?.items.length ?? 1) - 1))
  function snapshot(): SqlSnapshot {
    const node = input.current
    return {
      value: current.current,
      start: node?.selectionStart ?? 0,
      end: node?.selectionEnd ?? 0,
    }
  }
  function capture() {
    before.current = snapshot()
  }
  function syncScroll() {
    if (!input.current || !backdrop.current) return
    backdrop.current.scrollTop = input.current.scrollTop
    backdrop.current.scrollLeft = input.current.scrollLeft
  }
  useLayoutEffect(() => {
    if (current.current !== value) {
      history.current.reset()
      current.current = value
      setOpen(false)
    }
    if (pending.current && input.current) {
      const selection = pending.current
      input.current.setSelectionRange(selection.start, selection.end)
      before.current = selection
      pending.current = undefined
    }
    syncScroll()
  }, [value])
  function apply(next: SqlSnapshot) {
    current.current = next.value
    pending.current = next
    before.current = next
    setCaret(next.start)
    setOpen(false)
    onChange(next.value)
    if (input.current && next.value === value) {
      input.current.setSelectionRange(next.start, next.end)
      pending.current = undefined
    }
  }
  function insert(index: number) {
    const item = completion?.items[index]
    if (!item || !completion) return
    const nextValue = value.slice(0, completion.start) + item.insert + value.slice(completion.end)
    if (nextValue.length > 65536) return
    const next = {
      value: nextValue,
      start: completion.start + item.insert.length,
      end: completion.start + item.insert.length,
    }
    history.current.record(snapshot(), next, 'completion')
    apply(next)
    input.current?.focus()
  }
  function measure() {
    const node = input.current
    if (!node) return
    const style = getComputedStyle(node),
      rect = node.getBoundingClientRect()
    const mirror = document.createElement('div')
    Object.assign(mirror.style, {
      position: 'fixed',
      visibility: 'hidden',
      left: '-10000px',
      top: '0',
      width: node.clientWidth + 'px',
      boxSizing: 'border-box',
      whiteSpace: 'pre-wrap',
      overflowWrap: 'anywhere',
      wordBreak: 'normal',
      font: style.font,
      fontVariantLigatures: 'none',
      tabSize: style.tabSize,
      padding: style.padding,
      border: '0',
    })
    mirror.textContent = value.slice(0, node.selectionStart)
    const marker = document.createElement('span')
    marker.textContent = '\u200b'
    mirror.append(marker)
    document.body.append(mirror)
    const lineHeight = parseFloat(style.lineHeight) || 21
    const left = rect.left + marker.offsetLeft - node.scrollLeft
    const top = rect.top + marker.offsetTop - node.scrollTop + lineHeight
    mirror.remove()
    const height = Math.min(240, window.innerHeight - 24)
    const below = window.innerHeight - top - 12
    setPosition({
      left: Math.max(
        8,
        Math.min(left, window.innerWidth - Math.min(340, window.innerWidth - 16) - 8),
      ),
      top:
        below >= Math.min(120, height) ? Math.max(8, top) : Math.max(8, top - lineHeight - height),
      maxHeight: below >= Math.min(120, height) ? Math.max(60, Math.min(height, below)) : height,
    })
  }
  useLayoutEffect(() => {
    if (!visible) return
    measure()
    const closeOnOutside = (event: PointerEvent) => {
      if (!popup.current?.contains(event.target as Node) && event.target !== input.current)
        setOpen(false)
    }
    const onScroll = () => measure()
    window.addEventListener('resize', onScroll)
    document.addEventListener('scroll', onScroll, true)
    document.addEventListener('pointerdown', closeOnOutside)
    return () => {
      window.removeEventListener('resize', onScroll)
      document.removeEventListener('scroll', onScroll, true)
      document.removeEventListener('pointerdown', closeOnOutside)
    }
  }, [visible, value, caret])
  useLayoutEffect(() => {
    popup.current?.querySelector('[aria-selected="true"]')?.scrollIntoView({ block: 'nearest' })
  }, [selected])
  return (
    <div className="postgres-sql-input">
      <pre ref={backdrop} className="postgres-sql-layer" aria-hidden="true">
        {tokens.map(({ text, kind }, index) =>
          kind ? (
            <span key={index} className={'postgres-sql-' + kind}>
              {text}
            </span>
          ) : (
            text
          ),
        )}
        {value.endsWith('\n') && '\u200b'}
      </pre>
      <textarea
        ref={input}
        className="postgres-sql-layer"
        id={id}
        aria-describedby={describedBy}
        aria-autocomplete="list"
        aria-controls={visible ? listId : undefined}
        aria-expanded={visible}
        aria-activedescendant={visible ? `${listId}-${activeIndex}` : undefined}
        name="query"
        value={value}
        required
        maxLength={65536}
        wrap="soft"
        spellCheck={false}
        autoCapitalize="off"
        autoComplete="off"
        autoCorrect="off"
        onScroll={syncScroll}
        onBeforeInput={capture}
        onPointerDown={() => {
          history.current.breakGroup()
          capture()
        }}
        onCompositionStart={() => {
          capture()
          history.current.breakGroup()
          composing.current = true
          setOpen(false)
        }}
        onCompositionEnd={() => {
          composing.current = false
          capture()
        }}
        onSelect={() => {
          before.current = snapshot()
          setCaret(input.current?.selectionStart ?? 0)
        }}
        onBlur={(event) => {
          if (!popup.current?.contains(event.relatedTarget)) setOpen(false)
        }}
        onChange={(event) => {
          const node = event.currentTarget
          const next = { value: node.value, start: node.selectionStart, end: node.selectionEnd }
          const inputType = (event.nativeEvent as InputEvent).inputType || 'insertText'
          const previous =
            before.current.value === current.current
              ? before.current
              : {
                  value: current.current,
                  start: Math.max(0, next.start - (next.value.length - current.current.length)),
                  end: Math.max(0, next.start - (next.value.length - current.current.length)),
                }
          history.current.record(
            previous,
            next,
            composing.current
              ? 'insertCompositionText'
              : inputType === 'insertText' &&
                  (previous.start !== previous.end ||
                    next.value.length - previous.value.length !== 1)
                ? 'replaceText'
                : inputType,
          )
          current.current = next.value
          before.current = next
          setCaret(next.start)
          setSelected(0)
          setOpen(
            !composing.current &&
              ['insertText', 'deleteContentBackward', 'deleteContentForward'].includes(inputType) &&
              (/[\w$.\u0080-\uFFFF]$/.test(next.value.slice(0, next.start)) ||
                /\b(?:from|join|into|update|table)\s+$/i.test(next.value.slice(0, next.start))),
          )
          onChange(next.value)
        }}
        onKeyDown={(event) => {
          if (event.nativeEvent.isComposing || composing.current) return
          if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === 'z') {
            event.preventDefault()
            const next = event.shiftKey ? history.current.redo() : history.current.undo()
            if (next) apply(next)
            return
          }
          if (event.ctrlKey && event.key === ' ') {
            event.preventDefault()
            setCaret(event.currentTarget.selectionStart)
            setSelected(0)
            setOpen(true)
            return
          }
          if (event.key === 'Enter' && (event.metaKey || event.ctrlKey)) {
            event.preventDefault()
            setOpen(false)
            if (!busy && !event.repeat) event.currentTarget.form?.requestSubmit()
            return
          }
          if (visible && completion) {
            if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
              event.preventDefault()
              setSelected(
                (index) =>
                  (index + (event.key === 'ArrowDown' ? 1 : -1) + completion.items.length) %
                  completion.items.length,
              )
              return
            }
            if (event.key === 'Enter' || event.key === 'Tab') {
              event.preventDefault()
              insert(Math.min(selected, completion.items.length - 1))
              return
            }
            if (event.key === 'Escape') {
              event.preventDefault()
              event.stopPropagation()
              setOpen(false)
              return
            }
          }
          if (
            ['ArrowLeft', 'ArrowRight', 'ArrowUp', 'ArrowDown', 'Home', 'End', 'Escape'].includes(
              event.key,
            )
          ) {
            setOpen(false)
            history.current.breakGroup()
          }
          capture()
        }}
      />
      {visible &&
        completion &&
        createPortal(
          <div
            ref={popup}
            className="postgres-sql-completions"
            style={position}
            role="listbox"
            aria-label="Подсказки SQL"
            id={listId}
          >
            {completion.items.map((item, index) => (
              <div
                role="option"
                id={`${listId}-${index}`}
                aria-selected={index === Math.min(selected, completion.items.length - 1)}
                className="postgres-sql-completion"
                key={item.kind + ':' + item.label}
                onMouseDown={(event) => {
                  event.preventDefault()
                  insert(index)
                }}
                onMouseMove={() => setSelected(index)}
              >
                <span className={'postgres-sql-completion-kind is-' + item.kind} aria-hidden="true">
                  {item.kind === 'table' ? 'T' : item.kind === 'column' ? 'C' : 'S'}
                </span>
                <span>{item.label}</span>
                <small>{item.detail}</small>
              </div>
            ))}
            <div className="postgres-sql-completion-hint">
              ↑↓ выбрать · Tab / Enter вставить · Esc закрыть
            </div>
          </div>,
          document.body,
        )}
    </div>
  )
}
