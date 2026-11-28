# Checked VPN Platform companion candidate

This branch starts at c712461 and contains reviewed VPN backend/agent/CLI changes
and five narrow runtime-secret/nullable-identity UI companions. Other dirty frontend,
mock, README and unreviewed documentation changes were not absorbed. The original
working tree status and selected file bytes are unchanged; selection fingerprints
and exact checks are recorded in vpn-release-evidence.json. Source remains a
candidate; neither publication nor a production rollout was performed here.

## Included behavior

Assigned VPS topology/regions/roles, service-bound discovery and runtime secrets,
immutable control/transport/HTTP-relay/WG-forward outboxes, guarded native action
contracts, centralized WG catalog receipts, public relay/TUN/WG telemetry, scoped
Mimir history and SSH enrollment are present. The companion VPN app revision is
db25727. The existing management lane remains separate. New capabilities still
require a checked root package and explicit role delivery; a version bump is not a
native capability installation receipt or an instruction to upgrade the fleet.

Bundled agent metadata, identity, API default and backend dependency now agree on
0.2.5. The old backend dependency on0.2.4 would make a real wheel/API image install
conflict despite source tests passing. The migration command no longer prints the
stale version35 hint; actual database initialization reaches38. The packaging
regression check verifies the dependency against the bundled agent metadata.

## Verification

The full backend/worker/agent/CLI/mock source suite passes on local Linux/arm64:
893 passed,34 skipped, including the real terminal shell case. The corresponding
Mac host run has897 passed,29 skipped and one PTY cleanup EPERM failure in unchanged
process code. No PermissionError suppression or test exclusion was introduced to
hide it. Architecture-specific image/canary checks on the chosen deployment host
are still required; this local build is not an amd64/real-systemd fleet proof.

Separate isolated PostgreSQL checks passed414. VPN application/contract checks
against this candidate passed76 (+one opt-in Mimir skip; its direct store test was
verified separately in the VPN repo). The actual native Linux paired path passed
all32 assertions with this Platform source: queue, authenticated ICMP control,
owned data link/HTTP relays, packet-loss telemetry and WG-forward isolation/expiry.
No real VPS was contacted. Frontend TypeScript/build and36 unit checks passed.

Four wheel packages were built and installed outside the source tree. The checker
verifies12 critical module imports resolve to installed bytes matching their wheel
and confirms the backend/agent dependency. A real API image built successfully;
its offline factory creates schema38 and the expected VPN routes with version0.2.5
without networking or host mounts. Exact wheel/image/log/source fingerprints are
in the evidence file. Floating third-party/base-image inputs are recorded by the
built image ID; do not call a future unpinned rebuild byte-identical.

Reproduce package checks with the same interpreter/dependencies:

```sh
python -m pip wheel --no-deps --no-build-isolation ./agent ./backend ./backend/workers/vps ./cli --wheel-dir /tmp/platform-vpn-wheels
python -m pip install --no-deps --target /tmp/platform-vpn-installed /tmp/platform-vpn-wheels/*.whl
python -I scripts/check-vpn-release.py --installed /tmp/platform-vpn-installed --wheels /tmp/platform-vpn-wheels
docker build --target api -f backend/Dockerfile -t platform-vpn-release-api:local .
docker run --rm -i --network none platform-vpn-release-api:local python - < scripts/check-vpn-api-image.py
```

Use a fresh install target and verify output bytes. The prepared bundle/branch is
independent of the mixed developer tree; do not stash/reset that original tree or
apply the entire companion patch on top of its already-present uncommitted code.

## Rollout gates

The GitHub Platform origin is public and currently empty. Initial publication
would expose the pre-existing local history as well as this feature. Publication
visibility/intent must be resolved before uploading this candidate. No repository
visibility change or public push was performed by these checks.

An authenticated management session, database/configuration backup, chosen target
architecture build and a non-protected canary are required before live rollout.
Protect GR1 and all existing Outline/Amnezia/legacy ICMP services. Do not reset or
automatically upgrade GR1 or the legacy Russian WG host. A parallel new ingress
on that Russian host must keep separate interface/port/state and preserve all
existing profiles and keys. Test new foreign roles on the other assigned hosts.

This candidate does not declare full legacy parity, foreign OS/bootstrap/systemd
support, live AI provider/proxy failover, profile migration/rollback or final
vpn.iizhukov.ru deployment complete. Those requirements remain part of the goal.
