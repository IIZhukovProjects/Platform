import { postgresSqlTokens } from './postgres-sql'

export type SqlCompletionTable = { schema?: string; name: string; columns?: string[] }
export type SqlCompletion = {
  label: string
  insert: string
  kind: 'table' | 'column' | 'syntax'
  detail?: string
}
const phrases = [
  'SELECT',
  'FROM',
  'WHERE',
  'JOIN',
  'LEFT JOIN',
  'RIGHT JOIN',
  'INNER JOIN',
  'ON',
  'AS',
  'AND',
  'OR',
  'NOT',
  'NULL',
  'IS NULL',
  'IS NOT NULL',
  'INSERT INTO',
  'VALUES',
  'UPDATE',
  'SET',
  'DELETE FROM',
  'RETURNING',
  'ORDER BY',
  'GROUP BY',
  'HAVING',
  'LIMIT',
  'OFFSET',
  'DISTINCT',
  'WITH',
  'UNION ALL',
  'CASE',
  'WHEN',
  'THEN',
  'ELSE',
  'END',
  'ASC',
  'DESC',
  'CREATE TABLE',
  'ALTER TABLE',
  'DROP TABLE',
  'BEGIN',
  'COMMIT',
  'ROLLBACK',
  'EXPLAIN',
  'COUNT',
  'SUM',
  'AVG',
  'MIN',
  'MAX',
  'COALESCE',
  'NOW',
]
const identifier = '(?:"(?:[^"]|"")*"|[\\w$\\u0080-\\uFFFF]+)'
const unquote = (text: string) =>
  text.startsWith('"') ? text.slice(1, -1).replaceAll('""', '"') : text.toLowerCase()
const quote = (text: string) =>
  /^[a-z_][a-z0-9_$]*$/.test(text) &&
  !postgresSqlTokens(text).some((token) => token.kind === 'keyword') &&
  ![
    'user',
    'authorization',
    'session_user',
    'current_role',
    'localtime',
    'localtimestamp',
  ].includes(text)
    ? text
    : '"' + text.replaceAll('"', '""') + '"'
export function sqlCompletionContext(
  text: string,
  caret: number,
  tables: SqlCompletionTable[] = [],
  columns: string[] = [],
) {
  const before = text.slice(0, caret)
  const last = postgresSqlTokens(before).at(-1)
  if (last?.kind === 'comment') return null
  if (last?.kind === 'string') return null
  // Read the complete quoted identifier, including the suffix after the caret.
  // Escaped quotes are part of its name, never the closing delimiter.
  let quoted: { start: number; end?: number } | undefined
  let offset = 0
  for (const token of postgresSqlTokens(text)) {
    if (
      token.kind === 'identifier' &&
      token.text.startsWith('"') &&
      caret > offset &&
      caret <= offset + token.text.length
    ) {
      let closing: number | undefined
      for (let at = offset + 1; at < offset + token.text.length; at++) {
        if (text[at] !== '"') continue
        if (text[at + 1] === '"') {
          at++
          continue
        }
        closing = at + 1
        break
      }
      if (closing === undefined || caret < closing) quoted = { start: offset, end: closing }
      break
    }
    offset += token.text.length
  }
  const fragment = quoted
    ? before.slice(quoted.start + 1).replaceAll('""', '"')
    : (before.match(/[\w$\u0080-\uFFFF]*$/)?.[0] ?? '')
  const start = quoted?.start ?? caret - fragment.length
  const end =
    quoted?.end ?? caret + (text.slice(caret).match(/^[\w$\u0080-\uFFFF]*/)?.[0].length ?? 0)
  const head = before.slice(0, start)
  const qualifier = head.match(new RegExp('(' + identifier + ')\\.\\s*$'))?.[1]
  const inTables =
    /\b(?:from|join|update|into|table)\s+$/i.test(head) ||
    (!!qualifier && /\b(?:from|join|update|into|table)\s+(?:"[^"]*"|[\w$]+)\.\s*$/i.test(head))
  const suggestions: SqlCompletion[] = []
  const matchingTables = qualifier
    ? tables.filter((table) => table.schema === unquote(qualifier))
    : tables
  if (inTables || !qualifier) {
    for (const table of matchingTables) {
      const qualified = table.schema ? table.schema + '.' + table.name : table.name
      if (
        !fragment ||
        table.name.toLowerCase().startsWith(fragment.toLowerCase()) ||
        qualified.toLowerCase().startsWith(fragment.toLowerCase())
      )
        suggestions.push({
          label: qualified,
          insert: qualifier
            ? quote(table.name)
            : (table.schema ? quote(table.schema) + '.' : '') + quote(table.name),
          kind: 'table',
          detail: 'Таблица',
        })
    }
  }
  if (!inTables) {
    const candidates = new Set<string>()
    if (qualifier) {
      const name = unquote(qualifier)
      const sourcePattern = new RegExp(
        '\\b(?:from|join|update|into)\\s+(' +
          identifier +
          ')(?:\\.(' +
          identifier +
          '))?(?:\\s+(?:as\\s+)?(' +
          identifier +
          '))?',
        'gi',
      )
      for (const match of text.matchAll(sourcePattern)) {
        const tableName = unquote(match[2] ?? match[1])
        const schemaName = match[2] ? unquote(match[1]) : undefined
        if (tableName !== name && (!match[3] || unquote(match[3]) !== name)) continue
        for (const table of tables.filter(
          (table) => table.name === tableName && (!schemaName || table.schema === schemaName),
        ))
          for (const column of table.columns ?? []) candidates.add(column)
      }
      for (const table of tables.filter((table) => table.name === name))
        for (const column of table.columns ?? []) candidates.add(column)
    } else {
      for (const column of columns) candidates.add(column)
      const mentioned = new Set(
        [
          ...text.matchAll(
            new RegExp(
              '\\b(?:from|join|update|into)\\s+(?:' + identifier + '\\.)?(' + identifier + ')',
              'gi',
            ),
          ),
        ].map((match) => unquote(match[1])),
      )
      for (const table of tables.filter((table) => mentioned.has(table.name)))
        for (const column of table.columns ?? []) candidates.add(column)
    }
    for (const name of candidates)
      if (name.toLowerCase().startsWith(fragment.toLowerCase()))
        suggestions.push({ label: name, insert: quote(name), kind: 'column', detail: 'Колонка' })
    if (!qualifier)
      for (const word of phrases)
        if (word.toLowerCase().startsWith(fragment.toLowerCase()))
          suggestions.push({ label: word, insert: word, kind: 'syntax', detail: 'SQL' })
  }
  const seen = new Set<string>()
  return {
    start,
    end,
    fragment,
    items: suggestions
      .sort((a, b) =>
        inTables
          ? 0
          : { column: 0, syntax: 1, table: 2 }[a.kind] - { column: 0, syntax: 1, table: 2 }[b.kind],
      )
      .filter((item) => {
        const key = item.insert
        if (seen.has(key)) return false
        seen.add(key)
        return true
      })
      .slice(0, 40),
  }
}
