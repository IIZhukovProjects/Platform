from __future__ import annotations

import json
import time

from platform_backend.infrastructure.ssh import inspect_host_key as inspect_key
from platform_backend.modules.vps import repository
from platform_backend.modules.vps.repository import identifier


def run_check(store, job):
    row = store.host(job["host_id"])
    public = json.loads(row["public"])
    key = inspect_key(public["sshHost"], public["sshPort"])
    challenge = identifier("ssh_check")
    value = {
        "hostId": row["id"],
        "host": public["sshHost"],
        "port": public["sshPort"],
        "key": key,
        "expiresAt": time.time() + 120,
    }
    repository.create_secret_setting(store, "hostkey:" + challenge, value)
    return {
        "presentedFingerprint": key["fingerprint"],
        "knownFingerprint": public.get("hostKeyFingerprint"),
        "hostKeyState": "verified"
        if public.get("hostKeyFingerprint") == key["fingerprint"]
        else "changed"
        if public.get("hostKeyFingerprint")
        else "unverified",
        "challengeId": challenge,
        "expiresAt": value["expiresAt"],
    }
