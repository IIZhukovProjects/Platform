"""Deterministic route selection; Platform auth resolves bindings before calling.

This module does no I/O and never treats a caller-provided session as authority.
The discovery service must load it from scoped persistent storage under a lock.
"""
from dataclasses import dataclass
from enum import StrEnum


class RouteUnavailable(ValueError):
    """A policy-safe route cannot currently be selected."""


class ExitState(StrEnum):
    READY = "ready"
    DRAINING = "draining"
    DOWN = "down"
    RETIRED = "retired"


@dataclass(frozen=True)
class Exit:
    id: str
    state: ExitState = ExitState.READY
    score: float = 0


@dataclass(frozen=True)
class Proxy:
    id: str
    # Only ready, permitted, applied links belong here, not configured links.
    ready_exits: frozenset[str]
    ready: bool = True
    score: float = 0


@dataclass(frozen=True)
class RoutePolicy:
    binding_id: str
    # all-active must be expanded by the scoped configuration repository.
    permitted_exits: frozenset[str]
    permitted_proxies: frozenset[str]
    allow_exit_change_on_path_loss: bool = False
    allow_rotation: bool = False


@dataclass(frozen=True)
class RouteSession:
    id: str
    binding_id: str
    exit_id: str
    proxy_id: str
    valid_until: float


@dataclass(frozen=True)
class RouteChoice:
    exit_id: str
    proxy_id: str
    reason: str


def select_route(policy: RoutePolicy, exits: tuple[Exit, ...],
                 proxies: tuple[Proxy, ...], *, now: float,
                 session: RouteSession | None = None,
                 exclude_proxy_id: str | None = None,
                 force_rotate: bool = False) -> RouteChoice:
    """Keep the exit sticky while replacing the path; never expand permissions.

    exclude_proxy_id is a per-request hint from the authorized client, not a
    persisted global health update. The caller checks the access grant separately.
    """
    if session and session.binding_id != policy.binding_id:
        raise RouteUnavailable("Session does not belong to this binding")
    if force_rotate and not policy.allow_rotation:
        raise RouteUnavailable("Exit rotation is not permitted")
    if len({e.id for e in exits}) != len(exits) or len({p.id for p in proxies}) != len(proxies):
        raise ValueError("Duplicate node identity")

    allowed = {e.id: e for e in exits if e.id in policy.permitted_exits}
    paths = [p for p in proxies if p.ready
             and p.id in policy.permitted_proxies and p.id != exclude_proxy_id]
    active = session if session and session.valid_until > now else None

    if active and not force_rotate:
        current = allowed.get(active.exit_id)
        if current and current.state in (ExitState.READY, ExitState.DRAINING):
            reachable = [p for p in paths if current.id in p.ready_exits]
            if reachable:
                chosen = min(reachable, key=lambda p: (
                    p.id != active.proxy_id, p.score, p.id))
                return RouteChoice(current.id, chosen.id,
                    "sticky" if chosen.id == active.proxy_id else "proxy-replaced")
            if not policy.allow_exit_change_on_path_loss:
                raise RouteUnavailable("No permitted path to the pinned exit")

    # Drain permits existing logical sessions, but never new assignments.
    candidates = [(e, p) for e in allowed.values() if e.state == ExitState.READY
                  for p in paths if e.id in p.ready_exits
                  and not (force_rotate and active and e.id == active.exit_id)]
    if not candidates:
        raise RouteUnavailable("No permitted route is available")
    exit, proxy = min(candidates, key=lambda pair: (
        pair[0].score + pair[1].score, pair[0].id, pair[1].id))
    reason = "created"
    if active:
        if force_rotate:
            reason = "explicit-rotation"
        elif active.exit_id not in allowed:
            reason = "exit-permission-removed"
        elif allowed[active.exit_id].state in (ExitState.DOWN, ExitState.RETIRED):
            reason = "exit-unavailable"
        else:
            reason = "path-lost-policy-fallback"
    elif session:
        reason = "session-expired"
    return RouteChoice(exit.id, proxy.id, reason)
