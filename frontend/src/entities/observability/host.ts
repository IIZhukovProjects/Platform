import { useResource } from '../../shared/api/model'
import { values, type Envelope, type MetricSeries } from '../../shared/api/types'

export function useHostMetrics(id?: string) {
  const query = useResource<Envelope<MetricSeries>>(
    id ? '/vps/' + encodeURIComponent(id) + '/prometheus-metrics?latest=true' : null,
    15000,
  )
  return {
    ...query,
    latest: new Map(
      values(query.data, 'metricSeries').map((row) => [row.metric, row.points.at(-1)?.[1]]),
    ),
  }
}
