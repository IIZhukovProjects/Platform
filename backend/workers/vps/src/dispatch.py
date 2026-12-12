"""Explicit operation registry; queue execution does not know workflow details."""

from dataclasses import dataclass
from functools import partial
from typing import Mapping, Protocol

from platform_backend.modules.vps import service as state
from platform_backend.modules.vps.repository import Store

from .internet import reconcile as reconcile_internet
from .internet_nodes import apply_node
from .wg_sessions import read_sessions
from .control import apply_control
from .transport import dispatch_transport
from .relay import dispatch_relay
from .wg_forward import dispatch_forward
from .enrollment import prepare_enrollment, confirm_enrollment
from . import jobs
from .agents import run_agent_job
from .connections import run_check
from .hosts import run_host_job
from .monitoring import apply_monitoring
from .notifications import set_telegram_delivery
from .observability import deploy_zone_site
from .observability_backups import prune_journal_backup, run_journal_job
from .observability_dns import KIND as OBSERVABILITY_DNS
from .observability_dns import publish_observability_dns
from .observability_host import configure_host_collector
from .recovery_inspect import inspect_recovery_fence
from platform_backend.modules.observability.recovery_staging import INSPECT_WITNESS_KIND
from .traffic import apply_proxy, issue_certificates, observe_proxy


class JobHandler(Protocol):
    def __call__(self, store: Store, job: dict) -> dict: ...


@dataclass(frozen=True)
class JobDefinition:
    handler: JobHandler
    check_access: bool = True
    allow_detached: bool = False
    bootstrap_agent: bool = True


class JobDispatcher:
    def __init__(self, definitions: Mapping[str, JobDefinition]):
        self.definitions = dict(definitions)

    def execute(self, store: Store, job: dict) -> dict:
        definition = self.definitions.get(job["kind"])
        if definition is None:
            raise ValueError("Unknown control operation")
        if definition.check_access:
            host = store.host(job["host_id"])
            agent = (state.ensure_agent(store, host["id"]) if definition.bootstrap_agent
                     else state.existing_agent(store, host["id"]))
            if agent is None:
                raise ValueError("An existing enrolled agent is required")
            if agent["status"] == "revoked" or agent.get("desired_status") == "revoked":
                raise ValueError("Agent is revoked; explicit re-enrollment is required")
            if host["status"] == "detached" and not definition.allow_detached:
                raise ValueError("VPS is detached")
        return definition.handler(store, job)


def create_dispatcher(client_factory):
    return JobDispatcher(
        {
            "internet.reconcile": JobDefinition(reconcile_internet, check_access=False),
            "internet.node.apply": JobDefinition(apply_node),
            "internet.wg-sessions.read": JobDefinition(read_sessions),
            "agent.control.apply": JobDefinition(apply_control),
            "internet.transport.dispatch": JobDefinition(dispatch_transport, bootstrap_agent=False),
            "internet.relay.dispatch": JobDefinition(dispatch_relay, bootstrap_agent=False),
            "internet.wg-forward.dispatch": JobDefinition(dispatch_forward, bootstrap_agent=False),
            "traffic.observe": JobDefinition(observe_proxy, check_access=False),
            "traffic.apply": JobDefinition(apply_proxy),
            "traffic.certificates": JobDefinition(issue_certificates),
            "vps.connection-check": JobDefinition(run_check, check_access=False),
            "vps.detach": JobDefinition(run_host_job, allow_detached=True),
            "vps.enrollment.prepare": JobDefinition(prepare_enrollment),
            "vps.enrollment.confirm": JobDefinition(partial(confirm_enrollment, client_factory=client_factory)),
            "vps.onboard": JobDefinition(
                partial(jobs.onboard, client_factory=client_factory)
            ),
            "vps.configure": JobDefinition(jobs.configure),
            "network.dns": JobDefinition(jobs.publish_dns),
            "network.delivery-dns": JobDefinition(jobs.publish_delivery_dns),
            OBSERVABILITY_DNS: JobDefinition(publish_observability_dns),
            "observability.journal-prune": JobDefinition(prune_journal_backup),
            "observability.journal-backup": JobDefinition(run_journal_job),
            "observability.journal-restore": JobDefinition(run_journal_job),
            "observability.monitoring": JobDefinition(apply_monitoring),
            'observability.telegram-delivery': JobDefinition(
                partial(set_telegram_delivery, client_factory=client_factory)),
            "observability.monitoring-host": JobDefinition(partial(apply_monitoring, host=True)),
            INSPECT_WITNESS_KIND: JobDefinition(inspect_recovery_fence, check_access=False),
            "observability.collector": JobDefinition(configure_host_collector),
            "observability.deploy": JobDefinition(deploy_zone_site),
            "vps.observe": JobDefinition(jobs.ObserveJob(client_factory)),
            "vps.command": JobDefinition(
                jobs.CommandJob(client_factory, "/v1/commands")
            ),
            "vps.project-down": JobDefinition(
                jobs.CommandJob(
                    client_factory,
                    "/v1/projects/{projectId}/down",
                    ("projectId",),
                    jobs.project_stopped,
                )
            ),
            "vps.service-action": JobDefinition(
                jobs.CommandJob(
                    client_factory,
                    "/v1/services/{serviceName}/actions",
                    ("serviceName",),
                )
            ),
            "vps.cancel-command": JobDefinition(jobs.CancelCommandJob(client_factory)),
            **{
                "agent." + action: JobDefinition(run_agent_job, check_access=False)
                for action in (
                    "upgrade",
                    "re-enroll",
                    "rotate-credential",
                    "revoke",
                    "restart",
                    "check",
                )
            },
        }
    )
