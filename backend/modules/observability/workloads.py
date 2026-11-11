"""A revocable workload credential can obtain only its own short-lived OTLP key."""

import hashlib
import hmac
import re
from ipaddress import IPv4Address
from secrets import token_urlsafe
from uuid import uuid4

from platform_backend.common.errors import DomainError
from platform_backend.modules.identity.permissions import Principal

from .models import ObservabilityWorkload
from .repository import WorkloadRepository

REFRESH_PATH = "/api/v1/observability/workload-token"
CREDENTIAL = re.compile(r"ow_([0-9a-f]{32})\.([a-zA-Z0-9_-]{43})")


class WorkloadService:
    def __init__(self, zones):
        self.zones = zones
        self.repository = WorkloadRepository(zones.repository.engine)

    def create(self, actor, application_id, environment_id, service_id):
        runtime = self.zones.runtime(
            actor, application_id, environment_id, service_id, lifetime_seconds=300
        )
        with self.zones.projects.transaction() as records:
            application = records.one("applications", application_id)
        config = self.zones.repository.store.network()
        try:
            address = IPv4Address(config["mesh_hub_ip"])
            if (
                not address.is_private
                or address.is_loopback
                or address.is_link_local
                or address.is_unspecified
            ):
                raise ValueError("Invalid private control endpoint")
        except (KeyError, ValueError):
            raise DomainError(
                "unavailable", "Private platform endpoint is not configured"
            ) from None
        secret, ident = token_urlsafe(32), "ow_" + uuid4().hex
        self.repository.create(
            {
                "id": ident,
                "project_id": application.projectId,
                "application_id": application_id,
                "environment_id": environment_id,
                "service_id": service_id,
                "zone_id": runtime.zoneId,
                "secret_hash": hashlib.sha256(secret.encode()).hexdigest(),
                "revoked": 0,
            }
        )
        runtime.environment.update(
            {
                "PLATFORM_OBSERVABILITY_REFRESH_URL": f"http://{address}:8000{REFRESH_PATH}",
                "PLATFORM_OBSERVABILITY_CREDENTIAL": ident + "." + secret,
            }
        )
        return {
            "identity": self.present(self.repository.get(ident)),
            "runtime": runtime,
        }

    def authenticate(self, authorization):
        if not authorization.startswith("Bearer "):
            raise DomainError("unauthenticated", "Workload credential required")
        credential = authorization.removeprefix("Bearer ")
        match = CREDENTIAL.fullmatch(credential)
        if match is None:
            raise DomainError("unauthenticated", "Invalid workload credential")
        ident = "ow_" + match[1]
        record = self.repository.get(ident)
        candidate = hashlib.sha256(match[2].encode()).hexdigest()
        expected = record["secret_hash"] if record else "0" * 64
        if (
            not hmac.compare_digest(candidate, expected)
            or not record
            or record["revoked"]
        ):
            raise DomainError("unauthenticated", "Invalid workload credential")
        return record

    def refresh(self, record):
        # Re-read after authentication so revocation applies to the next issuance.
        current = self.repository.get(record["id"])
        if not current or current["revoked"]:
            raise DomainError("unauthenticated", "Workload credential revoked")
        actor = Principal(
            "workload:" + current["id"],
            False,
            grants=(("project", current["project_id"], ("application.deploy",)),),
        )
        runtime = self.zones.runtime(
            actor,
            current["application_id"],
            current["environment_id"],
            current["service_id"],
            lifetime_seconds=300,
        )
        if runtime.zoneId != current["zone_id"]:
            raise DomainError("forbidden", "Workload observability zone changed")
        return runtime

    def list(self, actor, application_id):
        application = self.zones.projects.one("applications", application_id)
        actor.require("application.deploy", [application.projectId])
        return [self.present(row) for row in self.repository.list(application_id)]

    def revoke(self, actor, application_id, ident):
        self.list(actor, application_id)
        record = self.repository.get(ident)
        if not record or record["application_id"] != application_id:
            raise DomainError("not_found", "Workload identity not found")
        self.repository.revoke(ident)

    @staticmethod
    def present(row):
        return ObservabilityWorkload(
            id=row["id"],
            applicationId=row["application_id"],
            environmentId=row["environment_id"],
            serviceId=row["service_id"],
            zoneId=row["zone_id"],
            revoked=bool(row["revoked"]),
        )
