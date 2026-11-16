import type { DataResource } from '../../entities/data/types'
import { Panel } from '../../shared/ui'
import { KVBrowser } from './KVBrowser'
import './browser.css'

export function DataBrowser({
  resource,
  onClose,
}: {
  resource: DataResource
  onClose: () => void
}) {
  return (
    <>
      <Panel
        title={resource.name}
        action={
          <button type="button" className="btn" onClick={onClose}>
            К списку ресурсов
          </button>
        }
      >
        {null}
      </Panel>
      <KVBrowser resource={resource} />
    </>
  )
}
