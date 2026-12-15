import { createEvent } from 'effector'

export class ApiError extends Error {
  constructor(
    public status: number,
    public code: string,
    message: string,
    public fields: { path: string; message: string }[] = [],
    public requestId?: string,
    public traceId?: string,
    public operationId?: string,
  ) {
    super(message)
  }
}
export const sessionExpired = createEvent()
export const permissionsChanged = createEvent()
export const mockDetected = createEvent<boolean>()
let csrf: string | undefined
export function setCsrf(token?: string) {
  csrf = token
}
export interface RequestOptions {
  /** Pure read-job submissions may skip metadata refresh; successful writes refresh by default. */
  invalidate?: boolean
  method?: string
  body?: unknown
  revision?: number
  idempotencyKey?: string
  signal?: AbortSignal
}
export async function request<T>(path: string, options: RequestOptions = {}): Promise<T> {
  if (!path.startsWith('/') || path.startsWith('//') || /[\\#\x00-\x1f\x7f]/.test(path))
    throw new Error('Invalid API path')
  const target = new URL('/api/v1' + path, 'https://platform.invalid')
  if (!target.pathname.startsWith('/api/v1/')) throw new Error('Invalid API path')
  const method = options.method ?? 'GET'
  const requestCsrf = csrf
  const headers = new Headers({ Accept: 'application/json' })
  if (options.body !== undefined) headers.set('Content-Type', 'application/json')
  if (method !== 'GET' && csrf) headers.set('X-CSRF-Token', csrf)
  if (options.revision !== undefined) headers.set('If-Match', `"${options.revision}"`)
  if (options.idempotencyKey) headers.set('Idempotency-Key', options.idempotencyKey)
  let response: Response
  try {
    response = await fetch('/api/v1' + path, {
      method,
      headers,
      body: options.body === undefined ? undefined : JSON.stringify(options.body),
      credentials: 'same-origin',
      cache: 'no-store',
      redirect: 'error',
      signal: options.signal,
    })
  } catch (error) {
    if (error instanceof DOMException && error.name === 'AbortError') throw error
    throw new ApiError(0, 'NETWORK_ERROR', 'Не удалось связаться с API. Проверьте подключение.')
  }
  mockDetected(response.headers.get('X-Platform-Mock') === 'true')
  const text = response.status === 204 ? '' : await response.text()
  let data: any
  try {
    data = text ? JSON.parse(text) : undefined
  } catch {
    data = undefined
  }
  if (!response.ok) {
    if (
      response.status === 401 &&
      path !== '/auth/login' &&
      path !== '/auth/invitations/accept' &&
      requestCsrf === csrf
    )
      sessionExpired()
    if (
      response.status === 403 &&
      path !== '/bootstrap' &&
      path !== '/session' &&
      requestCsrf === csrf
    )
      permissionsChanged()
    const error = data?.error
    const detail = data?.detail
    const fields =
      error?.fieldErrors ??
      (Array.isArray(detail)
        ? detail.map((d: any) => ({ path: d.loc?.join('.'), message: d.msg }))
        : [])
    throw new ApiError(
      response.status,
      error?.code ?? 'REQUEST_FAILED',
      error?.message ?? (typeof detail === 'string' ? detail : `Ошибка API (${response.status})`),
      fields,
      data?.meta?.requestId ?? response.headers.get('X-Request-Id') ?? undefined,
      data?.meta?.traceId ?? response.headers.get('X-Trace-Id') ?? undefined,
      typeof error?.operationId === 'string' ? error.operationId : undefined,
    )
  }
  if (text && data === undefined)
    throw new ApiError(
      response.status,
      'INVALID_RESPONSE',
      'API вернул ответ в неизвестном формате.',
    )
  // Identity currently returns plain records; invitation storage uses Unix timestamps
  // and snake_case, unlike the VPS entity envelopes. Normalize at the API boundary.
  if (path.split('?')[0] === '/invitations' && method === 'GET' && Array.isArray(data)) {
    data = data.map((row: any) => ({
      ...row,
      userId: row.userId ?? row.user_id,
      expiresAt:
        typeof row.expires_at === 'number'
          ? new Date(row.expires_at * 1000).toISOString()
          : row.expiresAt,
      consumedAt: row.consumed_at
        ? new Date(row.consumed_at * 1000).toISOString()
        : (row.consumedAt ?? null),
    }))
  }
  return data as T
}
