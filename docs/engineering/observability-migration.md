# Перенос observability без потери данных

Статус: контракт следующего провайдера. Перенос пока не исполняется.
`modules/observability/migration.py` предоставляет полный каталог владельцев
для блокировки удаления VPS. Наличие обычного Compose apply не означает
возможность перенести историю и очередь.

## Что переносится

Сохраняются ID зоны, ID deployment, org ID и UID Grafana, пользователи,
дашборды, datasource, signing keys и существующие references. Секреты остаются
в зашифрованном каталоге Platform. В план и журналы значения не попадают.

Primary и recovery имеют отдельные локальные данные. Нельзя заменить один
другим без явного алгоритма объединения. Если destination уже обслуживает
вторую площадку той же зоны, перенос блокируется. Failure domain ограничения
сохраняются.

Native snapshot должен включать `volume-grafana`, `volume-prometheus`,
`volume-loki`, `volume-tempo`, `volume-mimir`, `volume-otlp-journal` и
`volume-host-collector`. Evaluator имеет собственные `volume-prometheus`
и `volume-alertmanager` в другом instance directory. Нельзя объединить их
с каталогами storage site. Disabled collector тоже может содержать WAL.

## Необходимый протокол

1. Зафиксировать revision зоны, deployment generation, host identity,
   идентификаторы контейнеров и хэш сгенерированных файлов. Зарезервировать
   CPU, RAM, свободное место destination для полного snapshot и runtime.
   На этом этапе workloads gate исходной VPS уже пройден.
2. Создать durable child operation с lease/fence. Закрыть приём и все writers
   этой площадки. Отдельно остановить collector, evaluator и Alertmanager,
   не включая Telegram. Дождаться terminal receipts. Не удалять source.
3. Native agent создаёт snapshot только allowlisted instance directories
   остановленных контейнеров. Фиксирует manifest со всеми относительными
   путями, UID/GID, mode, size и checksum. Symlinks, устройства, traversal,
   неизвестные mounts и shared paths блокируют операцию. SQLite DB/WAL/SHM
   копируются вместе после остановки процесса, а не независимо.
4. Передать snapshot resumable chunks по аутентифицированным agent API.
   Не передавать destination source bearer token. Каждый chunk имеет hash,
   manifest подписан контекстом operation, instance ID и generation.
5. Destination принимает только новый staging directory с ожидаемым owner.
   Проверяет размер, checksum, свободное место и отсутствие конфликтов.
   Нельзя восстановить поверх уже существующих данных. Native restore
   должен сохранять владельцев и права, затем повторно проверить manifest.
6. Запустить destination с новым адресом и прежними логическими ID.
   Сначала проверить все backend readiness, чтение истории, Grafana orgs
   и SQLite, queue high-watermarks и reader cursors, collector WAL,
   monitoring rules и paused Telegram. До проверки destination не получает
   клиентские writes. Один evaluator владеет правилами в каждый момент.
7. В одной fenced catalog transaction повторно проверить исходные revisions
   и child receipt, сменить placement и mesh IP, увеличить generation,
   обновить collector/evaluator ownership и policy scope references.
   Enqueue отдельные обновления private DNS, public ingress и fanout.
8. Открыть приём destination только после проверки маршрутов. Сохранить
   подтверждённый cutover receipt. Source остаётся остановленным и сохранённым
   до финального inventory gate. После cutover нельзя автоматически включать
   старого writer: получится split brain. Ошибка требует reconcile вперёд.

До пункта 7 rollback возвращает прежние маршруты и запускает source,
предварительно доказав, что destination не принимал записи. После пункта 7
rollback требует обратного переноса новых данных. Простая смена metadata
потеряет уже принятые точки.

## Точные пробелы текущего кода

`ZoneService.configure` умеет менять recovery, но не primary placement.
`deploy_zone_site` читает актуальные host_id и mesh_ip из deployment record,
поэтому подмена job target не работает и не должна работать.
`AgentTasks` поддерживает provisioning и data backup chunks, но не полный
snapshot закрытого site directory с manifest и fenced restore.
Журнальный backup сохраняет OTLP journal, а не всю Grafana, историю backend
и evaluator state. `instance_replicas` CLI переносит API/UI replica Platform,
но не observability и не control PostgreSQL.

Для исполнения нужны новые native capabilities snapshot/export/import и
transactional adoption API. До их проверки transfer_requirements возвращает
жёсткий blocker. Обычный redeploy вместо миграции запрещён.
