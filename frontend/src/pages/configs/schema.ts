export type Values = Record<string, unknown>
export type Schema = {
  type?: string | string[]
  title?: string
  description?: string
  default?: unknown
  enum?: unknown[]
  const?: unknown
  anyOf?: Definition[]
  properties?: Record<string, Definition>
  required?: string[]
  items?: Definition
  additionalProperties?: Definition
  minimum?: number
  maximum?: number
  exclusiveMinimum?: number
  exclusiveMaximum?: number
  multipleOf?: number
  minLength?: number
  maxLength?: number
  minItems?: number
  maxItems?: number
  minProperties?: number
  maxProperties?: number
}
type Definition = Schema | boolean

export const isObject = (value: unknown): value is Values =>
  value !== null && typeof value === 'object' && !Array.isArray(value)

export function jsonEqual(a: unknown, b: unknown): boolean {
  if (a === b) return true
  if (Array.isArray(a) && Array.isArray(b))
    return a.length === b.length && a.every((item, index) => jsonEqual(item, b[index]))
  if (isObject(a) && isObject(b))
    return (
      Object.keys(a).length === Object.keys(b).length &&
      Object.keys(a).every((key) => Object.hasOwn(b, key) && jsonEqual(a[key], b[key]))
    )
  return false
}

export function withDefaults(value: unknown, schema: Definition, requiredOnly = false): unknown {
  if (typeof schema !== 'object') return value
  if (Array.isArray(value) && schema.items !== undefined)
    return value.map((item) => withDefaults(item, schema.items!, requiredOnly))
  if (!isObject(value)) return value
  const fields = schema.properties ?? {}
  const entries = Object.entries(value).map(([key, item]) => [
    key,
    withDefaults(
      item,
      Object.hasOwn(fields, key) ? fields[key] : (schema.additionalProperties ?? true),
      requiredOnly,
    ),
  ])
  for (const [key, field] of Object.entries(fields)) {
    if (Object.hasOwn(value, key) || typeof field !== 'object') continue
    if (requiredOnly && !schema.required?.includes(key)) continue
    if (Object.hasOwn(field, 'default'))
      entries.push([key, withDefaults(field.default, field, requiredOnly)])
  }
  return Object.fromEntries(entries)
}

const types: Record<string, (value: unknown) => boolean> = {
  object: isObject,
  array: Array.isArray,
  integer: Number.isInteger,
  number: Number.isFinite,
  boolean: (value) => typeof value === 'boolean',
  string: (value) => typeof value === 'string',
  null: (value) => value === null,
}
const limits = [
  ['minimum', 'минимум', (value: number, limit: number) => value >= limit],
  ['maximum', 'максимум', (value: number, limit: number) => value <= limit],
  ['exclusiveMinimum', 'строго больше', (value: number, limit: number) => value > limit],
  ['exclusiveMaximum', 'строго меньше', (value: number, limit: number) => value < limit],
  ['multipleOf', 'кратно', (value: number, limit: number) => Number.isInteger(value / limit)],
] as const
const counts = {
  string: ['minLength', 'maxLength', 'символов'],
  array: ['minItems', 'maxItems', 'элементов'],
  object: ['minProperties', 'maxProperties', 'полей'],
} as const

export function schemaHint(schema: Definition): string {
  if (typeof schema === 'boolean') return schema ? 'Любое значение' : 'Запрещено'
  const type = Array.isArray(schema.type) ? schema.type.join(' | ') : schema.type
  const alternatives = schema.anyOf?.map(schemaHint).join(' / ')
  return [
    type ?? (alternatives ? 'Один из вариантов: ' + alternatives : undefined),
    Object.hasOwn(schema, 'const') ? 'Значение: ' + JSON.stringify(schema.const) : undefined,
    schema.enum
      ? 'Варианты: ' + schema.enum.map((value) => JSON.stringify(value)).join(', ')
      : undefined,
    ...limits.flatMap(([key, label]) =>
      schema[key] === undefined ? [] : [label + ' ' + schema[key]],
    ),
    ...Object.values(counts).flatMap(([min, max, label]) => [
      ...(schema[min] === undefined ? [] : ['мин. ' + schema[min] + ' ' + label]),
      ...(schema[max] === undefined ? [] : ['макс. ' + schema[max] + ' ' + label]),
    ]),
  ]
    .filter(Boolean)
    .join(' · ')
}

