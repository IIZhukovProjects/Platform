const kinds: Record<string, string> = {
  'vps.onboard': 'Подготовка VPS',
  'vps.observe': 'Обновление наблюдений',
  'vps.command': 'Команда на VPS',
  'vps.project-down': 'Остановка Compose-проекта',
  'vps.service-action': 'Управление сервисом',
  'vps.detach': 'Отсоединение VPS',
  'traffic.apply': 'Обновление публичного прокси',
  'traffic.certificates': 'Выпуск сертификатов',
  'traffic.observe': 'Проверка публичного прокси',
  'internet.node.apply': 'Применение настроек интернет-узла',
  'internet.transport.dispatch': 'Операция транспортного канала',
  'observability.deploy': 'Установка зоны',
  'observability.collector': 'Настройка сборщика',
  'observability.journal-backup': 'Бэкап журнала',
  'observability.journal-prune': 'Очистка копий журнала',
  'observability.journal-restore': 'Восстановление журнала',
}
export const operationTitle = (kind: string) => kinds[kind] ?? kind

export const operationStatuses = {
  queued: 'В очереди',
  running: 'Выполняется',
  failed: 'Ошибка',
  needs_attention: 'Требует внимания',
  cancel_requested: 'Запрошена отмена',
  cancelled: 'Отменено',
  succeeded: 'Завершено',
}
