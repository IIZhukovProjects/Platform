# Relocating the internal PostgreSQL primary

Status: preparation components, not an executable cutover command. An operator
must not promote a standby using these components independently. The complete
host coordinator and its end-to-end recovery acceptance remain required.

`postgres_cutover.CutoverJournal` now orders twelve internal stages for the sequence below and
integrates the durable promotion/abort barrier. It records action intent before
dispatch, verifies a fresh observer result afterward and stores its hash. An
acknowledgement alone is insufficient. Lost responses remain pending until
observed. Explicit recovery is available only for stages whose drivers already
provide idempotency, with the same stable operation key; promotion is never
resent. Entering promotion intent permanently forbids automatic old-writer
restoration. A pre-promotion abort is reserved durably before its callback;
lost restoration replies are observed without replaying restoration.

The journal is not a host driver or an authorization mechanism. Callers must
implement authenticated host actions, genuine domain observations and each
stage's documented CAS/native-task/inode/catalog idempotency. The local PG17
rehearsal currently runs its first seven stages through actual source fencing,
shutdown, final WAL replay, promotion, retained-directory transfer and guarded
primary startup. Catalog adoption, endpoint reconciliation, login reopening,
service resumption and final acceptance remain host-driver integration work.

The move retains the existing database system, credentials, logical managed
instance, backup policies and resource bindings. It changes the primary's host
and endpoint. The separate VPN application database is outside this move.

## Before the maintenance window

Confirm an approved fresh backup and a verified restore, the assigned physical
standby's system identifier, streaming state and timeline, target capacity and
the complete reserved data-port block. Pin host identities and immutable image
digests. Keep an independent SSH path: the management VPN daemon fails closed
when its control-database reads fail, even while its container remains running.

Capture and hash canonical configuration, compatibility forwarding, installer
state and the exact running containers. `postgres_services.DockerServices`
captures identities and configuration hashes without logging environment
credentials. Preserve the UI and management VPN daemon. Include other database
writers outside this Compose project in the maintenance plan; stopping these
workers alone does not establish a write fence.
Container IDs are captured without truncation. A process restart between the
drain snapshot and a stop request invalidates that snapshot. Worker stopping
uses Docker's [indefinite daemon grace period](https://docs.docker.com/reference/cli/docker/container/stop/#stop-container-with-timeout--t---timeout)
to avoid a timeout-triggered SIGKILL. The client observation remains bounded;
if a stop is still pending, observe that same container and do not proceed with
promotion or automatically restore services.

`postgres_host` provides the actual privileged host primitives used by the move
driver. HBA replacement is an atomic byte-level compare-and-swap preserving
ownership and permissions; file replacement does not itself prove a reload.
Container checks use full IDs and complete configuration hashes, including an
order-independent hash of effective mounts with unique destinations. Environment
ordering remains significant. This also supports a legacy source whose actual
Compose project differs from the native agent's convention, without recreating
that running source merely to repair its labels.

`fence_stop_postgres()` advances the proper native fence, disables automatic
container restart and waits for a clean stop without a forced-kill timeout. It
then checks offline PG17 identity, timeline, shutdown state and final checkpoint
through a pinned-image, networkless, read-only control inspector. That inspector
has a deterministic owned name and is reconciled after an unknown response;
its original data mount stays read-only and no production environment or table
data is exported. A pending stop cannot produce a final-WAL proof. These
primitives require prior SQL writer fencing and caller authorization; they are
not a standalone safe cutover command.

The assigned-host synthetic rehearsal has exercised HBA CAS, restart-policy
disabling, native fencing, clean shutdown/control inspection and subsequent
restart through real Docker and pinned SSH. Its own labelled helpers and data
were removed, with existing containers checked unchanged. This establishes host
primitive behavior, not completion of the production move or whole host driver.

`postgres_endpoints` prepares content changes without writing files. Its
`ContentChange` carries original and replacement hashes; its repr omits content.
Keep originals private and compare original hashes again under the maintenance
lock before installing replacements. The source endpoint must match exactly;
duplicate or ambiguous URL hosts require review.

