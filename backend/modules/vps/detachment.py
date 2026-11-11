"""VPS detach plan consumer fingerprint policy."""
import hashlib
import json


def project_fingerprint(projects):
    values = sorted(((p["projectId"], p["digest"]) for p in projects))
    return hashlib.sha256(
        json.dumps(values, separators=(",", ":")).encode()
    ).hexdigest()
