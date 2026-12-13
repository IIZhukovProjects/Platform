import { useLayoutEffect, useMemo, useRef } from 'react'
import { postgresSqlTokens } from './postgres-sql'
import './postgres-sql.css'

export function PostgresSqlEditor({
  value,
  onChange,
  busy,
  id,
  'aria-describedby': describedBy,
}: {
  value: string
  onChange: (value: string) => void
  busy: boolean
  id?: string
  'aria-describedby'?: string
}) {
  const input = useRef<HTMLTextAreaElement>(null)
  const backdrop = useRef<HTMLPreElement>(null)
  const tokens = useMemo(() => postgresSqlTokens(value), [value])

  function syncScroll() {
    if (!input.current || !backdrop.current) return
    backdrop.current.scrollTop = input.current.scrollTop
    backdrop.current.scrollLeft = input.current.scrollLeft
  }

  useLayoutEffect(syncScroll, [value])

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
        onChange={(event) => onChange(event.target.value)}
        onKeyDown={(event) => {
          if (
            event.key === 'Enter' &&
            (event.metaKey || event.ctrlKey) &&
            !event.nativeEvent.isComposing
          ) {
            event.preventDefault()
            if (!busy && !event.repeat) event.currentTarget.form?.requestSubmit()
          }
        }}
      />
    </div>
  )
}