`postgres_endpoint_host.replace_existing()` records the private original and
plan-scoped intent on the same host before updating an existing file. Canonical
configuration uses atomic replacement. A single-file Docker bind instead needs
an explicit inode-preserving update: replacing its host pathname would leave the
running container attached to the old inode. Capture both device and inode,
preserve ownership/mode, fsync before reload and verify the bytes seen inside the
container. A partially written file is an unknown outcome requiring inspection;
it is never accepted or overwritten automatically. A lost completed response
reconciles from the same owned original/intent and fsyncs before acknowledgement.

`reload_bound_nginx()` checks the exact container, mounted bytes and syntax,
records intent before HUP, and observes a fresh worker without restarting its
master/container. Reopening its intent never sends another automatic signal.
Its result deliberately has no `verified` flag. A worker can also respawn from
an old master configuration, so the coordinator must authenticate through the
listener and verify the actual promoted PG system/timeline. While that probe is
open, `nginx_upstream_observed()` checks established socket metadata owned by the
captured fresh worker. This distinguishes the direct assigned upstream from a
functional old compatibility hop. It reads no socket/request/SQL contents or
unrelated endpoint values. Keep the separate VPN database stream unchanged.

`postgres_compatibility.SourceForwarder` retains the old private source endpoint
for unchanged service environments. Before binding it, it verifies the exact old
PG is cleanly stopped, restart-disabled and has this move's native fence. It
uses only a cached pinned nginx image, bounded CPU/memory, UID 999, read-only
root, dropped capabilities and one configuration bind. It mounts neither PG data
nor credentials, creates no public listener and changes no WG/network ACL.
Creation with a lost reply reconciles the same owned name/configuration.

An assigned-host synthetic Docker rehearsal has exercised the real single-file
bind update, HUP, direct upstream socket observation and preservation of two
existing streams. It also created a disposable PG17, cleanly fenced/stopped it,
and exercised the actual source forwarder. Its own containers and PG data were
removed and existing containers checked unchanged. This establishes component
behavior, not acceptance of the full production cutover or VPN failover.

