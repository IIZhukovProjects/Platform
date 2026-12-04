# Backend

`app.py` собирает приложение; пакет Python — `platform_backend`.
`PLATFORM_MODE=mock|control` явно выбирает режим. Старый `PLATFORM_ENABLE_CONTROL=1`
сохранён для действующего compose. В control рабочие VPS-маршруты имеют приоритет,
остальные разделы используют моки.

HTTP-разделы в `api/`: overview, projects, applications, vps, deployments, data,
observability, operations, users, secrets, settings, auth. В каждом есть routers.py
и mock.py; requests.py присутствует только при наличии входных моделей.
Пагинация, обёртки ответов, fixtures и подключение моков находятся в api/common.
Моки валидируют общие предметные модели; новых копий сущностей для них нет.

Предметные модули: projects, vps, delivery, data, identity, secrets,
observability, system. Направление зависимостей: api → modules → common.
Projects содержит Application, Service, Environment, Project; delivery содержит
репозитории, сборки, релизы, конфигурации, деплои и экземпляры; system содержит
настройки, интеграции, обзор и операции. Service/repository добавляются по необходимости.

`unsorted/` содержит оставшиеся адаптеры VPS, которые предстоит разбирать.
Старый сценарный mock-движок и его изменяемое хранилище удалены.
Моки HTTP-разделов используют статические fixtures из api/common/fixtures.py
и канонические предметные модели через api/common/contracts.py.
Определений предметных моделей в прежнем unsorted/platform_api/models больше нет.
Рабочие VPS service/repository/schema уже находятся в modules/vps.

Контекстные REST-ресурсы: /projects/{projectId}/applications,
/projects/{projectId}/services, /projects/{projectId}/services/{serviceId},
/applications/{id}, /applications/{applicationId}/environments и
/applications/{applicationId}/services. Принадлежность проверяет ProjectCatalog;
для отсутствующего или чужого ресурса HTTP-слой возвращает 404. Моки используют
этот же сервис и синтетический каталог. Остальные control-обработчики остаются
пустыми контрактами до реализации соответствующих модулей.

Работники находятся в workers/vps. Отдельные очереди/таблицы будущих workers
пока не проектировались. Тесты и OpenAPI-снимки будут восстановлены после
рефакторинга. Приложение, сборки и тесты на этом этапе не запускались.

План оставшегося разделения control: [control-refactoring.md](../docs/control-refactoring.md).

VPS control operations use four consumers by default (`PLATFORM_CONTROL_WORKERS`,
1–16; set 1 for the previous serial mode). The repository's atomic per-host lease
still permits only one mutating control operation on a VPS. Independent hosts
can progress together, so paired VPN health requests no longer wait behind an
unrelated node's configuration. Observation, backup and Internet-reconcile lanes
retain their separate existing consumers. Endpoint resolution remains shared
through its existing lock; each control consumer has a distinct lease owner.


Internet transport/relay health probes have a bounded 120-second scheduling and
execution window, clipped to their existing grant. Readiness still requires
actual native measurements no older than 30 seconds. Queue delay cannot count
as measurement age, and a delayed receipt never renews authority or freshness.

Typed transport/relay inspect jobs may share a VPS with at most one other
inspect job. Generic commands, upgrades and conflicting changes remain exclusive. Typed
changes in an unrelated module can overlap under the same queue guards. New inspections wait behind an older eligible queued mutation,
so health polling cannot starve configuration changes. Claims retain the same
atomic queue lock, lease/fence and global network-mutation barrier.

Typed dispatch reuses the stock AgentClient authority checks immediately before
and after each network request. Injected/overridden adapters receive equivalent
explicit checks. The final ACK independently revalidates complete authority and
worker fencing inside its database transaction; redundant checks outside these
boundaries are unnecessary.

For managed control routes, cached route discovery performs local metadata
reads. Its payload is still checked immediately before sending and after
receiving. A fresh SSH connection has its own check after credential/route
lookup, immediately before the connector uses those credentials; native
identity verification keeps its own request guard. Unknown resolver adapters
and overrides retain a conservative check before resolution.

Read-only transport/relay inspection submits its immutable native task directly.
Native task-ID/digest deduplication returns an existing result after an ambiguous
response and never reexecutes it or refreshes its measurement time. Native typed
actions still check the currently installed capability. Configure/withdraw keep
capability discovery and read-before-replay, with private reads only for a new
configure submission. This internal inspection protocol does not change the
application HTTP client's prohibition on replaying accepted paid POST requests.

Managed HTTP relay uses fixed port8443. Configuration rejects another port
before committing a revision or creating PKI material. Numeric proxy endpoints
bind only to that node's assigned mesh/transport address; hostname endpoints
bind to its private mesh address. The default private endpoint therefore does
not silently create a listener on the public SSH/transport address. Explicit
public endpoints still require the existing pinned TLS and scoped admission.

