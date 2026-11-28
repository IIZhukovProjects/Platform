"""Resolve the concrete HTTP template before authentication and audit.

FastAPI0.138 stores include_router branches in path-less lazy wrappers. Their
public matches() deliberately discards child scope, so authorization must use
the same concrete branch resolution as dispatch, including effective prefixes.
Keep that version adapter here rather than falling back to an unmatched route.
"""
from fastapi import routing as fastapi_routing
from starlette.routing import Match

_INCLUDED = getattr(fastapi_routing, "_IncludedRouter", ())


def _full_match(route, scope):
    if isinstance(route, _INCLUDED):
        # This is FastAPI's own resolution, preserving custom APIRoute.matches
        # and converted parameters. Nested effective branches already include
        # their combined parent prefix.
        match, child, selected, effective = route._match(scope)
        if match is not Match.FULL:
            return None
        if isinstance(selected, _INCLUDED):
            return _full_match(selected, scope)
        path = getattr(effective, "path", None) or getattr(
            getattr(effective, "starlette_route", None), "path", None)
    else:
        match, child = route.matches(scope)
        if match is not Match.FULL:
            return None
        path = getattr(route, "path", None)
    if not isinstance(path, str) or not path.startswith("/"):
        # An unsupported FULL match must never become an unauthenticated call.
        raise RuntimeError("Cannot resolve matched HTTP route for authorization")
    return path, child.get("path_params", {})


def match_route(routes, scope):
    for route in routes:
        resolved = _full_match(route, scope)
        if resolved is not None:
            return resolved
    return None