`postgres_source.network_fence_content()` prepares TCP rejection rules without
changing local administration or adding trust. PostgreSQL's [HBA database
selectors](https://www.postgresql.org/docs/17/auth-pg-hba-conf.html) distinguish
ordinary database connections from physical replication. Keep the existing
replication authentication rules. Configuration reload alone does not drain
existing sessions.

`postgres_source.quiesce_source()` requires the installed file's exact hash, a
dedicated pre-established administrator connection and a fresh TCP rejection
probe. It checks system identity, timeline, HBA parsing, absence of prepared
transactions and logical subscriptions, and the assigned streaming replication
peer before terminating ordinary client sessions. Its WAL result is a writer
bound, not the final shutdown checkpoint. It neither stops the source nor fences
native-runtime tasks. The replication peer address is the address observed by
PostgreSQL: it can be a compatibility proxy rather than the standby itself.
Authenticate and verify the actual standby independently.

`postgres_runtime.source_runtime_fence()` shares the native agent's existing
instance lock and reserves the first fence of the next cluster generation.
It durably records the plan before advancing that fence. The source must have
no future-generation work or old-generation lease counter reaching one million;
verify these conditions from the drained job inventory. Hold its context while
disabling container restart and verifying a clean shutdown. Delayed old tasks
are then rejected; later properly assigned generations remain usable. This is
not a Docker restart-policy change and it does not stop the source itself.
Never lower the fence as part of rollback. Reconcile only the same durable plan;
an unrelated native-fence advance or a different plan aborts the operation.
Legacy CLI standby tasks use a separate installation-epoch generation family.
`retired_standby_fence()` advances that captured family's next generation only
on a named `*-postgres-standby` runtime root. Do not copy its much larger fence
onto the new managed runtime: managed tasks use the normal cluster generation.
The retired standby still needs restart disabled and the nonempty tombstone;
its fence alone does not block a future CLI request with a newer epoch.

`postgres_volume.adopt_retained_volume()` transfers the stopped promoted PG17
directory from the former standby runtime root into a new managed runtime root
on the same filesystem. It takes both native locks and records intent before
renaming the directory. It verifies the captured device/inode/owner, control-file
hash and a fresh offline system/timeline/shutdown proof. It rejects active or
unpromoted data, external WAL paths or tablespaces, and unrelated existing
targets. The directory is not copied, initialized or replaced with empty data.

The former data path receives a nonempty tombstone, preventing the old standby
script from creating another base backup there. The former container must still
have restart disabled and its native tasks fenced; a tombstone does not replace
those controls. A lost rename response is reconciled only against the same
owned plan and original data inode. No automatic rename-back is attempted. An
existing target root without the ownership receipt requires manual inspection.
Once the new database has started, observe that live instance instead of trying
to replay offline adoption. Credential files and the guarded managed bundle are
installed separately by the normal runtime apply step.

Plan administrator access across target shutdown and restart explicitly. A TCP
administrator connection opened before the maintenance fence will be lost on
restart; it cannot be reused for catalog adoption afterward.
`postgres_primary.maintenance_primary_payload()` adds a private host-mounted
Unix-socket directory, created by normal native apply as UID/GID 999, mode 0700.
It also restricts the server socket itself to mode 0700. Existing local
authentication, credentials, data/backup mounts and network bindings remain
unchanged. No new HBA trust rule or TCP exception is installed.

`postgres_socket.forward_admin_socket()` exposes a temporary local Unix socket
inside an owned 0700 directory, through an already authenticated, host-key-pinned
SSH Remote. It creates no local TCP listener and sends no control encryption key
to the database host. Its remote relay connects relative to the socket directory
to support native-runtime host paths longer than the Unix socket address limit.
The relay verifies the directory and socket's owner and permissions. Use a new
local SQLAlchemy engine pointed at that socket to perform the authorized catalog
transaction; dispose it before exiting the tunnel. Target identity, current
database, timeline and permissions are still verified by `adopt()` itself.
Tunnel cleanup closes active channels and removes its temporary local socket.

Native PG17 tests establish fresh administrator connections after restart through
the private socket while ordinary TCP logins remain blocked. They execute the
exact relay program through a subprocess-backed SSH-channel adapter; this does
not establish real SSH authentication or Docker mount behavior. Normal native
apply compatibility is separately checked with Compose execution mocked. The
complete host-coordinator integration and production acceptance remain required.

`cli/tests/integration/postgres_socket_host.py` is an opt-in assigned-host
transport rehearsal. It creates one uniquely labelled, resource-limited PG17
container with no networking or published ports and synthetic data only. It
tests the actual Docker socket bind and the actual pinned SSH relay, including
fresh connections and retained rows after a container restart. The native host
socket path exceeds 108 characters, exercising the relay's relative connection.
It checks existing containers' image, running state and start time unchanged.
Marker/label checks restrict cleanup to its own container and instance root;
prepare, restart and cleanup share a lock so cleanup cannot overtake an action
after a lost SSH observation. A transient five-minute timer schedules fallback
cleanup. The successful assigned-host run verified that container and native
root were absent afterward. This proves admin transport, not production
promotion, managed catalog adoption or a complete database relocation.

The opt-in native integration tests use `PLATFORM_QA_PG_BIN` to create two owned
disposable loopback clusters. They verify client rejection, transaction rollback,
physical replication reconnect and WAL replay, and refusal to drain the wrong
system or a source with prepared transactions. The component rehearsal has
passed on isolated local PostgreSQL 14.18 and 17.12. The latter matches the
deployed server release, using a private build from the official PostgreSQL
source archive with its published SHA-256 checked. This is native macOS
evidence, not proof of the complete Debian/Docker rollout.
The combined rehearsal also verifies replay through the stopped source's final
checkpoint, actual target promotion with a simulated lost response, rejection
of duplicate promotion and old-writer restoration, delayed native-task fencing,
and persistence after a target restart. It leaves target application access
fenced. It does not adopt managed placement or exercise Docker's restart policy.
The PG17 volume rehearsal additionally transfers the real promoted directory,
runs the generated managed startup guard, and checks data after restart with
the original directory inode preserved. It keeps application TCP access fenced.
It executes native PostgreSQL, not the rendered Docker image or catalog adoption.

## Ordered cutover

1. Acquire exclusive installation maintenance ownership and create a private,
   durable action journal. Drain mutations and delivery work. Refresh cluster,
   node and connection revisions after the drain, rather than reusing a stale
   preflight snapshot.
2. Stop only the captured, originally running writer containers by their full
   IDs. Do not use a blanket Compose recreation: deployed services can have
   different image versions. Preserve originally inactive services.
3. Keep the target's ordinary application logins fenced through promotion and
   adoption, independently of its outbound physical replication. Fence new
   source database logins, terminate old writer sessions, reconcile
   privileged or unknown writers and record the final committed WAL position.
   Verify standby replay through that position. Cleanly stop the old primary,
   disable its automatic restart and fence stale native-runtime work. Keep its
   data intact. Neither a container stop nor a SQL login fence alone establishes
   the complete source fence.
4. Persist `postgres_promotion.PromotionBarrier.request()` intent before sending
   the promotion request to the assigned target. After any lost response, inspect
   that same target; do not resend promotion or restart the old writer. Confirm
   the actual target system identifier, recovery state and new timeline.
5. Adopt the retained promoted data into the managed instance without initdb or
   replacement volumes. `postgres_primary.promoted_primary_bundle()` guards
   startup against missing data, recovery signals, a wrong system identifier or
   a wrong timeline. Preserve sizing, credentials, image and backup mounts.
6. On the promoted database, call
   `platform_backend.modules.data.postgres_relocation.adopt()` using an authorized
   principal. Its single SQL transaction verifies the actual connected internal
   control database, revisions, placement, capacity and pending jobs, then
   records placement, connection changes, fencing and an audit receipt. It
   performs no host actions. This transaction does not replace host fencing.
7. Install the compatibility listener at the former primary endpoint after
   verifying that the old primary cannot start. Retarget the Hub control-DB
   upstream, preserving every separate VPN-DB stream. Update canonical URLs for
   future rollouts. Current containers keep their original URLs and images and
   reach the new primary through the compatibility listener.
8. Update `databaseStorage.control` in installer state. Preserve the bootstrap
   `database` topology and `databaseStorage.vpn`. Archive the explicitly matched
   promoted standby descriptor rather than retaining it as an active standby.
9. Remove only the new primary's explicitly matched maintenance fence after
   promotion, adoption and endpoint reconciliation. Keep the old source fenced.
   Enable intended application logins on the new primary, start the captured
   writer IDs and verify their configuration hashes. Verify the preserved
   services' identity and lifecycle. Release maintenance ownership only after
   API, workers and authoritative data placement agree.

## Failure handling

Before a durable promotion request, source restoration requires the
`PromotionBarrier.restore_source()` reservation plus independent verification of
the source fence and restore inputs. The reservation prevents a later promotion
under the same plan. A lost restoration reply requires observation rather than
an automatic repeat.

After promotion intent has been persisted, automatic restoration of the old
writer is forbidden. Reconcile the assigned target and finish forward from the
recorded state. Retained old data is not permission to start a second primary.
Starting an old copy after the new primary accepts writes would lose or fork
data. Exact-container stop/start helpers do not themselves authorize recovery.

## Acceptance

Check actual PostgreSQL durability and restart behavior, a single writable
primary, stale-job rejection, managed placement and both former endpoints.
Check backup/restore on the new placement, API latency, management-access
recovery, user WireGuard forwarding and a real generated AI Gateway HTTP client.
Repeat the YouTube metadata and media test through an authorization renewal;
a short successful download does not establish continuous VPN availability.

Local component tests and isolated PostgreSQL promotion proofs do not establish
that the complete production move has succeeded. Record the actual rollout,
recovery and business-path evidence separately without credentials or request
contents.
