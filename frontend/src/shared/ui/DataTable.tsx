import { Table as GravityTable, useTable } from '@gravity-ui/table'
import { useNavigate } from 'react-router-dom'
import type { ColumnDef } from '@gravity-ui/table/tanstack'
import type { ReactNode, TdHTMLAttributes } from 'react'

export function DataTable<T>({
  columns,
  data,
  rowKeys,
  className = '',
  responsive = true,
  emptyContent,
  onRowClick,
  footer,
}: {
  columns: ColumnDef<T>[]
  data: T[]
  rowKeys?: (string | number)[]
  className?: string
  responsive?: boolean
  emptyContent?: ReactNode
  onRowClick?: (row: T, index: number) => void
  footer?: ReactNode
}) {
  const navigate = useNavigate()
  const table = useTable({
    columns,
    data,
    autoResetAll: false,
    getRowId: (_, index) => String(rowKeys?.[index] ?? index),
  })
  return (
    <div
      className={'table-wrap ' + (responsive ? 'responsive-table ' : '') + className}
      onClick={(event) => {
        const target = event.target as HTMLElement
        if (target.closest('a,button,input,textarea,select,summary,[role="button"]')) return
        const row = target.closest('tbody tr') as HTMLTableRowElement | null
        if (!row || window.getSelection()?.toString()) return
        const index = Array.from(row.parentElement!.children).indexOf(row)
        if (onRowClick) onRowClick(data[index], index)
        else {
          const link = row.querySelector<HTMLAnchorElement>('a[href]')
          if (link && link.origin === location.origin) navigate(link.pathname + link.search)
        }
      }}
    >
      <GravityTable
        table={table}
        rowAttributes={
          onRowClick
            ? (row) => ({
                tabIndex: 0,
                onKeyDown: (event) => {
                  if (
                    (event.key === 'Enter' || event.key === ' ') &&
                    event.target === event.currentTarget
                  ) {
                    event.preventDefault()
                    onRowClick(row.original, row.index)
                  }
                },
              })
            : undefined
        }
        size="m"
        verticalAlign="middle"
        emptyContent={emptyContent}
        cellAttributes={(cell) =>
          ({
            'data-label':
              typeof cell?.column.columnDef.header === 'string' ? cell.column.columnDef.header : '',
          }) as TdHTMLAttributes<HTMLTableCellElement>
        }
      />
      {footer}
    </div>
  )
}
