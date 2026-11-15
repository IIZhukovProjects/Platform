"""Read Docker cgroup v2 usage without sampling every container with docker stats."""

from pathlib import Path
import re


CONTAINER = re.compile(r"[a-f0-9]{12,64}")


def usage(runtime, instance):
    name = "pd-" + instance
    output = runtime.run(
        [
            "docker",
            "ps",
            "--filter",
            "label=com.docker.compose.project=" + name,
            "--format",
            "{{.ID}}",
        ],
        timeout=4,
    )
    ids = [
        value for value in output.decode().splitlines() if CONTAINER.fullmatch(value)
    ]
    if not ids:
        return {}
    pids = runtime.run(
        ["docker", "inspect", "--format", "{{.State.Pid}}", *ids], timeout=4
    )
    groups = set()
    for line in pids.decode().splitlines():
        try:
            path = Path("/proc") / str(int(line)) / "cgroup"
            group = next(
                row[3:]
                for row in path.read_text().splitlines()
                if row.startswith("0::")
            )
            if group and group != "/" and ".." not in Path(group).parts:
                groups.add(Path("/sys/fs/cgroup") / group.lstrip("/"))
        except (OSError, ValueError, StopIteration):
            continue
    cpu = memory = 0
    sampled = False
    for group in groups:
        try:
            stats = dict(
                line.split() for line in (group / "cpu.stat").read_text().splitlines()
            )
            memory += int((group / "memory.current").read_text())
            cpu += int(stats["usage_usec"])
            sampled = True
        except (OSError, KeyError, ValueError):
            continue
    return {"cpuSeconds": cpu / 1_000_000, "memoryBytes": memory} if sampled else {}
