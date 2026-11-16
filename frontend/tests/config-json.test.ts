import { test } from 'node:test'
import assert from 'node:assert/strict'
import {
  jsonEqual,
  readConfig,
  validateConfig,
  withDefaults,
  type Schema,
} from '../src/pages/configs/schema'

const schema: Schema = {
  type: 'object',
  additionalProperties: false,
  required: ['enabled', 'items'],
  properties: {
    enabled: { type: 'boolean', default: false },
    optional: { type: 'string', default: '' },
    items: {
      type: 'array',
      minItems: 1,
      items: {
        type: 'object',
        additionalProperties: false,
        required: ['size'],
        properties: {
          size: { anyOf: [{ type: 'integer', minimum: 2 }, { const: 'auto' }], default: 'auto' },
        },
      },
    },
  },
}

test('fills missing defaults without overwriting values or forcing optional fields on preview', () => {
  const values = { enabled: true, items: [{}] }
  const preview = withDefaults(values, schema, true)
  assert.deepEqual(preview, { enabled: true, items: [{ size: 'auto' }] })
  assert.deepEqual(withDefaults({ items: [{}] }, schema), {
    enabled: false,
    optional: '',
    items: [{ size: 'auto' }],
  })
  assert.deepEqual(values, { enabled: true, items: [{}] })
  assert.deepEqual(validateConfig(preview, schema), [])
})

test('validates required fields, nested paths, alternatives and unsupported keys', () => {
  assert.deepEqual(validateConfig({ items: [{ size: 1, extra: true }] }, schema), [
    '$.enabled: обязательное поле',
    '$.items[0].size: значение не соответствует ни одному из вариантов схемы',
    '$.items[0].extra: поле отсутствует в схеме',
  ])
  assert.ok(readConfig('{"enabled":}').error)
  assert.ok(readConfig('[]').error)
  assert.ok(readConfig('{"n":1e999}').error)
  assert.ok(!jsonEqual({ enabled: false }, { enabled: 0 }))
  assert.ok(jsonEqual({ enabled: false, items: [] }, { items: [], enabled: false }))
})
