import { useUnit } from 'effector-react'
import { useEffect, useRef, useState } from 'react'
import { $session } from '../../entities/session/model'
import { ApiError, request, sessionExpired } from './client'
import { clearCache, invalidate } from './model'
import { PollingReads } from './polling'

type Item = { id: string }
type Page<T> = { items: T[]; nextCursor: string | null; hasMore?: boolean }
type View<T> = { key: string | null; pages: Page<T>[]; loading: boolean; error?: Error }

export const isPageAccessError = (error: unknown) =>
  error instanceof ApiError && [401, 403, 404].includes(error.status)

export function usePaginationSession() {
  const session = useUnit($session)
  return session
    ? JSON.stringify([
        session.user.id,
        session.session.id,
        session.session.permissions,
        session.scopedPermissions,
      ])
    : null
}

export function useCursorPages<T extends Item>({
  path,
  decode,
  interval = 0,
}: {
  path: string | null
  decode: (response: unknown) => Page<T>
  interval?: number
}) {
  const session = usePaginationSession()
  const key = session && path ? JSON.stringify([session, path]) : null
  const [view, setView] = useState<View<T>>({ key, pages: [], loading: !!key })
  if (view.key !== key) setView({ key, pages: [], loading: !!key })
  const actions = useRef<{ key: string; loadMore: () => void; retry: () => void }>(null)

  useEffect(() => {
    if (!key || !path) return
    let pages: Page<T>[] = []
    let pending: AbortController | undefined
    let error: Error | undefined
    let failedPage = 0
    let pollPage = 0

    const publish = () => setView({ key, pages, loading: !!pending, error })
    const read = async (index: number) => {
      let cursor = index ? pages[index - 1]?.nextCursor : null
      if (pending || (index && !cursor)) return
      const controller = new AbortController()
      pending = controller
      error = undefined
      publish()
      const fetchPage = async () => {
        const url = cursor
          ? path + (path.includes('?') ? '&' : '?') + new URLSearchParams({ cursor })
          : path
        return decode(await request(url, { signal: controller.signal }))
      }
      try {
        let next: Page<T>
        try {
          next = await fetchPage()
        } catch (cause) {
          if (
            controller.signal.aborted ||
            !cursor ||
            !(cause instanceof ApiError) ||
            cause.status !== 422
          )
            throw cause
          // A scoped or expired continuation can only be restarted at the head.
          pages = []
          cursor = null
          index = 0
          publish()
          next = await fetchPage()
        }
        if (controller.signal.aborted) return
        const prefix = pages.slice(0, index)
        const previous = pages[index]
        const seen = new Set(prefix.flatMap((page) => page.items.map(({ id }) => id)))
        const advances = next.items.some(({ id }) => !seen.has(id))
        const cursorRepeats =
          next.nextCursor === cursor || prefix.some((page) => page.nextCursor === next.nextCursor)
        const page = {
          items: next.items,
          nextCursor: advances && !cursorRepeats && next.hasMore !== false ? next.nextCursor : null,
        }
        // A changed boundary invalidates the dependent tail. Keeping it would skip
        // records when a new operation shifts the head or changes filter membership.
        const sameBoundary =
          previous?.items.at(-1)?.id === page.items.at(-1)?.id &&
          Boolean(previous?.nextCursor) === Boolean(page.nextCursor)
        pages =
          previous && sameBoundary
            ? [...prefix, page, ...pages.slice(index + 1)]
            : [...prefix, page]
        pollPage = index + 1 < pages.length ? index + 1 : 0
      } catch (cause) {
        if (controller.signal.aborted) return
        error = cause instanceof Error ? cause : new Error('Не удалось загрузить список.')
        failedPage = index
        if (isPageAccessError(cause)) {
          pages = []
          failedPage = pollPage = 0
        }
      } finally {
        if (pending === controller) {
          pending = undefined
          publish()
        }
      }
    }
    const reset = () => {
      pending?.abort()
      pending = undefined
      pages = []
      pollPage = failedPage = 0
      error = undefined
    }
    const refresh = () => {
      reset()
      void read(0)
    }
    const clear = clearCache.watch(() => {
      reset()
      publish()
    })
    const expired = sessionExpired.watch(() => {
      reset()
      publish()
    })
    const changed = invalidate.watch(refresh)
    const polling = new PollingReads(() =>
      isPageAccessError(error) ? Promise.resolve() : read(error ? failedPage : pollPage),
    ).subscribe(path, interval)
    actions.current = {
      key,
      loadMore: () => void read(pages.length),
      retry: () => void read(error ? failedPage : 0),
    }
    return () => {
      reset()
      polling.close()
      clear.unsubscribe()
      expired.unsubscribe()
      changed.unsubscribe()
      actions.current = null
    }
  }, [decode, interval, key, path])

  const current = view?.key === key ? view : undefined
  const pages = current?.pages ?? []
  const items = new Map<string, T>()
  for (const page of pages) for (const item of page.items) items.set(item.id, item)
  return {
    items: [...items.values()],
    ready: pages.length > 0,
    loading: !!key && (current?.loading ?? true),
    hasMore: !!pages.at(-1)?.nextCursor,
    error: current?.error,
    loadMore: () => {
      if (actions.current?.key === key) actions.current.loadMore()
    },
    retry: () => {
      if (actions.current?.key === key) actions.current.retry()
    },
  }
}
