import type { PoolSpec } from './types'

export function validateRouting(spec: Pick<PoolSpec, 'backends' | 'routes'>): string | null {
  for (const backend of spec.backends) {
    if (
      backend.replicas.some((r) => r.backup) &&
      !backend.replicas.some((r) => !r.backup && r.state === 'ready')
    )
      return 'Для резервных реплик нужна хотя бы одна готовая основная реплика.'
  }
  for (const route of spec.routes) {
    if (route.stripPrefix && !route.pathPrefix.endsWith('/'))
      return 'Для удаления префикса путь должен заканчиваться на /.'
    if (
      route.allowedMethods &&
      (!route.allowedMethods.length ||
        new Set(route.allowedMethods).size !== route.allowedMethods.length)
    )
      return 'Выберите хотя бы один HTTP-метод без повторений.'
    if (
      route.maxBodyBytes != null &&
      (!Number.isInteger(route.maxBodyBytes) ||
        route.maxBodyBytes < 1 ||
        route.maxBodyBytes > 64 * 1024 ** 2)
    )
      return 'Размер запроса должен быть от 1 байта до 64 МиБ.'
    if (
      route.upstreamTimeoutSeconds != null &&
      (!Number.isInteger(route.upstreamTimeoutSeconds) ||
        route.upstreamTimeoutSeconds < 1 ||
        route.upstreamTimeoutSeconds > 300)
    )
      return 'Таймаут должен быть от 1 до 300 секунд.'
  }
  return null
}
