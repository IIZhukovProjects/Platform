"""Opt-in rates for one zone and VPS. A shared stream never authorizes log filtering."""

import json
import os
import re
import stat
from dataclasses import dataclass
from itertools import permutations

from platform_backend.common.errors import DomainError

PROFILE = "bounded-60s-v1"
INTERVAL = 60
BATCH_TIMEOUT = "10s"
BATCH_LIMIT = 128
_PROTECTED = re.compile(r"(?i)vpn|wireguard|audit|аудит")


def _unique(items):
    values = dict(items)
    if len(values) != len(items):
        raise ValueError
    return values


@dataclass(frozen=True)
class CollectorProfile:
    zone_id: str
    host_id: str
    project_ids: tuple[str, ...]

    def __post_init__(self):
        if (
            not re.fullmatch("obs_[a-f0-9]{32}", self.zone_id)
            or not re.fullmatch("vps_[a-f0-9]{32}", self.host_id)
            or not isinstance(self.project_ids, tuple)
            or len(set(self.project_ids)) != len(self.project_ids)
            or any(not re.fullmatch("prj_[a-f0-9]{32}", p) for p in self.project_ids)
        ):
            raise ValueError("Invalid collector scope")

    def require_host(self, host_id):
        if self.host_id != host_id:
            raise ValueError("Collector profile belongs to a different VPS")

    def require_projects(self, projects):
        allowed = {
            p["id"]
            for p in projects
            if p.get("name")
            and not _PROTECTED.search(p["name"])
            and not _PROTECTED.search(p.get("slug", ""))
        }
        if not set(self.project_ids) <= allowed:
            raise DomainError(
                "invalid_input", "Collector log profile includes an unavailable project"
            )


def collector_policy(state_dir, zone, host):
    """No global switch. Absent is unchanged, malformed or misplaced is a hard failure."""
    if not (
        zone
        and host
        and re.fullmatch("obs_[a-f0-9]{32}", zone)
        and re.fullmatch("vps_[a-f0-9]{32}", host)
    ):
        return None
    filename = f"observability-collector-{zone}-{host}.json"
    try:
        try:
            directory = os.open(state_dir, os.O_RDONLY | os.O_DIRECTORY)
            try:
                fd = os.open(
                    filename,
                    os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                    dir_fd=directory,
                )
            finally:
                os.close(directory)
        except FileNotFoundError:
            return None
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_nlink != 1
                or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) not in (0o400, 0o600)
            ):
                raise ValueError
            raw = stream.read(4097)
        if not 0 < len(raw) <= 4096:
            raise ValueError
        data = json.loads(raw, object_pairs_hook=_unique)
        if (
            not isinstance(data, dict)
            or set(data) != {"zoneId", "vpsId", "profile", "projectIds"}
            or (data["zoneId"], data["vpsId"], data["profile"]) != (zone, host, PROFILE)
            or not isinstance(data["projectIds"], list)
        ):
            raise ValueError
        return CollectorProfile(zone, host, tuple(data["projectIds"]))
    except (OSError, ValueError, TypeError, RecursionError):
        raise DomainError("invalid_input", "Invalid scoped collector profile") from None


def apply_host_profile(config, profile, host_id):
    profile.require_host(host_id)
    config["receivers"]["hostmetrics"]["collection_interval"] = f"{INTERVAL}s"
    # Count records, not serialized bytes. Leave shared Docker stats, scrapes,
    # drain pipelines, and exporter queues entirely alone.
    processors = config["processors"]
    pipelines = config["service"]["pipelines"]
    batch = {
        "send_batch_size": BATCH_LIMIT,
        "send_batch_max_size": BATCH_LIMIT,
        "timeout": BATCH_TIMEOUT,
    }
    if "docker_stats" in config["receivers"]:
        processors["batch/host"] = batch
        pipelines["metrics"]["processors"] = [
            "batch/host" if name == "batch" else name
            for name in pipelines["metrics"]["processors"]
        ]
    else:
        processors["batch"] = batch


# Match complete, known records, never general log levels or fragments. In
# particular a quoted audit marker can be escaped and cannot safely be excluded
# by a denylist. Additional or repeated JSON keys must always pass through.
def _flat_json(*fields):
    alternatives = (r"[ \t]*,[ \t]*".join(order) for order in permutations(fields))
    return r"\{[ \t]*(?:" + "|".join(alternatives) + r")[ \t]*\}"


_HEARTBEAT = _flat_json(
    r'"level"[ \t]*:[ \t]*"(?:DEBUG|debug)"', r'"message"[ \t]*:[ \t]*"heartbeat"'
)
_DEBUG = r"^[ \t]*(?:(?:DEBUG:?|\[DEBUG\])[ \t]+heartbeat|" + _HEARTBEAT + r")[ \t]*$"
_REQUEST = r"(?:GET|HEAD) /(?:healthz?|readyz?|readiness)/? HTTP/(?:1\.[01]|2(?:\.0)?)"
_ACCESS_TIME = (
    r"\[[0-9]{2}/[A-Za-z]{3}/[0-9]{4}:[0-9]{2}:[0-9]{2}:[0-9]{2} [+-][0-9]{4}\]"
)
_HEALTH = (
    r"^[ \t]*(?:INFO:?[ \t]+)?(?:[0-9a-fA-F.:\[\]]+ - (?:- " + _ACCESS_TIME + r" )?)?"
    r'(?:"'
    + _REQUEST
    + r'"|'
    + _REQUEST
    + r") 2[0-9]{2}(?: (?:OK|No Content|[0-9]+))?[ \t]*$"
)
_HEALTH_JSON = (
    r"^[ \t]*"
    + _flat_json(
        r'"method"[ \t]*:[ \t]*"(?:GET|HEAD)"',
        r'"path"[ \t]*:[ \t]*"/(?:healthz?|readyz?|readiness)/?"',
        r'"status(?:_code)?"[ \t]*:[ \t]*2[0-9]{2}',
    )
    + r"[ \t]*$"
)


def log_stages(project_id):
    """Require the scoped workload identity. Core control-plane streams lack service IDs."""
    selector = (
        '{platform_project_id="' + project_id + '",platform_application_id=~".+",'
        'application=~".+",platform_service_id=~".+",'
        'service_name=~".+",service_name!~"(?i).*(vpn|wireguard|audit|аудит).*",'
        'application!~"(?i).*(vpn|wireguard|audit|аудит).*"}'
    )
    stages = []
    for reason, expression in (
        ("debug", _DEBUG),
        ("health_success", _HEALTH),
        ("health_success", _HEALTH_JSON),
    ):
        query = selector + " |~ " + json.dumps(expression)
        stages.append(
            "stage.match {\n selector = "
            + json.dumps(query, ensure_ascii=False)
            + '\n action = "drop"\n drop_counter_reason = "platform_'
            + reason
            + '"\n}'
        )
    return "\n".join(stages)
