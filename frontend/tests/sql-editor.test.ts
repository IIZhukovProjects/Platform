import { test } from 'node:test'
import assert from 'node:assert/strict'
import {
  sqlCompletionContext,
  type SqlCompletionTable,
} from '../src/pages/data/postgres-completion'
import { SqlHistory, type SqlSnapshot } from '../src/pages/data/sql-history'
const tables: SqlCompletionTable[] = [
  { schema: 'public', name: 'items', columns: ['id', 'name', 'order'] },
  { schema: 'private', name: 'Audit Log', columns: ['Event ID'] },
]
const end = (value: string): SqlSnapshot => ({ value, start: value.length, end: value.length })
const complete = (query: string, caret = query.length, catalog = tables, columns: string[] = []) =>
  sqlCompletionContext(query, caret, catalog, columns)

test('SQL completion resolves table contexts, schema qualification and quoted identifiers', () => {
  assert.equal(complete('SELECT * FROM it')?.items[0].insert, 'public.items')
  assert.equal(complete('SELECT * FROM public.it')?.items[0].insert, 'items')
  assert.equal(complete('SELECT * FROM PUBLIC.it')?.items[0].insert, 'items')
  assert.equal(complete('SELECT * FROM private."Au')?.items[0].insert, '"Audit Log"')
  const query = 'SELECT "na" FROM public.items'
  const result = complete(query, 10)!
  const item = result.items.find((item) => item.label === 'name')!
  assert.equal(
    query.slice(0, result.start) + item.insert + query.slice(result.end),
    'SELECT name FROM public.items',
  )
})
test('SQL completion replaces a complete quoted word and skips doubled quotes in its suffix', () => {
  for (const query of [
    'SELECT "nameless" FROM public.items',
    'SELECT "na""meless" FROM public.items',
  ]) {
    const result = complete(query, 10)!
    const item = result.items.find((item) => item.label === 'name')!
    assert.equal(
      query.slice(0, result.start) + item.insert + query.slice(result.end),
      'SELECT name FROM public.items',
    )
  }
  const query = 'SELECT "na""meless" FROM public.items'
  for (const caret of [11, 12]) {
    const result = complete(query, caret, tables, ['na"me'])!
    const item = result.items.find((item) => item.label === 'na"me')!
    assert.equal(
      query.slice(0, result.start) + item.insert + query.slice(result.end),
      'SELECT "na""me" FROM public.items',
    )
  }
})
test('SQL completion resolves aliases and columns, quoting reserved names', () => {
  const query = 'SELECT i.na FROM public.items AS i'
  assert.equal(complete(query, 11)?.items[0].insert, 'name')
  const implicit = 'SELECT i.or FROM public.items i'
  assert.equal(complete(implicit, 11)?.items[0].insert, '"order"')
  const quoted = 'SELECT a."Ev FROM private."Audit Log" AS a'
  assert.equal(complete(quoted, 12)?.items[0].insert, '"Event ID"')
})
test('SQL completion stays out of literals and comments and replaces the whole current word', () => {
  for (const query of [
    "SELECT 'it",
    "SELECT E'it\\'abc",
    'SELECT $$items',
    '-- items',
    '/* outer /* inner */',
  ])
    assert.equal(complete(query), null)
  const query = 'SELECT nameless FROM public.items'
  const result = complete(query, 9)!
  const item = result.items.find((item) => item.label === 'name')!
  assert.equal(
    query.slice(0, result.start) + item.insert + query.slice(result.end),
    'SELECT name FROM public.items',
  )
})
test('large catalogs leave columns and syntax available outside table context', () => {
  const catalog = Array.from({ length: 200 }, (_, i) => ({ schema: 'public', name: 'items' + i }))
  const result = complete('SELECT ', 7, catalog, ['id', 'name'])!
  assert.equal(result.items[0].kind, 'column')
  assert(result.items.some((item) => item.kind === 'syntax'))
  assert(complete('FROM ', 5, catalog)?.items.every((item) => item.kind === 'table'))
})
test('history groups rapid adjacent typing and retains selection snapshots for undo and redo', () => {
  const history = new SqlHistory()
  const before = end('')
  history.record(before, end('S'), 'insertText', 0)
  history.record(end('S'), end('SE'), 'insertText', 100)
  history.record(end('SE'), end('SEL'), 'insertText', 400)
  assert.deepEqual(history.undo(), before)
  assert.deepEqual(history.redo(), end('SEL'))
  assert.equal(history.redo(), undefined)
})
test('history breaks at idle time, caret movement, explicit boundaries and action changes', () => {
  const history = new SqlHistory()
  history.record(end(''), end('S'), 'insertText', 0)
  history.record(end('S'), end('SE'), 'insertText', 750)
  assert.equal(history.undo()?.value, 'S')
  history.record(
    { value: 'S', start: 0, end: 0 },
    { value: 'AS', start: 1, end: 1 },
    'insertText',
    800,
  )
  assert.deepEqual(history.undo(), { value: 'S', start: 0, end: 0 })
  history.breakGroup()
  history.record(end('S'), end('SELECT'), 'completion', 900)
  history.record(end('SELECT'), end('SELECT '), 'insertText', 950)
  assert.equal(history.undo()?.value, 'SELECT')
  assert.equal(history.undo()?.value, 'S')
})
test('editing after undo clears redo and composition is a single explicit transaction', () => {
  const history = new SqlHistory()
  history.record(end(''), end('a'), 'insertText', 0)
  history.record(end('a'), end('ab'), 'completion', 1)
  history.undo()
  history.record(end('a'), end('ac'), 'insertText', 2)
  assert.equal(history.redo(), undefined)
  history.reset()
  history.record(end(''), end('に'), 'insertCompositionText', 0)
  history.record(end('に'), end('日本'), 'insertCompositionText', 5000)
  assert.equal(history.undo()?.value, '')
  history.redo()
  history.breakGroup()
  history.record(end('日本'), end('日本語'), 'insertCompositionText', 5100)
  assert.equal(history.undo()?.value, '日本')
})
