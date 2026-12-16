# Приложение через MCP: создание, проверка и удаление

Для агента используются два stdio-сервера: Codegen в выделенном workspace и Platform с назначенным профилем. Сессии, CSRF и значения секретов не передаются модели. Операторское обновление самой Platform — отдельный процесс, не часть app workflow.

1. `whoami`, `get_application_capabilities`; Codegen `inspect_codegen_toolchain`.
2. `initialize_poll_application` создаёт полный тестовый шаблон. `validate_generate_application`, `prepare_application_runtime`, `test_poll_application` проверяют его на отдельном локальном PostgreSQL, который удаляется после тестов.
3. `publish_application_source` сохраняет исходники в объявленном приватном репозитории. `create_project`, `register_application`, `inspect_application` дают точные project/app/env/service IDs.
4. `create_application_database_cluster` → `plan_database_placement` → проверка плана → `apply_database_placement` → `get_data_operation` до succeeded. Затем `create_application_database` → `provision_database` и ожидание.
5. `generate_application_secret` возвращает ID. Codegen `set_application_secret_reference` записывает **ID** в `env/prod.yaml`: `environment.services.backend.environment.VOTE_SIGNING_SECRET.secretRef.id`. Значение остаётся в секретнице; delivery secrets override для этого шаблона не нужен.
6. `register_application_configuration` получает экспортированную Codegen schema; `publish_application_configuration` использует expectedRevision. Published не означает runtime applied — значение и поведение дополнительно проверяются в приложении.
7. `configure_delivery` задаёт hosts, PostgreSQL resource, ingress pool и observability zone. Это полный replace: перед изменением существующей среды сохраняются остальные поля. Для нового шаблона secrets={} — ссылка уже в prod-манифесте.
8. Codegen `validate_generate_application(release_ready=true)` отклоняет незаполненный secretRef.id. После push → `sync_repository` и ожидание → `start_build`, `get_delivery_operation`. Сверить полный SHA релиза с push.
9. `plan_deployment`, проверка errors/warnings и совместимости миграции, `apply_deployment`, ожидание той же операции. Проверить active release/SHA/readiness, HTTPS, сценарий и смену refresh config без релиза.
10. `configure_application_documentation` → `build_application_documentation` → inspect published commit. `inspect_application_observability`, scoped telemetry queries подтверждают metrics/logs/trace. Active alerts не заменяют проверки наличия правил.

## Снятие с эксплуатации

Сначала `preview_application_removal`, сохранить квитанции и исходники. Проверить scope и отсутствие shared ресурсов в списке удаления.

`undeploy_application` требует revision среды и точный active deploymentId, сохраняет Idempotency-Key. Операция убирает delivery-owned публичные маршруты только этой среды, останавливает её контейнеры, private DNS/gateway и отзывает runtime credentials. Она **не удаляет данные**. При частичном сбое состояние needs_attention; `resume_application_undeployment` продолжает ту же операцию. Смена активной версии или области не обходится повтором.

Запуск, продолжение и выполнение undeploy доступны только администратору платформы, даже при наличии всех делегированных проектных разрешений. UI использует серверный canUndeploy и показывает подтверждение с названием приложения и окружения; сервер проверяет администратора независимо от видимости кнопки.

После succeeded: удалить docs source; отозвать оставшиеся workload/config credentials; удалить неиспользуемые configs; архивировать исключительно собственные секреты и data resources. `decommission_application_database(delete_data=true)` допустим только для выделенного одноразового кластера с точным confirmName/revision. Shared cluster сохраняется. Затем удалить application catalog и пустой тестовый project.

GitHub-репозиторий сохраняется как исходный артефакт эксперимента. DNS запись владельца не меняется. Наблюдаемость может хранить исторические сигналы по своей retention policy; это не оставшийся работающий workload.

Повторная проверка: приложение отсутствует в каталоге, active workload и gateway отсутствуют, route не указывает на test domain, кластер decommissioned, секрет archived, credentials revoked. 404 по домену сам по себе недостаточен для доказательства удаления.
