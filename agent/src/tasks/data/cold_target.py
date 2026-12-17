"""Read-only admission proof for an unused cold migration destination identity."""

from ..validation import safe


def inspect_target(runtime, identity):
    identity = safe(identity)
    root = runtime.root / "instances" / identity
    # Include stopped containers. Label-free leftovers with the canonical data
    # name are also occupied; never create directories/tasks/fence on this GET.
    for selection in ("label=platform.data.instance=" + identity, "name=^pd-" + identity + "-"):
        output = runtime.run(["docker", "ps", "-aq", "--no-trunc", "--filter", selection])
        if output.strip():
            return {"available": False, "reason": "Existing containers use this destination identity"}
    if root.is_symlink():
        return {"available": False, "reason": "Unsafe destination instance root"}
    if root.exists():
        if not root.is_dir():
            return {"available": False, "reason": "Destination identity is not a directory"}
        for path in root.iterdir():
            if path.name not in ("lock", "fence") or path.is_symlink() or not path.is_file():
                return {"available": False, "reason": "Destination contains retained data or an unfinished import"}
    return {"available": True}
