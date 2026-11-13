import { test } from 'node:test'
import assert from 'node:assert/strict'
import { MAX_IMPORT_BYTES, validateImportSize } from '../src/entities/traffic/import'

test('proxy import enforces the server byte limit, including non-ASCII YAML', () => {
  assert.equal(validateImportSize(' '.repeat(10)), 'Выберите файл или вставьте конфигурацию')
  assert.equal(validateImportSize('a'.repeat(MAX_IMPORT_BYTES)), null)
  assert.ok(validateImportSize('a'.repeat(MAX_IMPORT_BYTES + 1)))
  assert.equal(validateImportSize('я'.repeat(MAX_IMPORT_BYTES / 2)), null)
  assert.ok(validateImportSize('я'.repeat(MAX_IMPORT_BYTES / 2 + 1)))
})
