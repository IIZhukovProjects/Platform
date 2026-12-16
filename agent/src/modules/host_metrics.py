"""Bounded host counters for the existing authenticated management channel."""

import base64
import math
import os
import threading
import time

import psutil
from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import (
    ExportMetricsServiceRequest,
)

PROTOCOL = "host-metrics-v1"
MAX_PAYLOAD = 256 * 1024
MAX_FILESYSTEMS = 32
PERSISTENT_FILESYSTEM_TYPES = frozenset(
    (
        "bcachefs",
        "btrfs",
        "ext2",
        "ext3",
        "ext4",
        "exfat",
        "f2fs",
        "jfs",
        "nilfs2",
        "ntfs",
        "ntfs3",
        "reiserfs",
        "ufs",
        "vfat",
        "xfs",
        "zfs",
    )
)
CPU_STATES = {
    "user": "user",
    "nice": "nice",
    "system": "system",
    "idle": "idle",
    "iowait": "wait",
    "irq": "interrupt",
    "softirq": "softirq",
    "steal": "steal",
}


class HostMetrics:
    def __init__(self, identity, *, system=None, clock=time.time, files_stat=os.stat):
        self.identity = identity
        self.system = system or psutil
        self.clock = clock
        self.lock = threading.Lock()
        self.files_stat = files_stat
        self.cached = {}

    def filesystem_points(self, persistent):
        def usage(disk, fields):
            return [
                (value, {**fields, "state": state})
                for state, value in (
                    ("used", disk.used),
                    ("free", disk.free),
                    ("reserved", max(0, disk.total - disk.used - disk.free)),
                )
            ]

        if not persistent:
            return usage(self.system.disk_usage("/"), {"mountpoint": "/"})

        # Refuse pseudo, container and remote filesystems before statvfs. A
        # blocking network filesystem must not hold up the sampler's cache.
        rows = [
            part
            for part in self.system.disk_partitions(all=True)
            if part.fstype in PERSISTENT_FILESYSTEM_TYPES
            and part.mountpoint.startswith("/")
            and part.device
            and all(
                len(value) <= 128 and value.isprintable()
                for value in (part.device, part.mountpoint)
            )
        ]
        rows.sort(
            key=lambda part: (
                part.mountpoint != "/",
                part.mountpoint.count("/"),
                part.mountpoint,
            )
        )
        points, devices, sources = [], set(), set()
        for part in rows[: MAX_FILESYSTEMS * 4]:
            try:
                device_id = self.files_stat(part.mountpoint).st_dev
                if device_id in devices or part.device in sources:
                    continue
                disk = self.system.disk_usage(part.mountpoint)
            except OSError:
                continue
            devices.add(device_id)
            sources.add(part.device)
            points.extend(
                usage(
                    disk,
                    {
                        "mountpoint": part.mountpoint,
                        "device": part.device,
                        "type": part.fstype,
                    },
                )
            )
            if len(devices) >= MAX_FILESYSTEMS:
                break
        return points

    def snapshot(self, *, persistent_filesystems=False):
        with self.lock:
            now = self.clock()
            cached = self.cached.get(persistent_filesystems)
            if cached and 0 <= now - cached["observedAt"] < 5:
                return dict(cached)
            request = ExportMetricsServiceRequest()
            scope = request.resource_metrics.add().scope_metrics.add()
            scope.scope.name = "platform.agent.host"
            stamp = int(now * 1_000_000_000)
            boot = int(self.system.boot_time() * 1_000_000_000)

            def metric(name, unit, points, *, cumulative=False):
                value = scope.metrics.add(name=name, unit=unit)
                target = value.sum if cumulative else value.gauge
                if cumulative:
                    target.aggregation_temporality = 2
                    target.is_monotonic = True
                for number, labels in points:
                    if not math.isfinite(number) or number < 0:
                        raise ValueError("Invalid host counter")
                    point = target.data_points.add(time_unix_nano=stamp)
                    if cumulative:
                        point.start_time_unix_nano = boot
                    if isinstance(number, int):
                        point.as_int = number
                    else:
                        point.as_double = number
                    for key, text in labels.items():
                        point.attributes.add(key=key).value.string_value = str(text)[
                            :128
                        ]

            cpus = self.system.cpu_times(percpu=True)
            if not 1 <= len(cpus) <= 256:
                raise ValueError("Host CPU count exceeds sampling bound")
            times = []
            for index, cpu in enumerate(cpus):
                fields = cpu._asdict()
                for key, state in CPU_STATES.items():
                    if key in fields:
                        number = fields[key]
                        if key in ("user", "nice"):
                            number -= fields.get(
                                "guest" if key == "user" else "guest_nice", 0
                            )
                        times.append((max(0.0, number), {"cpu": index, "state": state}))
            metric("system.cpu.time", "s", times, cumulative=True)
            memory = self.system.virtual_memory()
            free, buffered, cached = (
                memory.free,
                getattr(memory, "buffers", 0),
                getattr(memory, "cached", 0),
            )
            used = max(0, memory.total - free - buffered - cached)
            metric(
                "system.memory.usage",
                "By",
                [
                    (v, {"state": k})
                    for k, v in [
                        ("free", free),
                        ("buffered", buffered),
                        ("cached", cached),
                        ("used", used),
                    ]
                ],
            )
            metric("system.memory.available", "By", [(memory.available, {})])
            filesystems = self.filesystem_points(persistent_filesystems)
            if filesystems:
                metric("system.filesystem.usage", "By", filesystems)
            try:
                for minutes, load in zip((1, 5, 15), os.getloadavg()):
                    metric(f"system.cpu.load_average.{minutes}m", "1", [(load, {})])
            except OSError:
                pass
            interfaces = self.system.net_io_counters(pernic=True)
            selected = [
                (name, counter)
                for name, counter in sorted(interfaces.items())
                if not name.startswith(("lo", "docker", "veth", "br-"))
            ][:64]
            for name, unit, fields in [
                ("system.network.io", "By", ("bytes_recv", "bytes_sent")),
                ("system.network.errors", "{errors}", ("errin", "errout")),
                ("system.network.dropped", "{packets}", ("dropin", "dropout")),
            ]:
                metric(
                    name,
                    unit,
                    [
                        (
                            getattr(counter, field),
                            {"device": device, "direction": direction},
                        )
                        for device, counter in selected
                        for direction, field in zip(("receive", "transmit"), fields)
                    ],
                    cumulative=True,
                )
            payload = request.SerializeToString()
            if len(payload) > MAX_PAYLOAD:
                raise ValueError("Host metrics exceed payload bound")
            cached = {
                "protocol": PROTOCOL,
                "identity": self.identity.public()["identity"],
                "observedAt": now,
                "payload": base64.b64encode(payload).decode(),
            }
            if persistent_filesystems:
                cached["persistentFilesystems"] = True
            self.cached[persistent_filesystems] = cached
            return dict(cached)
