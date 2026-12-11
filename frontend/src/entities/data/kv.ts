export const keyTypes = ['string', 'hash', 'list', 'set', 'zset'] as const
export type KeyType = (typeof keyTypes)[number]
export type TTLMode = 'keep' | 'set' | 'persistent'
export type KeyValue = {
  type: string | null
  value: unknown
  editable: boolean
  truncated: boolean
  token: string | null
  size: number | null
}
const byteLength = (value: string) => new TextEncoder().encode(value).length
export function keyValidation(key: string) {
  return !key || key.includes('\0') || byteLength(key) > 1024
    ? 'Введите ключ длиной до 1024 байт, без нулевых символов.'
    : null
}
export function parseKeyValue(type: KeyType, draft: string): unknown {
  if (type === 'string') {
    if (byteLength(draft) > 65536) throw new Error('Строка не должна превышать 64 КиБ.')
    return draft
  }
  let value: unknown
  try {
    value = JSON.parse(draft)
  } catch {
    throw new Error('Введите корректный JSON.')
  }
  const mapping = type === 'hash' || type === 'zset'
  if (mapping ? !value || typeof value !== 'object' || Array.isArray(value) : !Array.isArray(value))
    throw new Error(mapping ? 'Введите JSON-объект.' : 'Введите JSON-массив строк.')
  const entries = mapping
    ? Object.entries(value as object)
    : (value as unknown[]).map((v, i) => [String(i), v])
  if (!entries.length || entries.length > 1000)
    throw new Error('Коллекция должна содержать от 1 до 1000 элементов.')
  if (
    entries.some(
      ([key, item]) =>
        (mapping && byteLength(key as string) > 65536) ||
        (type === 'zset'
          ? typeof item !== 'number' || !Number.isFinite(item)
          : typeof item !== 'string' || byteLength(item) > 65536),
    )
  )
    throw new Error(
      type === 'zset'
        ? 'Вес каждого элемента должен быть конечным числом.'
        : 'Значения должны быть строками длиной до 64 КиБ.',
    )
  return value
}
export function keyDraft(data: KeyValue): string {
  if (data.type === 'string') return typeof data.value === 'string' ? data.value : ''
  const value =
    (data.type === 'hash' || data.type === 'zset') && Array.isArray(data.value)
      ? Object.fromEntries(data.value as [string, unknown][])
      : data.value
  return JSON.stringify(value, null, 2) ?? ''
}
function containsBinary(value: unknown): boolean {
  if (!value || typeof value !== 'object') return false
  if ('type' in value && value.type === 'bytes' && 'base64' in value) return true
  return Object.values(value).some(containsBinary)
}
export function replacementIssue(data: KeyValue): string | null {
  if (containsBinary(data.value)) return 'Бинарное значение доступно только для просмотра.'

  if (data.truncated) return 'Показана часть значения. Замена по неполному содержимому недоступна.'
  if (!keyTypes.includes(data.type as KeyType))
    return 'Этот тип ключа доступен только для просмотра.'
  if (!data.editable || !data.token)
    return 'Сервер не предоставил данные для безопасного изменения.'
  if (data.type !== 'string' && data.size != null) {
    const count = Array.isArray(data.value)
      ? data.value.length
      : data.value && typeof data.value === 'object'
        ? Object.keys(data.value).length
        : -1
    if (count !== data.size) return 'Прочитана только часть коллекции. Замена недоступна.'
  }
  try {
    parseKeyValue(data.type as KeyType, keyDraft(data))
  } catch {
    return 'Значение содержит бинарные или неподдерживаемые данные. Доступен только просмотр.'
  }
  // Binary strings must not become an empty text draft.
  return data.type === 'string' && typeof data.value !== 'string'
    ? 'Бинарное значение доступно только для просмотра.'
    : null
}
export function keyTTL(ttl: number | null | undefined) {
  if (ttl === -1) return 'Без срока'
  if (ttl === -2) return 'Ключ отсутствует'
  if (ttl == null || ttl < -2) return 'Нет данных'
  if (ttl === 0) return 'Истекает'
  if (ttl < 1000) return `${ttl} мс`
  const seconds = Math.ceil(ttl / 1000)
  if (seconds < 60) return `${seconds} с`
  if (seconds < 3600) return `${Math.ceil(seconds / 60)} мин`
  if (seconds < 86400) return `${Math.ceil(seconds / 3600)} ч`
  return `${Math.ceil(seconds / 86400)} дн.`
}
export function ttlMutation(mode: TTLMode, seconds: string) {
  if (
    mode === 'set' &&
    (!/^\d+$/.test(seconds) || Number(seconds) < 1 || Number(seconds) > 315360000)
  )
    throw new Error('Укажите TTL от 1 до 315360000 секунд.')
  return { keepTTL: mode === 'keep', ttlSeconds: mode === 'set' ? Number(seconds) : null }
}

export function kvAccessMessage(resource: {
  readConnectionId: string | null
  allowedActions: string[]
}) {
  return !resource.readConnectionId
    ? 'Просмотр ещё не настроен'
    : !resource.allowedActions.includes('data.content.read')
      ? 'Нет доступа к ключам'
      : null
}

export function keyDisplay(data: KeyValue): unknown {
  if (
    (data.type === 'hash' || data.type === 'zset') &&
    Array.isArray(data.value) &&
    data.value.every((item) => Array.isArray(item) && typeof item[0] === 'string')
  )
    return Object.fromEntries(data.value as [string, unknown][])
  return data.value
}
