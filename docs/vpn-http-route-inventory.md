# Read-only inventory логических HTTP-сессий

Кандидат GET /api/v1/network/internet/controller/routes предназначен назначенному
VPN workload. Он проходит ту же current_scope проверку live identity, host и
каталога, что и существующие controller endpoints. Обычный control token или
другой workload не заменяет controller credential.

Параметры: limit1..100 (default20), cursor route_ +32hex. Ответ: revision,
generation, issuedAt, validUntil (свежесть снимка30с), items, nextCursor.
Каждая запись содержит route ID, binding ID/name, scope IDs, resource profile ID,
последнюю proxy ID, закреплённую exit ID и неизменённый sessionValidUntil.
Это данные сохранённого discovery, без утверждения о текущем TCP/NAT/health.

Запрос ограничен включёнными bindings, проходящими актуальную проверку каталога,
и неистёкшими сессиями. Из SQL выбираются только публичные metadata columns:
subject и affinity не читаются. Нет credential refs, ключей, токенов, URL,
query strings, request/response body. Чтение ничего не выдаёт и не продлевает.

Пагинация по стабильному ID, без OFFSET. Новые случайные ID перед cursor видны
при обновлении; атомарный snapshot всех страниц не обещается. Consumer сверяет
revision/generation продолжения. Выполняется одна scoped read transaction с
передачей существующего connection во все проверки каталога.

Проверены редактирование/отзыв scopes и bindings, чужой workload, настоящий
HTTP auth middleware/typed OpenAPI, границы страниц/expiry и отсутствие изменения
session rows. Отдельный изолированный PostgreSQL проверил pool_size1 и
конкурентный shared read/revoke guard. Обычная network/API suite и три TLS
loopback проверки прошли; первоначальные TLS failures были запретом bind в sandbox.
Стенд не подключался к production-БД; его собственные контейнеры и сеть удалены.

Это source-кандидат после5a89532. Он ещё не развёрнут и не опубликован в публичный
репозиторий Platform. Нужны normal audited rollout по новому baseline после
direct-DB migration и согласованная выкладка VPN UI/API.
