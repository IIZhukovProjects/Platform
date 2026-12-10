/** One active timer per URL, shared only by its mounted consumers. */
type Clock = {
  now(): number
  visible(): boolean
  schedule(callback: () => void, delay: number): () => void
}
type Entry = {
  consumers: Map<symbol, number>
  cancel?: () => void
  generation: number
  pending: boolean
  completedAt: number
}
const browserClock: Clock = {
  now: Date.now,
  visible: () => typeof document === 'undefined' || !document.hidden,
  schedule(callback, delay) {
    const timer = setTimeout(callback, delay)
    return () => clearTimeout(timer)
  },
}
export class PollingReads {
  private entries = new Map<string, Entry>()
  constructor(
    private read: (path: string) => Promise<unknown>,
    private clock: Clock = browserClock,
  ) {}

  subscribe(path: string, interval: number) {
    let entry = this.entries.get(path)
    const first = !entry
    if (!entry) {
      entry = { consumers: new Map(), generation: 0, pending: false, completedAt: 0 }
      this.entries.set(path, entry)
    }
    const current = entry
    const id = Symbol()
    current.consumers.set(id, interval)
    if (first) this.refresh(path, current)
    else this.schedule(path, current)
    return {
      interval: (value: number) => {
        if (!current.consumers.has(id)) return
        current.consumers.set(id, value)
        this.schedule(path, current)
      },
      close: () => {
        current.consumers.delete(id)
        if (!current.consumers.size) {
          current.cancel?.()
          if (this.entries.get(path) === current) this.entries.delete(path)
        } else this.schedule(path, current)
      },
    }
  }

  refreshAll() {
    // The caller has advanced the request version. A read begun before the write
    // must not satisfy this refresh; loadResource enforces that version boundary.
    for (const [path, entry] of this.entries) this.refresh(path, entry)
  }

  clear() {
    for (const entry of this.entries.values()) entry.cancel?.()
    this.entries.clear()
  }

  private refresh(path: string, entry: Entry) {
    entry.cancel?.()
    const generation = ++entry.generation
    entry.pending = true
    void this.read(path)
      .catch(() => {})
      .finally(() => {
        if (this.entries.get(path) !== entry || generation !== entry.generation) return
        entry.pending = false
        entry.completedAt = this.clock.now()
        this.schedule(path, entry)
      })
  }

  private schedule(path: string, entry: Entry) {
    entry.cancel?.()
    if (entry.pending || this.entries.get(path) !== entry) return
    const intervals = [...entry.consumers.values()].filter((value) => value > 0)
    if (!intervals.length) return
    const interval = Math.min(...intervals)
    entry.cancel = this.clock.schedule(
      () => {
        if (this.clock.visible()) this.refresh(path, entry)
        else {
          entry.completedAt = this.clock.now()
          this.schedule(path, entry)
        }
      },
      Math.max(0, entry.completedAt + interval - this.clock.now()),
    )
  }
}
