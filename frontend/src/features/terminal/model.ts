import { createEffect, createEvent, createStore } from 'effector'
import { request, sessionExpired } from '../../shared/api/client'
import { single, type Envelope } from '../../shared/api/types'

interface TerminalSession {
  id: string
  websocketPath: string
  expiresAt: string
  status: string
}
export const terminalOutput = createEvent<string>()
export const terminalStatus = createEvent<'idle' | 'connecting' | 'connected' | 'closed'>()
export const terminalError = createEvent<Error | null>()
export const $terminalStatus = createStore<'idle' | 'connecting' | 'connected' | 'closed'>(
  'idle',
).on(terminalStatus, (_, s) => s)
export const $terminalError = createStore<Error | null>(null).on(terminalError, (_, e) => e)
let socket: WebSocket | null = null,
  identity: string | undefined,
  epoch = 0,
  timer: ReturnType<typeof setTimeout> | undefined
export const disconnectFx = createEffect(async () => {
  epoch++
  clearTimeout(timer)
  const ws = socket,
    id = identity
  socket = null
  identity = undefined
  ws?.close()
  terminalStatus('closed')
  if (id) await request('/terminal-sessions/' + encodeURIComponent(id), { method: 'DELETE' })
})
export const connectFx = createEffect(
  async (body: { vpsId: string; columns: number; rows: number }) => {
    await disconnectFx()
    const attempt = epoch
    terminalError(null)
    terminalStatus('connecting')
    try {
      const grant = await request<Envelope<TerminalSession>>('/terminal-sessions', {
        method: 'POST',
        body,
      })
      const session = single(grant, 'terminalSessions')
      if (!session || !grant.connectToken) throw new Error('API не выдал доступ к терминалу.')
      if (attempt !== epoch) {
        await request('/terminal-sessions/' + session.id, { method: 'DELETE' })
        return
      }
      if (
        !session.websocketPath.startsWith('/api/v1/terminal-sessions/') ||
        session.websocketPath.startsWith('//')
      )
        throw new Error('Некорректный WebSocket endpoint')
      identity = session.id
      const url = new URL(session.websocketPath, location.origin)
      url.protocol = location.protocol === 'https:' ? 'wss:' : 'ws:'
      const ws = new WebSocket(url)
      socket = ws
      const token = grant.connectToken
      timer = setTimeout(() => {
        if (attempt === epoch && ws.readyState !== WebSocket.CLOSED) {
          terminalError(new Error('Терминал не ответил на запрос подключения.'))
          void disconnectFx().catch(() => {})
        }
      }, 10000)
      ws.onopen = () => {
        if (attempt === epoch) ws.send(JSON.stringify({ type: 'authenticate', token }))
      }
      ws.onmessage = (event) => {
        if (attempt !== epoch) return
        try {
          const frame = JSON.parse(event.data)
          if (frame.type === 'ready') {
            clearTimeout(timer)
            terminalStatus('connected')
          } else if (frame.type === 'output' && typeof frame.data === 'string')
            terminalOutput(frame.data)
          else if (frame.type === 'closed') {
            terminalStatus('closed')
            ws.close()
          }
        } catch {
          terminalError(new Error('Некорректный ответ терминала.'))
          ws.close()
        }
      }
      ws.onerror = () => {
        if (attempt === epoch)
          terminalError(new Error('Не удалось установить WebSocket-соединение.'))
      }
      ws.onclose = (event) => {
        if (attempt !== epoch) return
        clearTimeout(timer)
        terminalStatus('closed')
        if (event.code !== 1000)
          terminalError(
            new Error(
              `Терминал отключён (код ${event.code}). Получите новый доступ для подключения.`,
            ),
          )
      }
    } catch (e) {
      if (attempt === epoch) {
        terminalStatus('closed')
        terminalError(e instanceof Error ? e : new Error('Ошибка терминала'))
      }
      throw e
    }
  },
)
export const terminalInput = createEvent<string>(),
  terminalResize = createEvent<{ columns: number; rows: number }>()
terminalInput.watch((data) => {
  if (socket?.readyState === WebSocket.OPEN && $terminalStatus.getState() === 'connected') {
    // Bound UTF-8 size, including pasted non-ASCII text.
    for (const part of data.match(/[\s\S]{1,2000}/gu) ?? [])
      socket.send(JSON.stringify({ type: 'input', data: part }))
  }
})
terminalResize.watch((size) => {
  if (socket?.readyState === WebSocket.OPEN && $terminalStatus.getState() === 'connected')
    socket.send(
      JSON.stringify({
        type: 'resize',
        columns: Math.max(1, Math.min(500, size.columns)),
        rows: Math.max(1, Math.min(500, size.rows)),
      }),
    )
})
sessionExpired.watch(() => void disconnectFx().catch(() => {}))

connectFx.failData.watch((error) => {
  terminalError(error)
  terminalStatus('closed')
})
disconnectFx.failData.watch((error) => terminalError(error))
