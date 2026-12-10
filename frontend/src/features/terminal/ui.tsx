import { ControlButton } from '../../shared/ui/controls'
import { useEffect, useRef, useState } from 'react'
import { useUnit } from 'effector-react'
import { Terminal } from '@xterm/xterm'
import { FitAddon } from '@xterm/addon-fit'
import '@xterm/xterm/css/xterm.css'
import type { Vps } from '../../shared/api/types'
import { Panel, Status, ErrorNotice } from '../../shared/ui'
import {
  $terminalStatus,
  $terminalError,
  connectFx,
  disconnectFx,
  terminalOutput,
  terminalInput,
  terminalResize,
} from './model'

export function TerminalPanel({ host }: { host: Vps }) {
  const element = useRef<HTMLDivElement>(null),
    terminal = useRef<Terminal | null>(null),
    fit = useRef<FitAddon | null>(null)
  const [status, error, busy] = useUnit([$terminalStatus, $terminalError, connectFx.pending]),
    [cleanupError, setCleanupError] = useState<unknown>()
  useEffect(() => {
    const term = new Terminal({
        fontFamily: 'ui-monospace, SFMono-Regular, monospace',
        fontSize: 12,
        scrollback: 3000,
        cursorBlink: true,
        theme: { background: '#192231', foreground: '#e2e8f0' },
      }),
      addon = new FitAddon()
    terminal.current = term
    fit.current = addon
    term.loadAddon(addon)
    term.open(element.current!)
    addon.fit()
    const output = terminalOutput.watch((data) => term.write(data)),
      input = term.onData((data) => terminalInput(data)),
      resize = term.onResize((size) => terminalResize({ columns: size.cols, rows: size.rows }))
    let fitFrame = 0
    const observer = new ResizeObserver(() => {
      cancelAnimationFrame(fitFrame)
      fitFrame = requestAnimationFrame(() => {
        if (element.current?.offsetWidth) addon.fit()
      })
    })
    observer.observe(element.current!)
    return () => {
      void disconnectFx().catch(() => {})
      output.unsubscribe()
      input.dispose()
      resize.dispose()
      observer.disconnect()
      cancelAnimationFrame(fitFrame)
      term.dispose()
      terminal.current = null
    }
  }, [host.id])
  return (
    <>
      <div className="mobile-only notice">Терминал доступен в полной версии.</div>
      <div className="desktop-control">
        <Panel title="Терминал" action={<Status value={status} />}>
          <div className="terminal-toolbar">
            <ControlButton
              className="btn primary"
              disabled={
                busy || status === 'connected' || !host.allowedActions.includes('terminal.create')
              }
              onClick={() => {
                setCleanupError(undefined)
                terminal.current?.clear()
                fit.current?.fit()
                void connectFx({
                  vpsId: host.id,
                  columns: Math.min(500, terminal.current?.cols ?? 80),
                  rows: Math.min(500, terminal.current?.rows ?? 24),
                })
                  .then(() => terminal.current?.focus())
                  .catch(() => {})
              }}
            >
              Подключить
            </ControlButton>
            <ControlButton
              className="btn"
              disabled={status === 'idle' || status === 'closed'}
              onClick={() => void disconnectFx().catch(setCleanupError)}
            >
              Отключить
            </ControlButton>
            <span className="subtitle">Содержимое терминала не записывается платформой.</span>
          </div>
          <ErrorNotice error={error ?? cleanupError} />
          <div ref={element} className="terminal-surface" aria-label="Терминал VPS" />
        </Panel>
      </div>
    </>
  )
}
