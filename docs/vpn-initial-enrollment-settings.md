# Initial settings for manual VPN node enrollment

An existing VPS can have Docker CE, Compose and VPN containers that must remain
under their current owner. The native agent's default Debian/Ubuntu package plan
installs `docker.io`; that conflicts with Docker CE's `containerd.io`.

After manual (`ssh-script`) registration has prepared its first desired spec,
`POST /api/v1/vps/{id}/enrollment/prepare` also accepts the following optional body:

```json
{
  "expectedGeneration": 1,
  "settings": {
    "packages": {"docker": false, "compose": false, "wireguard": true, "dns": true, "nginx": false},
    "ingress": {"enabled": false, "visibility": "private", "listenPorts": [80]},
    "terminalEnabled": true
  }
}
```

Use the actual current desired generation, not the example's value. False package
flags mean that this installer does not manage those packages; they neither
uninstall existing software nor prove that an external Docker runtime is ready.
The example also disables the native private nginx ingress for an exit-only node.
WireGuard tools remain required, and enabling private ingress requires nginx.

Save the body as JSON and use:

```sh
platform vps enrollment-prepare VPS_ID --settings initial.json --idempotency-key UNIQUE_STEP
```

Wait for that same operation to succeed, then export the new native enrollment
and rebuild its composite SSH installer. A failed previous installer is not
silently replayed. An already running/confirmed agent uses its normal lifecycle
instead of this initial preparation endpoint.

Preparation is privileged, limited to unconfirmed manual nodes, and performs no
SSH/HTTP calls to the node. It preserves its keys, credential, address, network
and policies. The desired generation is checked while holding the host/agent
locks, so a stale preparation cannot overwrite a changed spec or a concurrently
confirmed node. Identical retries reuse the existing generation. Empty bodies
and `{}` keep the existing prepare behavior and old CLI compatibility.

Validation: real API/worker tests cover external package ownership, exact key
preservation, authenticated private export, replay, stale generations, concurrent
confirmation, ready/automatic-node refusal and rejected identity/network edits.
This document describes source behavior; see live rollout evidence for which
core revision is currently deployed.
