import { Table as GravityTable, useTable } from '@gravity-ui/table'
import type { ColumnDef } from '@gravity-ui/table/tanstack'
import type { ReactNode, TdHTMLAttributes } from 'react'

export function DataTable<T>({
  columns,
  data,
  rowKeys,
  className = '',
  responsive = true,
  emptyContent,
}: {
  columns: ColumnDef<T>[]
  data: T[]
  rowKeys?: (string | number)[]
  className?: string
  responsive?: boolean
  emptyContent?: ReactNode
}) {
  const table = useTable({
    columns,
    data,
    autoResetAll: false,
    getRowId: (_, index) => String(rowKeys?.[index] ?? index),
  })
  return (
    <div className={'table-wrap ' + (responsive ? 'responsive-table ' : '') + className}>
      <GravityTable
        table={table}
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
    </div>
  )
}