Typed transport/relay authorization checks use shared PostgreSQL advisory and
`FOR SHARE` row locks while reading current authority without key delivery.
Configuration changes, credential issuance and withdrawals retain exclusive
authority locks. Transactional ACKs share immutable authority and exclusively
lock their own receipt row before committing. Shared readers therefore overlap, while a
revocation must wait for their current snapshot and is checked again at the next
network boundary. The connection-scoped read flag is restored on every exit.


Private VPN transport/relay authorization freezes stable VPS rows with PostgreSQL
`FOR NO KEY UPDATE`; public authority reads retain `FOR SHARE`. Credential and
status updates, deletion and detach remain excluded until the transaction ends.
Native agent observations can concurrently acquire the host's foreign-key
`KEY SHARE` lock while holding their agent row. Full host `FOR UPDATE` previously
formed a host→agent / agent→host-FK deadlock during private command delivery.
The concurrency regression tests execute both sides on real PostgreSQL and also
verify that host status and credential changes still wait for authorization.


Typed network changes and unrelated immutable inspections use symmetric admission:
either may arrive first. Each host still has at most one writer and two inspection
leases. An older conflicting writer blocks later conflicting inspections; unrelated
module checks can continue. Generic commands, agent upgrades and same-module
changes remain exclusive. Native instance/fence/root ownership checks remain the
final guard for every operation. This only removes ordering-dependent queue stalls.


Controller transport/relay inventories advertise
`inspectionWindow={"protocol":"overlapping-inspections-v1","maxPending":2}`.
Inspection payload preparation also uses shared, rollback-only authorization even
when a dispatcher asks to materialize a command: an inspection contains only its
existing grant, never private key material. The stored job and exact probe
reference are validated before returning the command. Configuration key delivery
retains exclusive authorization and its committed audit record.
One immutable parent may have at most two unfinished inspections. Parent-row
serialization enforces that limit across concurrent creators; a third request
receives409 before any job is enqueued. Retrying an existing idempotency key
still returns its original receipt, including while the window is full. A
complete paired/relay ACK frees its slot without waiting for job finalization.

The immediately preceding inspection may finish only while its successor is
live, incomplete and has no terminal failed/unknown endpoint. Once the successor
completes, fails, expires or is cancelled, that predecessor cannot be authorized
again. Two-generations-old work is always rejected. Every dispatch and final ACK
still validates the exact stored job, current immutable parent, controller,
credentials, native identity and original deadlines. Inspecting never issues a
new connection grant, reveals private keys or extends30-second measurement age.

Deploy supporting worker code before advertising this capability in the API,
then update the single VPN controller. Older controllers remain serial; a new
controller with an absent/unknown capability also remains serial. For rollback,
restore the controller/API first and the worker last. No schema migration or
change to existing WireGuard profiles is required by this inspection protocol.

HTTP discovery tolerates at most30seconds of publication lag for a previously
positive observation of the same revision/generation. It never rewrites the
observation or increases a native proof's age limit. A missing/negative node,
missing target/family, retired/down state or a different revision remains a
refusal. Older/legacy observations without target-family evidence cannot use
this bridge. Candidate paths must pass their exact paired transport and relay
checks before selection, and the same gates are rechecked after the audited
signing-key read. The final admission deadline is bounded by the current native
transport, relay and TLS-origin deadlines and any still-live observation deadline.

For modern target-family observations, discovery also checks the latest native
origin evidence while the publication is fresh: a newer negative target/family
result wins immediately. Transport health may retain a preceding bounded proof
only behind known active/succeeded jobs; needs-attention, missing or unknown
outcomes cannot revive an earlier healthy result. Pool/host/controller/credential
checks and explicitly negative reports remain mandatory. WG readiness, diagnostic
observation output and their stored deadlines are unchanged by this HTTP policy.


HTTP discovery first reads an optimistic session-lock scope without authority
locks and closes that connection. It takes the logical session lock before
freezing network, secret/catalog and observation authority with shared locks,
in that order. Every scope/ownership/permission is rechecked under those locks;
changed metadata is refused before any key read. Queued requests for a hot
session therefore do not freeze negative reports or configuration changes. The first phase commits only its logical route
session; creation and updates of the same (subject,binding,affinity) serialize
under a reserved high-bit advisory key. Explicit session IDs use their saved
affinity, with ownership checked before and after the lock. Other clients can
resolve concurrently. SQLite retains BEGIN IMMEDIATE.

The audited signing-key read remains outside both routing transactions. The
second phase rechecks the workload and client catalog, locks/checks the saved
session row, and rechecks current proofs, observations, protected credential
and proxy trust under shared locks, then rolls back its read-only
transaction. The response expiry guard still runs after signing and transaction
exit. Configuration/credential mutations and negative observation publication
wait until the corresponding frozen read ends. No secrets or authority records
are written in the session scope, and the secret audit keeps its separate commit.
