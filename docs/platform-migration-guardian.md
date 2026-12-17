# Native Platform control-runtime migration

This provider moves a CLI-installed `ctl-*` control runtime to an empty destination installation. It includes API, UI, VPS/projects/documentation/delivery/data-access/data-infra workers, exact immutable images, canonical control configuration, state files/keyrings and registry-client credentials. Private data is encrypted to a durable target X25519 key with AES-GCM; an authenticated source response binds the encrypted capsule to the immutable parent/source/target/agent identities and approval proof. The capsule contains a narrow, expiring peer grant, never an engineer session or reusable Platform administrator credential.

## Supported boundary

The existing metadata PostgreSQL endpoint must remain external and unchanged. Same-host metadata DB, VPN components, builder/DinD/wheels binds, unknown layouts, overlapping existing target runtime/configuration and unsupported mounts fail closed. Whole metadata PostgreSQL migration requires a separate installation-wide guardian with closure over every API/controller peer, cold database transfer, restored catalog adoption and DB endpoint changes. This implementation does not claim that branch is supported. It never silently substitutes catalog-only adoption.

Unbounded source components reserve the entire source host CPU/RAM once, which may require a larger destination. Images/private state reserve conservative staging peak plus 2 GiB recovery space. The native guardian independently rechecks real destination memory and disk before source fencing and immediately before every target start, including recovery. A published Compose file provides no capacity credit. Only approved, actually running bounded components reduce remaining CPU/RAM demand; unknown unbounded partial demand gets no credit. Replay retains full conservative disk staging headroom because it reloads images. The parent must sum `item.payload.reservation` across the infrastructure plan and retain host locks.

## Native read-only evidence

Authenticated `GET /v1/platform/installation` returns `version:1`, capability `platform-installation-inventory-v1`, `installations`, `retiredInstallations` and `blockers`. Each runtime includes installationId/runtimeId, composeHash, fence, components (role/containerId/imageId/running/runtimeHash), configurationHash, stateFingerprint, auxiliaryStateFingerprint, metadataEndpointHash, capacity and proofHash. Paths, environments and secret values are absent. The endpoint hash is SHA256 of canonical JSON `[host,port,dbname]`; it is not database identity or authorization proof.

Source ctl bundles with a verified retirement marker, stopped retained containers and persistent `restart=no` move into `retiredInstallations`. Their private files, archives and containers remain recovery material. Any unproved source controller remains active inventory and blocks detach.

## Frozen native contract

Agent capability `platform-control-runtime-handover-v1` is advertised only when the identity-bound guardian routes are installed. Binding fields:

```
migrationId, runtimeId, sourceVpsId, targetVpsId,
sourceAgentId, targetAgentId, sourceMesh, targetMesh, proofHash
```

- `POST /v1/platform/handovers/key` with Binding returns a durable public key.
- `POST` source `/v1/platform/handovers/export` with Binding + targetPublicKey returns an encrypted `envelope`. Preparation captures immutable images and private state but does not stop controllers.
- `POST` target `/v1/platform/handovers` with Binding + envelope starts the durable native target guardian and returns 202.
- `GET` target `/v1/platform/handovers/{migrationId}` reads the same native receipt after worker/agent restart.
- `POST` target `/v1/platform/handovers/{migrationId}/confirm` is reserved for the authorized parent after public cutover proofs. It rechecks private readiness, obtains source-retirement ACK, then releases only the target runtime marker.

Source peer `images`, `fence`, `retire` routes accept only the migration-specific grant sealed to the target, enforce expiry and retain source recovery material. They cannot execute arbitrary commands. Mesh peer addresses and agent identities are bound to the approved plan. No redirects, proxies, SSH fallback or new VPN configuration are introduced by the native guardian.

## Durable execution and completion

The target agent fsyncs its own journal outside PostgreSQL. It loads pinned images, proves the approved source unchanged, sets source restart policy to `no` **before** stopping controllers, proves them stopped, installs the private capsule, starts pinned target components and proves private readiness for a stable interval. API readiness and the actual mapped UI port are checked. Generic DataRuntime mutation cannot supersede the source migration marker, even with a larger fence.

The native `private-ready` receipt explicitly has `publicCutoverVerified:false`. `PlatformInstallationMigrationProvider` then CAS-updates only owning Platform UI/public-S3 backends, deploys the public edge, checks desired/applied revisions, waits for target DNS with source absent plus five-minute drain before removing old ingress, and probes HTTPS `/` and `/readyz`. It narrowly CAS-replaces monitor platformApiVpsIds, generation+1 and hostCollectorGeneration=None, preserving every Telegram field and encrypted credential. The parent checks authority and checkpoints before each effect. Only after native source-retirement ACK does the provider return true.

Register `PlatformInstallationMigrationProvider(app, store, checkpoint=...)` as `app.state.migration_platform_installation`. Item payload accepts `native` or `evidence` containing the exact native runtime proof. The generic parent remains responsible for operator/session authorization, workload-empty barrier, identity reservations, aggregate admission, final inventory and detach gates.

Uncertain native outcomes use `needs_attention`; they never restart source controllers or claim completion. Interrupted stages after target installation may require explicit recovery: retained source data and deterministic receipts are preserved. No production migration or SSH action was executed during implementation.


## Renewable peer authorization

The immutable capsule and publication intent exclude grant token/expiry. A source-only Ed25519 signing key pins the renewal public key in the original sealed capsule. Authenticated `POST` source `/v1/platform/handovers/renew` (Binding + original targetPublicKey) revalidates the same approved live source or its retained stopped/restart-disabled ownership and returns a signed grant sealed to the same target. It does not restart, re-fence or recopy private files. Authenticated `POST` target `/v1/platform/handovers/{migrationId}/grant` accepts Binding + envelope only after pinned signature, exact immutable capsule/binding, expiry and anti-stale checks. Its separate grant lock permits refresh while the native executor retains its journal execution lock. Native status exposes grantExpiresAt only. The authorized parent refreshes at five minutes remaining and can resume the same native journal through `/recover`; long DNS waits do not require private journal edits or new migration identity.


## Private hub relay and publication closure

API-bearing migrations require planner-approved `payload.privateRelayHubId`; the planner must exclude protected/FI nodes before setting it. Only this authoritative hub is inspected. Preflight saves `payload.privateRelayProof` binding hub/agent/container/immutable trusted installer image/configuration/upstreams. Native `platform-private-api-relay-v1` routes inspect and CAS-retarget only the same owned API-only nginx relay, preserving unrelated API upstreams. The relay journal supports replay after file publication/restart. Before completion the backend verifies the hub's authenticated read-only VPS endpoint through the preserved private SDK refresh address. No VPN routes, keys or profiles change. API moves where source or destination is the private hub explicitly block until a separate listener transition is implemented; unknown relay images/layouts block.

Public UI and public S3 endpoints require owning catalog service keys and the installer ports (18101 and8000). Grafana may remain on source only when `payload.deferredGrafanaPublications` contains the exact publication proof captured by an observability zone item in the original approved plan. Each proof binds pool/backend identity and selected full replicas (including exact native Grafana deployment port). A mere backend name is insufficient. Root orchestration must construct these fields from its protected-node and original-zone plan authority.
