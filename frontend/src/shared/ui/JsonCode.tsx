import { useState, type ComponentPropsWithoutRef, type TextareaHTMLAttributes } from 'react'
import { jsonTokens } from './json'
import './json.css'
export function JsonTokens({ text }: { text: string }) {
  return (
    <>
      {jsonTokens(text).map((token, index) =>
        token.kind ? (
          <span key={index} className={'json-token-' + token.kind}>
            {token.text}
          </span>
        ) : (
          token.text
        ),
      )}
    </>
  )
}
export function JsonCode({
  value,
  text,
  className = 'log',
  ...props
}: { value?: unknown; text?: string } & ComponentPropsWithoutRef<'pre'>) {
  const source = text ?? JSON.stringify(value, null, 2) ?? 'null'
  return (
    <pre {...props} className={'json-code ' + className}>
      <code>
        <JsonTokens text={source} />
      </code>
    </pre>
  )
}
export function JsonEditor({
  value,
  defaultValue,
  onChange,
  className = '',
  rows = 4,
  ...props
}: TextareaHTMLAttributes<HTMLTextAreaElement>) {
  const [draft, setDraft] = useState(String(defaultValue ?? ''))
  const text = value === undefined ? draft : String(value)
  return (
    <div
      className={'json-editor ' + className}
      style={{ '--json-rows': rows } as React.CSSProperties}
    >
      <pre className="json-editor-layer" aria-hidden="true">
        <JsonTokens text={text} />
        {'\u200b'}
      </pre>
      <textarea
        {...props}
        className="json-editor-layer"
        rows={rows}
        value={text}
        spellCheck={false}
        onChange={(event) => {
          if (value === undefined) setDraft(event.target.value)
          onChange?.(event)
        }}
      />
    </div>
  )
}
