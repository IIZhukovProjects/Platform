"""Public VPS services. Internal helpers are not cross-module entry points."""

import json

from .models import AGENT_VERSION
from .projections import sanitize, public_spec, public_agent, configuration_projection
from .repository import (
    initialize,
    ensure_agent,
    existing_agent,
    get_agent,
    set_desired,
    persist_spec,
    mark_applied,
    observe_agent,
    audit,
    step,
    operation_steps,
)
from .naming import host_dns_label
from .detachment import inventory_fingerprint
from .access import require_host, active_host, agent_client, agent_request
from .connections import confirm_host_key, change_connection
from .hosts import (
    request_operation,
    filter_hosts,
    register_host,
    change_host,
    create_detach_plan,
    request_detach,
    cancel_operation,
)
from .configuration import request_configuration
from .agents import find_agent, agent_for_host, list_agents, request_agent_action
from .connections import request_connection_check
from .terminal import (
    read_terminal,
    replace_terminal,
    create_terminal,
    revoke_terminal,
    claim_terminal,
    terminal_credentials,
    terminal_active,
    close_terminal,
)


def authorize_queued_command(store, job):
    """Queued user commands do not retain permissions revoked before dispatch."""
    from .migration_authority import require_control_authority
    with store.engine.connect() as connection:
        require_control_authority(connection, job["host_id"], job["kind"], json.loads(job["input"]))
    if job.get("kind") in ("internet.reconcile", "internet.node.apply", "internet.wg-sessions.read"):
        # Typed internet operations have their own live workload/scope checks.
        # Reconcile only observes receipts; node.apply rechecks controller authority
        # and config revision before every external effect in its handler.
        return
    if not job.get("actor_user_id"):
        return
    from platform_backend.modules.identity.repository import IdentityRepository
    from platform_backend.common.errors import DomainError
    import time
    identity = IdentityRepository(store.engine)
    actor = identity.principal(job["actor_user_id"])
    session = identity.one("sessions", id=job["actor_session_id"])
    if not session or session["user_id"] != actor.user_id or session["revoked"] or session["expires_at"] <= time.time() or time.time()-session["last_seen_at"] > store.config.session_idle_seconds:
        raise DomainError("forbidden", "Command owner session is no longer active")
    if job.get("kind")=="internet.transport.dispatch":
        actor.require("network.internet.manage");actor.require("vps.agent.manage");actor.require("vps.prepare")
        return
    if job.get("kind") in ("agent.control.apply","vps.enrollment.prepare","vps.enrollment.confirm"):
        actor.require("vps.agent.manage");actor.require("vps.prepare")
        return
    if job.get('kind') == 'observability.telegram-delivery':
        actor.require('observability.alerts.channels.manage')
        return
    if job.get('kind') == 'observability.recovery-fence-witness':
        actor.require('observability.zone.manage')
        actor.require('vps.command')
        return
    if job.get('kind') == 'observability.deploy':
        if 'operatorFenceFloor' in json.loads(job['input']):
            actor.require('observability.zone.manage')
    if job["kind"] == "agent.upgrade" and json.loads(job["input"]).get("mode") == "software-only":
        actor.require("vps.agent.manage")
        return
    from .repository import host_project_ids
    actor.require("vps.read", host_project_ids(store, job["host_id"]))
    actor.require("vps.command")
