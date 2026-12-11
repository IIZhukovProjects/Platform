import { test } from 'node:test'
import assert from 'node:assert/strict'
import {
  keyDraft,
  keyTTL,
  keyValidation,
  parseKeyValue,
  replacementIssue,
  ttlMutation,
  type KeyValue,
} from '../src/entities/data/kv'
const string: KeyValue = {
  type: 'string',
  value: 'hello',
  editable: true,
  truncated: false,
  token: 'a'.repeat(64),
  size: 5,
}
test('KV strings are plain UTF-8 text including empty values; keys and values honor byte limits', () => {
  assert.equal(parseKeyValue('string', 'hello "world"'), 'hello "world"')
  assert.equal(parseKeyValue('string', ''), '')
  assert.equal(keyDraft(string), 'hello')
  assert.throws(() => parseKeyValue('string', 'я'.repeat(32769)), /64/)
  assert.equal(keyValidation('я'.repeat(512)), null)
  assert.ok(keyValidation('я'.repeat(513)))
  assert.ok(keyValidation('a\0b'))
})
test('KV collections enforce their native shapes and never send empty collections as implicit deletes', () => {
  assert.deepEqual(parseKeyValue('hash', '{"field":"value"}'), { field: 'value' })
  assert.deepEqual(parseKeyValue('zset', '{"a":1,"b":-0.5}'), { a: 1, b: -0.5 })
  assert.deepEqual(parseKeyValue('list', '["a","b"]'), ['a', 'b'])
  assert.throws(() => parseKeyValue('hash', '{"field":1}'))
  assert.throws(() => parseKeyValue('list', '[true]'))
  assert.throws(() => parseKeyValue('zset', '{"member":"1"}'))
  assert.throws(() => parseKeyValue('zset', '{"member":1e999}'))
  assert.throws(() => parseKeyValue('hash', '{}'))
  assert.throws(() => parseKeyValue('set', '[]'))
  assert.throws(() => parseKeyValue('set', JSON.stringify(Array(1001).fill('a'))))
})
test('KV preview cannot replace binary, incomplete, unsupported or tokenless data', () => {
  assert.equal(replacementIssue(string), null)
  assert.ok(replacementIssue({ ...string, truncated: true }))
  assert.ok(replacementIssue({ ...string, token: null }))
  assert.ok(replacementIssue({ ...string, value: { type: 'bytes', base64: '/w==' } }))
  const hash = { ...string, type: 'hash', value: [['field', 'value']], size: 1 }
  assert.equal(keyDraft(hash), '{\n  "field": "value"\n}')
  assert.equal(replacementIssue(hash), null)
  assert.ok(replacementIssue({ ...hash, size: 2 }))
  assert.ok(replacementIssue({ ...hash, value: [[{ type: 'bytes', base64: '/w==' }, 'value']] }))
  assert.ok(replacementIssue({ ...string, type: 'stream' }))
})
test('KV TTL separates keep, expire and persistence; zero never means persistence', () => {
  assert.deepEqual(ttlMutation('keep', ''), { keepTTL: true, ttlSeconds: null })
  assert.deepEqual(ttlMutation('persistent', ''), { keepTTL: false, ttlSeconds: null })
  assert.deepEqual(ttlMutation('set', '60'), { keepTTL: false, ttlSeconds: 60 })
  for (const value of ['0', '-1', '1.5', '', '315360001'])
    assert.throws(() => ttlMutation('set', value))
  assert.equal(keyTTL(-1), 'Без срока')
  assert.equal(keyTTL(0), 'Истекает')
  assert.equal(keyTTL(null), 'Нет данных')
  assert.equal(keyTTL(-2), 'Ключ отсутствует')
  assert.equal(keyTTL(100), '100 мс')
})

import { kvAccessMessage } from '../src/entities/data/kv'
test('KV distinguishes missing browsing setup from denied content access', () => {
  assert.equal(
    kvAccessMessage({ readConnectionId: null, allowedActions: ['data.resource.read'] }),
    'Просмотр ещё не настроен',
  )
  assert.equal(
    kvAccessMessage({ readConnectionId: 'connection', allowedActions: ['data.resource.read'] }),
    'Нет доступа к ключам',
  )
  assert.equal(
    kvAccessMessage({ readConnectionId: 'connection', allowedActions: ['data.content.read'] }),
    null,
  )
})
