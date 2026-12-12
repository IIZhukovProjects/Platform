export type JsonToken = { text: string; kind?: 'key' | 'string' | 'number' | 'literal' }
export function jsonTokens(text: string): JsonToken[] {
  const pattern = /"|(\b(?:true|false|null)\b)|-?\b\d+(?:\.\d+)?(?:[eE][+-]?\d+)?/g
  const keySuffix = /\s*:/y
  const tokens: JsonToken[] = []
  let offset = 0
  while (tokens.length < 20000) {
    const match = pattern.exec(text)
    if (!match) break
    const index = match.index
    if (index > offset) tokens.push({ text: text.slice(offset, index) })
    let end = pattern.lastIndex
    let kind: JsonToken['kind'] = match[1] ? 'literal' : 'number'
    if (match[0] === '"') {
      kind = 'string'
      while (end < text.length) {
        const char = text[end++]
        if (char === '\\' && end < text.length && text[end] !== '\n' && text[end] !== '\r') {
          end++
        } else if (char === '"') {
          keySuffix.lastIndex = end
          if (keySuffix.test(text)) {
            kind = 'key'
            end = keySuffix.lastIndex
          }
          break
        } else if (char === '\n' || char === '\r') {
          // A malformed line in a log can be followed by valid NDJSON.
          break
        }
      }
      pattern.lastIndex = end
    }
    tokens.push({ text: text.slice(index, end), kind })
    offset = end
  }
  if (offset < text.length) tokens.push({ text: text.slice(offset) })
  return tokens
}
