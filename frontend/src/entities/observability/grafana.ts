import { ApiError } from '../../shared/api/client'

export const telemetrySections = [
  { id: 'metrics', label: 'Метрики' },
  { id: 'logs', label: 'Логи' },
  { id: 'traces', label: 'Трассировки' },
] as const
export type TelemetryKind = (typeof telemetrySections)[number]['id']

export type GrafanaLinks = {
  orgId: number
  explore: Record<TelemetryKind, string>
}

export function safeGrafanaLink(href: string | null | undefined) {
  if (!href) return
  try {
    const url = new URL(href)
    if (url.protocol === 'https:' && !url.username && !url.password) return url.href
  } catch {
    // An unconfigured or unavailable Grafana has no destination.
  }
}

export function missingGrafanaRoute(error: unknown) {
  return error instanceof ApiError && error.status === 404
}

export function grafanaExploreLink(
  root: string,
  links: GrafanaLinks | undefined,
  kind: TelemetryKind,
  serviceId?: string,
) {
  if (!safeGrafanaLink(links?.explore[kind])) return
  const path = '/api/v1' + root + '/grafana-links/' + kind
  return serviceId ? path + '?' + new URLSearchParams({ serviceId }).toString() : path
}

export function grafanaAlerts(links: GrafanaLinks | undefined) {
  const metrics = safeGrafanaLink(links?.explore.metrics)
  if (!metrics || !links) return
  const url = new URL(metrics)
  url.pathname = url.pathname.replace(/\/explore\/?$/, '/alerting/list')
  url.search = new URLSearchParams({ orgId: String(links.orgId) }).toString()
  return url.href
}

export function grafanaRuleUrl(
  ruleUrl: string | null | undefined,
  grafanaPublicUrl?: string | null,
) {
  const base = safeGrafanaLink(grafanaPublicUrl)
  if (!base || !ruleUrl) return
  try {
    const rule = new URL(ruleUrl, base)
    if (rule.origin === new URL(base).origin && !rule.username && !rule.password) return rule.href
  } catch {
    // A rule might have no Grafana page.
  }
}
