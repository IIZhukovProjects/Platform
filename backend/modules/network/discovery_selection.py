"""Rank reported candidates, but return only a completely verified route."""
from dataclasses import replace
from .egress_routing import RouteUnavailable,select_route


def verified_route(policy,exits,proxy_hints,verify,*,now,session=None,
                   exclude_proxy_id=None,force_rotate=False):
    """Equivalent policy choice to eager verification, without loading losers.

    Hints are not permissions. Each candidate must pass the caller's complete
    authority/health check before it can leave this function. A failed edge is
    removed only from this request, never from global health or another pool.
    """
    remaining={(p.id,e) for p in proxy_hints for e in p.ready_exits}
    while True:
        proxies=tuple(replace(p,ready_exits=frozenset(e for n,e in remaining if n==p.id))
                      for p in proxy_hints)
        try:
            choice=select_route(policy,exits,proxies,now=now,session=session,
                exclude_proxy_id=exclude_proxy_id,force_rotate=force_rotate)
        except RouteUnavailable:
            # Preserve the existing request-local failed-proxy hint semantics:
            # after other policy-safe paths fail, the sole permitted path can
            # recover. This neither expands ACLs nor rotates a sticky exit.
            if not exclude_proxy_id or not any(p.id==exclude_proxy_id for p in proxies):raise
            choice=select_route(policy,exits,proxies,now=now,session=session,force_rotate=force_rotate)
        if verify(choice.proxy_id,choice.exit_id):return choice
        remaining.remove((choice.proxy_id,choice.exit_id))
