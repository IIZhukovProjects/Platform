export type SqlSnapshot = { value: string; start: number; end: number }
type Change = { before: SqlSnapshot; after: SqlSnapshot; kind: string; at: number }
export class SqlHistory {
  private past: Change[] = []
  private future: Change[] = []
  reset() {
    this.past = []
    this.future = []
  }
  breakGroup() {
    const previous = this.past.at(-1)
    if (previous) previous.kind = 'boundary'
  }
  record(before: SqlSnapshot, after: SqlSnapshot, kind: string, at = performance.now()) {
    if (before.value === after.value) return
    const previous = this.past.at(-1)
    const groupable = [
      'insertText',
      'deleteContentBackward',
      'deleteContentForward',
      'insertCompositionText',
    ].includes(kind)
    if (
      previous &&
      groupable &&
      previous.kind === kind &&
      (kind === 'insertCompositionText' || at - previous.at < 750) &&
      previous.after.value === before.value &&
      (kind === 'insertCompositionText' ||
        (previous.after.start === before.start && previous.after.end === before.end)) &&
      !after.value
        .slice(Math.min(before.start, after.start), Math.max(before.start, after.start))
        .includes('\n')
    ) {
      previous.after = after
      previous.at = at
    } else {
      this.past.push({ before, after, kind, at })
      if (this.past.length > 100) this.past.shift()
    }
    this.future = []
  }
  undo() {
    const change = this.past.pop()
    if (!change) return
    this.future.push(change)
    this.breakGroup()
    return change.before
  }
  redo() {
    const change = this.future.pop()
    if (!change) return
    this.past.push({ ...change, at: -Infinity })
    return change.after
  }
}
