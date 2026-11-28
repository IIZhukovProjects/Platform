# User-WG direct destination profiles

Follow-up source branch based on the checked dc6ea24 candidate. The original
candidate/bundle and unrelated user worktree remain unchanged. This branch is not
published or deployed; the Platform repository visibility decision is pending.

`InternetConfiguration` now accepts up to32 `wireguardDirectProfiles`; an ingress
may reference one with `directProfileId`, or leave the reference null. Each profile
has `id`, normalized IDNA suffix `domains`, validated public `networks`, `seedIps`
and `maxTtlSeconds` (1..600, default300). Lists have explicit bounds. All descendants
of a suffix match at label boundaries; `.yandex` is the only permitted TLD-wide
suffix. Private/special-purpose CIDR overlap is rejected across the whole range,
including the interior-private-space case8.0.0.0/6.

References/IDs are checked before commit. A referenced ingress must have the
explicit RU inventory region at configuration and controller-read time. The node
compiler repeats the check. The pure profile contract is copied byte-for-byte
into the node package and checked by a cross-repository test. It has no dnspython
or node runtime dependency in Platform.

These profiles apply only to user WireGuard. Existing application HTTP bindings,
foreign destination profiles, proxy pools and HTTP egress selection are unchanged.
The public ingress projection carries only the profile reference. No private key
or DNS query information is added to a profile/controller receipt.

The fixed root node driver binds each eligible device to its current WG catalog,
chosen authorized exit and live entry/data-forward grants; its kernel lease is
the minimum of those authorities. Scope and real packet evidence are described
in the VPN repository docs/direct-kernel.md. The test uses actual Platform
publication/queue/native actions and isolated Linux/ICMP/WG peers, not a VPS rollout.

The normalized optional WG field changes policy digests; use fresh authority and
sequence on the unreleased upgrade, never edit an old floor. The config extension
uses the existing versioned JSON configuration; no database schema change is
required. Database schema remains38, API version remainsv1 and native agent version0.2.5.

Installed-wheel and API-image smoke scripts now include the new profile module
and schema. Live enabling remains gated on the VPN managed unprivileged DNS/root
broker work, capability/readiness, recursive/provider checks and tested migration.
No production agent or protected VPN node is changed by this branch.
