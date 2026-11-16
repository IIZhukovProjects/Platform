import { useEffect, useRef, useState, type MouseEvent } from 'react'
import { ArrowLeft, ArrowRight, ChevronRight, FileText, ListTree, Search, X } from 'lucide-react'
import { Link, useLocation, useNavigate } from 'react-router-dom'
import type { DocumentationPage } from '../../entities/documentation/types'
import { Busy, Empty, ErrorNotice } from '../../shared/ui'

const pageUrl = (root: string, id: string) => root + '?page=' + encodeURIComponent(id)

function includesNode(
  pages: DocumentationPage[],
  matches: (page: DocumentationPage) => boolean,
): boolean {
  return pages.some((page) => matches(page) || includesNode(page.children, matches))
}

function PageTree({
  pages,
  selected,
  query,
  root,
  close,
}: {
  pages: DocumentationPage[]
  selected?: string
  query: string
  root: string
  close?: () => void
}) {
  const [groups, setGroups] = useState<Record<string, { open: boolean; selected?: string }>>({})
  const matches = (page: DocumentationPage) => page.name.toLocaleLowerCase().includes(query)
  const branching = (items: DocumentationPage[], filter: boolean) => (
    <ul>
      {items
        .filter((page) => !filter || matches(page) || includesNode(page.children, matches))
        .map((page) => {
          const hasChildren = page.children.length > 0
          const active =
            page.id === selected || includesNode(page.children, (child) => child.id === selected)
          const preference = groups[page.id]
          const open =
            Boolean(query) ||
            (preference?.selected === selected && preference ? preference.open : active)
          const toggle = () =>
            setGroups((current) => ({ ...current, [page.id]: { open: !open, selected } }))
          return (
            <li key={page.id}>
              <div className="docs-tree-row">
                {hasChildren && page.path && (
                  <button
                    type="button"
                    className="docs-tree-caret"
                    aria-label={page.name}
                    aria-expanded={open}
                    onClick={toggle}
                  >
                    <ChevronRight size={15} />
                  </button>
                )}
                {page.path ? (
                  <Link
                    aria-current={page.id === selected ? 'page' : undefined}
                    to={pageUrl(root, page.id)}
                    onClick={close}
                  >
                    {!hasChildren && <FileText size={15} aria-hidden="true" />}
                    {page.name}
                  </Link>
                ) : (
                  <button
                    type="button"
                    className="docs-tree-group"
                    aria-expanded={open}
                    onClick={toggle}
                  >
                    <ChevronRight size={15} />
                    {page.name}
                  </button>
                )}
              </div>
              {hasChildren && open && branching(page.children, filter && !matches(page))}
            </li>
          )
        })}
    </ul>
  )
  return includesNode(pages, matches) ? (
    branching(pages, Boolean(query))
  ) : (
    <Empty>Страницы не найдены</Empty>
  )
}

function Contents({
  navigation,
  root,
  selected,
  close,
}: {
  navigation: DocumentationPage[]
  root: string
  selected?: string
  close?: () => void
}) {
  const [query, setQuery] = useState('')
  return (
    <>
      <label className="documentation-search">
        <Search aria-hidden="true" />
        <input
          aria-label="Поиск по оглавлению"
          placeholder="Найти страницу"
          value={query}
          type="search"
          onChange={(event) => setQuery(event.target.value)}
        />
      </label>
      <nav aria-label="Оглавление документации">
        <PageTree
          pages={navigation}
          selected={selected}
          query={query.trim().toLocaleLowerCase()}
          root={root}
          close={close}
        />
      </nav>
    </>
  )
}

export function MobileContents({
  root,
  navigation,
  selected,
}: {
  root: string
  navigation: DocumentationPage[]
  selected?: string
}) {
  const mobile = useRef<HTMLDialogElement>(null)
  useEffect(() => {
    const layout = window.matchMedia('(min-width: 761px)')
    const closeOnDesktop = (event: MediaQueryListEvent) => {
      if (event.matches) mobile.current?.close()
    }
    layout.addEventListener('change', closeOnDesktop)
    return () => layout.removeEventListener('change', closeOnDesktop)
  }, [])

  const [mobileOpen, setMobileOpen] = useState(false)
  return (
    <>
      <button
        className="btn docs-mobile-contents"
        type="button"
        onClick={() => {
          setMobileOpen(true)
          mobile.current?.showModal()
        }}
      >
        <ListTree size={16} aria-hidden="true" /> Оглавление
      </button>
      <dialog
        ref={mobile}
        className="docs-mobile-dialog"
        aria-labelledby="docs-contents-title"
        onClose={() => setMobileOpen(false)}
      >
        <div className="docs-mobile-dialog-header">
          <h2 id="docs-contents-title">Оглавление</h2>
          <button
            type="button"
            className="btn"
            aria-label="Закрыть оглавление"
            onClick={() => mobile.current?.close()}
          >
            <X size={17} />
          </button>
        </div>
        {mobileOpen && (
          <Contents
            navigation={navigation}
            root={root}
            selected={selected}
            close={() => mobile.current?.close()}
          />
        )}
      </dialog>
    </>
  )
}