export function readConfig(text: string): { values?: Values; error?: string } {
  try {
    const values: unknown = JSON.parse(text)
    if (!isObject(values)) return { error: 'Корневое значение должно быть JSON-объектом.' }
    const pending: [unknown, number][] = [[values, 0]]
    let count = 0
    while (pending.length) {
      const [node, depth] = pending.pop()!
      if (++count > 4096 || depth > 24)
        return { error: 'Конфигурация слишком большая или вложенная.' }
      if (typeof node === 'number' && !Number.isFinite(node))
        return { error: 'Число выходит за допустимый диапазон.' }
      if (Array.isArray(node) || isObject(node)) {
        for (const child of Object.values(node)) pending.push([child, depth + 1])
      }
    }
    return { values }
  } catch {
    return { error: 'Некорректный JSON. Проверьте кавычки, запятые и скобки.' }
  }
}

export function validateConfig(values: unknown, schema: Definition): string[] {
  let checks = 0
  function check(value: unknown, field: Definition, path: string): string[] {
    if (++checks > 50000) throw new Error()
    const errors: string[] = []
    const fail = (reason: string) => errors.push(path + ': ' + reason)
    if (field === true) return errors
    if (field === false) return [path + ': значение запрещено']
    if (field.type && ![field.type].flat().some((type) => types[type]?.(value)))
      return [path + ': ожидается ' + [field.type].flat().join(' или ')]
    if (Object.hasOwn(field, 'const') && !jsonEqual(value, field.const))
      fail('ожидается значение ' + JSON.stringify(field.const))
    if (field.enum && !field.enum.some((item) => jsonEqual(item, value)))
      fail('допустимые значения: ' + field.enum.map((item) => JSON.stringify(item)).join(', '))
    if (field.anyOf && !field.anyOf.some((option) => check(value, option, path).length === 0))
      fail('значение не соответствует ни одному из вариантов схемы')
    if (typeof value === 'number') {
      for (const [key, label, valid] of limits) {
        const limit = field[key]
        if (limit !== undefined && !valid(value, limit)) fail(label + ' ' + limit)
      }
    }
    const count =
      typeof value === 'string'
        ? [...value].length
        : Array.isArray(value)
          ? value.length
          : isObject(value)
            ? Object.keys(value).length
            : undefined
    if (count !== undefined) {
      const [min, max, label] =
        counts[typeof value === 'string' ? 'string' : Array.isArray(value) ? 'array' : 'object']
      if (field[min] !== undefined && count < field[min])
        fail('нужно минимум ' + field[min] + ' ' + label)
      if (field[max] !== undefined && count > field[max])
        fail('допустимо максимум ' + field[max] + ' ' + label)
    }
    if (Array.isArray(value) && field.items !== undefined)
      value.forEach((item, index) =>
        errors.push(...check(item, field.items!, path + '[' + index + ']')),
      )
    if (isObject(value)) {
      const properties = field.properties ?? {}
      for (const key of field.required ?? [])
        if (!Object.hasOwn(value, key)) errors.push(path + '.' + key + ': обязательное поле')
      for (const [key, item] of Object.entries(value)) {
        const itemPath = path + '.' + key
        if (Object.hasOwn(properties, key)) errors.push(...check(item, properties[key], itemPath))
        else if (field.additionalProperties === false)
          errors.push(itemPath + ': поле отсутствует в схеме')
        else if (typeof field.additionalProperties === 'object')
          errors.push(...check(item, field.additionalProperties, itemPath))
      }
    }
    return errors
  }
  try {
    return check(values, schema, '$')
  } catch {
    return ['Схема слишком сложная для предпросмотра.']
  }
}
