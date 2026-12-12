import { test } from 'node:test'
import assert from 'node:assert/strict'
import { jsonTokens } from '../src/shared/ui/json'
test('JSON highlighting preserves escaped strings and punctuation without interpreting HTML', () => {
  const text = JSON.stringify(
    {
      message: '<img src=x onerror=alert(1)>',
      quoted: '"\\',
      enabled: false,
      number: -1.2e8,
      value: null,
    },
    null,
    2,
  )
  const tokens = jsonTokens(text)
  assert.equal(tokens.map((token) => token.text).join(''), text)
  for (const kind of ['key', 'string', 'number', 'literal'])
    assert.ok(tokens.some((token) => token.kind === kind))
  assert.ok(tokens.some((token) => token.kind === 'string' && token.text.includes('<img')))
})
test('large JSON rendering bounds token nodes and retains all original content', () => {
  const text = JSON.stringify(Array.from({ length: 30000 }, (_, i) => ({ i, value: 'sample' })))
  const tokens = jsonTokens(text)
  assert.ok(tokens.length < 20010)
  assert.equal(tokens.map((token) => token.text).join(''), text)
})
test('unterminated strings preserve escaped quotes and resume highlighting on the next line', () => {
  const incomplete = '"' + '\\"'.repeat(50000) + '\\'
  assert.deepEqual(jsonTokens(incomplete), [{ text: incomplete, kind: 'string' }])
  const log = incomplete + '\n{"status":true}'
  const tokens = jsonTokens(log)
  assert.equal(tokens.map((token) => token.text).join(''), log)
  assert.ok(tokens.some((token) => token.kind === 'key' && token.text === '"status":'))
})
