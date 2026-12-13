type Kind = 'keyword' | 'comment' | 'string' | 'identifier' | 'number' | 'parameter'
type Token = { text: string; kind?: Kind }

const keywords = new Set(
  (
    'all alter analyze and any array as asc begin between by case cast check coalesce collate column ' +
    'commit conflict constraint create cross current_date current_timestamp current_user database default delete desc ' +
    'distinct do drop else end except exists explain false fetch filter first following for foreign from full grant group ' +
    'groups having ilike in index inner insert intersect into is join key lateral left like limit materialized merge ' +
    'natural not nothing null nullif nulls offset on only or order outer over partition preceding primary range recursive ' +
    'references returning revoke right rollback row rows schema select set table then true truncate union unique update ' +
    'using values view when where window with within'
  ).split(' '),
)

const quoted = /(?:[eEbBxXnN](?=')|[uU]&(?=['"]))?['"]/y
const dollarQuoted = /\$(?:[a-zA-Z_\u0080-\uFFFF][\w\u0080-\uFFFF]*)?\$/y
const parameter = /\$\d+/y
const number =
  /(?:0[xX][\da-fA-F_]+|0[bB][01_]+|0[oO][0-7_]+|(?:\d[\d_]*(?:\.[\d_]*)?|\.\d[\d_]*)(?:[eE][+-]?\d[\d_]*)?)/y
const word = /[a-zA-Z_\u0080-\uFFFF][\w$\u0080-\uFFFF]*/y
const lineComment = /--[^\r\n]*/y

function match(pattern: RegExp, text: string, start: number) {
  pattern.lastIndex = start
  return pattern.exec(text)?.[0]
}

function quoteEnd(text: string, offset: number, quote: string, escapes: boolean) {
  while (offset < text.length) {
    const character = text[offset++]
    if (escapes && character === '\\') {
      offset++
    } else if (character === quote) {
      if (text[offset] !== quote) break
      offset++
    }
  }
  return Math.min(offset, text.length)
}

function blockCommentEnd(text: string, offset: number) {
  let depth = 1
  while (offset < text.length && depth > 0) {
    const pair = text.slice(offset, offset + 2)
    if (pair === '/*' || pair === '*/') {
      depth += pair === '/*' ? 1 : -1
      offset += 2
    } else {
      offset++
    }
  }
  return offset
}

function readToken(text: string, start: number): { end: number; kind?: Kind } {
  const comment = match(lineComment, text, start)
  if (comment) return { end: start + comment.length, kind: 'comment' }
  if (text.startsWith('/*', start)) {
    return { end: blockCommentEnd(text, start + 2), kind: 'comment' }
  }

  const prefix = match(quoted, text, start)
  if (prefix) {
    const quote = prefix.at(-1)!
    return {
      end: quoteEnd(
        text,
        start + prefix.length,
        quote,
        prefix.length === 2 && /^[eE]/.test(prefix),
      ),
      kind: quote === '"' ? 'identifier' : 'string',
    }
  }

  if (text[start] === '$') {
    const delimiter = match(dollarQuoted, text, start)
    if (delimiter) {
      const closing = text.indexOf(delimiter, start + delimiter.length)
      return { end: closing < 0 ? text.length : closing + delimiter.length, kind: 'string' }
    }
    const position = match(parameter, text, start)
    if (position) return { end: start + position.length, kind: 'parameter' }
  }

  const numeric = match(number, text, start)
  if (numeric) return { end: start + numeric.length, kind: 'number' }
  const identifier = match(word, text, start)
  if (identifier)
    return {
      end: start + identifier.length,
      kind: keywords.has(identifier.toLowerCase()) ? 'keyword' : undefined,
    }

  return { end: start + 1 }
}

export function postgresSqlTokens(text: string): Token[] {
  const tokens: Token[] = []
  let plain = 0
  for (let offset = 0; offset < text.length && tokens.length < 4000;) {
    const { end, kind } = readToken(text, offset)
    if (kind) {
      if (plain < offset) tokens.push({ text: text.slice(plain, offset) })
      tokens.push({ text: text.slice(offset, end), kind })
      plain = end
    }
    offset = end
  }
  if (plain < text.length) tokens.push({ text: text.slice(plain) })
  return tokens
}
