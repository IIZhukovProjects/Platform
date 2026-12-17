"""Claim, re-authorize, execute once and publish encrypted bounded results."""

import threading
from time import time
from uuid import uuid4

from opentelemetry.trace import get_current_span

from agent.src.infrastructure.tracing import span
from platform_backend.common.errors import DomainError
from platform_backend.infrastructure.trace_jobs import consume
from platform_backend.modules.identity.service import Principal

from .models import AccessJob
from .ports import DataBrowser


class AccessWorker:
    def __init__(
        self, service, principal_for, resolve_secret, browser: DataBrowser, owner=None
    ):
        self.service = service
        self.repository = service.repository
        self.principal_for = principal_for
        self.resolve_secret = resolve_secret
        self.browser = browser
        self.owner = owner or uuid4().hex

    def tick(self):
        self.repository.cleanup()
        claim = self.repository.claim(self.owner)
        if not claim:
            return False
        with consume(self.repository.engine, "data.access", claim["id"]):
            return self._execute(claim)

    def _execute(self, claim):
        job = AccessJob.model_validate_json(claim["payload"])
        current = get_current_span()
        if current.is_recording():
            current.set_attribute(
                "platform.data.queue_ms", max(0.0, (time() - claim["requested"]) * 1000)
            )
            current.set_attribute("platform.data.action", job.action)
        stop, cancelled = threading.Event(), threading.Event()

        def heartbeat():
            while not stop.wait(1):
                try:
                    if not self.repository.heartbeat(claim):
                        cancelled.set()
                        return
                except Exception:
                    cancelled.set()
                    return

        thread = threading.Thread(target=heartbeat, daemon=True)
        thread.start()
        attempted = False
        try:
            principal = (
                Principal("service:control", True)
                if job.actorId == "service:control"
                else self.principal_for(job.actorId)
            )
            request = self.service.decrypt(claim["input"])
            if request.pop("jobId", None) != job.id:
                raise DomainError("unavailable", "Invalid request context")
            if job.action == "keys.mutate" and job.requiredPermission is not None:
                permission = (
                    "data.content.delete"
                    if request["request"].get("operation") == "delete"
                    else "data.content.write"
                )
                if job.requiredPermission != permission:
                    raise DomainError(
                        "unavailable",
                        "KV mutation permission differs from immutable request",
                    )
            with self.repository.transaction() as records:
                resource = self.service.authorize_job(principal, job, records)
                if job.action == "mutations" and any(
                    m["operation"] == "delete" for m in request["request"]["changes"]
                ):
                    self.service._require(principal, "data.content.delete", resource)
                if (
                    job.action in ("objects.mutate", "keys.mutate")
                    and request["request"].get("operation") == "delete"
                ):
                    self.service._require(principal, "data.content.delete", resource)
                connection = records.one("connections", request["connectionId"])
                if (
                    resource.revision != request["resourceRevision"]
                    or connection.revision != request["connectionRevision"]
                ):
                    raise DomainError(
                        "conflict",
                        "Resource or connection changed while request was queued",
                    )
            credential = self.resolve_secret(connection.credentialRef)
            if cancelled.is_set():
                raise DomainError("conflict", "Job cancelled before execution")
            attempted = True
            with span(
                "data provider",
                attributes={
                    "platform.data.action": job.action,
                    "platform.data.kind": resource.kind,
                },
            ):
                result = self.browser.execute(
                    connection,
                    resource,
                    credential,
                    job.action,
                    request["request"],
                    cancelled,
                )
            import json

            if len(json.dumps(result).encode()) > 10 * 1024 * 1024:
                raise DomainError(
                    "invalid_input", "Result exceeds 10 MiB; narrow the selection"
                )
            encrypted = self.service.encrypt(
                {
                    "jobId": job.id,
                    "_connection": {
                        "id": connection.id,
                        "revision": connection.revision,
                        "maxBytes": request["request"].get("maxBytes", 104857600),
                        # Nested in an existing private field: an older API
                        # already removes _connection before validating output.
                        **(
                            {"rows": request["rowsContext"]}
                            if job.action == "rows" and "rowsContext" in request
                            else {}
                        ),
                    },
                    **result,
                }
            )
            if self.repository.finish(claim, "succeeded", result=encrypted):
                from .repository import now

                with self.repository.transaction() as records:
                    current = records.one("connections", connection.id)
                    from platform_backend.modules.vps.migration_authority import cluster_reserved
                    if current.revision == connection.revision and not cluster_reserved(records.connection, resource.clusterId):
                        records.save(
                            "connections",
                            current.model_copy(
                                update={"status": "available", "lastCheckedAt": now()}
                            ),
                        )
        except DomainError as exc:
            self.repository.finish(
                claim,
                "outcome-unknown" if job.write and attempted else "failed",
                error=str(exc),
            )
        except Exception:
            # Upstream errors can contain SQL values and credentials; never publish/log them.
            self.repository.finish(
                claim,
                "outcome-unknown" if job.write and attempted else "failed",
                error="Database operation could not be completed",
            )
        finally:
            stop.set()
            thread.join(timeout=2)
        return True