export function ReadingPane({
  root,
  navigation,
  pages,
  selected,
  html,
  loading,
  error,
  retry,
}: {
  root: string
  navigation: DocumentationPage[]
  pages: DocumentationPage[]
  selected?: DocumentationPage
  html?: string
  loading: boolean
  error: unknown
  retry: () => void
}) {
  const article = useRef<HTMLElement>(null)
  const previousPage = useRef<string | undefined>(undefined)
  const { hash, pathname } = useLocation()
  const navigate = useNavigate()
  const [headings, setHeadings] = useState<{ id: string; title: string; nested: boolean }[]>([])
  const index = pages.findIndex((page) => page.id === selected?.id)
  const before = pages[index - 1]
  const after = index >= 0 ? pages[index + 1] : undefined

  useEffect(() => {
    const outline = Array.from(
      article.current?.querySelectorAll<HTMLElement>('h2[id], h3[id]') ?? [],
    )
      .map((heading) => ({
        id: heading.id,
        title: (heading.textContent ?? '').trim(),
        nested: heading.tagName === 'H3',
      }))
      .filter((heading) => heading.title)
    setHeadings(outline)
  }, [html, selected?.id])

  useEffect(() => {
    if (!article.current || !selected) return
    const changed = previousPage.current !== undefined && previousPage.current !== selected.id
    previousPage.current = selected.id
    let id = ''
    try {
      id = decodeURIComponent(hash.slice(1))
    } catch {
      return
    }
    if (!id && !changed) return
    const frame = requestAnimationFrame(() => {
      const target = id
        ? Array.from(article.current?.querySelectorAll('[id]') ?? []).find((node) => node.id === id)
        : article.current
      target?.scrollIntoView({ block: 'start' })
    })
    return () => cancelAnimationFrame(frame)
  }, [html, selected?.id, hash])

  function followArticleLink(event: MouseEvent<HTMLElement>) {
    if (
      event.defaultPrevented ||
      event.button !== 0 ||
      event.metaKey ||
      event.ctrlKey ||
      event.shiftKey ||
      event.altKey
    )
      return
    const link = (event.target as HTMLElement).closest('a')
    if (!link || link.target || link.hasAttribute('download')) return
    const href = link.getAttribute('href')
    if (!href) return
    try {
      const url = new URL(href, window.location.href)
      if (
        url.origin !== window.location.origin ||
        url.pathname !== pathname ||
        (!url.searchParams.has('page') && !url.hash)
      )
        return
      event.preventDefault()
      navigate(url.pathname + url.search + url.hash)
    } catch {
      return
    }
  }

  const withOutline = headings.length > 1 && html !== undefined
  return (
    <>
      <div className={'docs-reading-layout' + (withOutline ? ' docs-with-outline' : '')}>
        <aside className="docs-desktop-contents">
          <h2>Оглавление</h2>
          <Contents navigation={navigation} root={root} selected={selected?.id} />
        </aside>
        <div className="docs-article">
          <ErrorNotice error={error} retry={retry} />
          {loading && html === undefined ? (
            <Busy />
          ) : html !== undefined ? (
            <article ref={article} className="documentation-content" onClick={followArticleLink}>
              {selected && !/<h1(?:\s|>)/i.test(html) && <h1>{selected.name}</h1>}
              <div dangerouslySetInnerHTML={{ __html: html }} />
            </article>
          ) : (
            !error && <Empty>В источнике нет страниц.</Empty>
          )}
          {(before || after) && (
            <nav className="documentation-pagination" aria-label="Соседние страницы">
              {before ? (
                <Link to={pageUrl(root, before.id)}>
                  <ArrowLeft />
                  <span>
                    <small>Предыдущая</small>
                    {before.name}
                  </span>
                </Link>
              ) : (
                <span />
              )}
              {after && (
                <Link to={pageUrl(root, after.id)}>
                  <span>
                    <small>Следующая</small>
                    {after.name}
                  </span>
                  <ArrowRight />
                </Link>
              )}
            </nav>
          )}
        </div>
        {withOutline && selected && (
          <aside className="docs-outline">
            <nav aria-label="На этой странице">
              <h2>На этой странице</h2>
              <ul>
                {headings.map((heading) => {
                  const anchor = '#' + encodeURIComponent(heading.id)
                  return (
                    <li
                      key={heading.id}
                      className={heading.nested ? 'docs-outline-child' : undefined}
                    >
                      <Link
                        to={pageUrl(root, selected.id) + anchor}
                        aria-current={anchor === hash ? 'location' : undefined}
                      >
                        {heading.title}
                      </Link>
                    </li>
                  )
                })}
              </ul>
            </nav>
          </aside>
        )}
      </div>
    </>
  )
}
