# Concrete routes for VPN authorization and release acceptance

A live GET to /api/v1/network/internet/configuration returned500 before dispatch.
The API log showed AttributeError: _IncludedRouter has no attribute path. This
is a routing/authentication failure, not proof that the requested internet API is
installed in the current production release. Production was not changed.

The existing middleware iterated app.routes, called matches(), then read path.
FastAPI0.138 can keep lazy include_router branches without path, whose public
matches also discards the concrete child scope. Treating those as unmatched would
bypass the middleware's normal authorization branch, so that is not an acceptable
fallback.

api/common/route_matching.py isolates the compatibility adapter. For lazy branches
it calls FastAPI's own concrete resolver, follows combined nested branches and
uses the effective template plus converted parameters. Custom APIRoute.matches,
method precedence and ordinary flat routes are preserved. An unsupported FULL
match raises and fails closed instead of being called as an unmatched endpoint.
Older flat-router versions continue through their ordinary matches/path behavior.
The version-dependent lazy adapter is deliberately in one tested module.

The actual Platform HTTP tests verify the internet configuration route using the
control token, a real administrator session, no session and an ordinary account.
Expected outcomes are200,200,401,403. Nested prefixes, integer parameters, method
mismatch and custom matching are exercised against real FastAPI dispatch. A
synthetic unknown FULL matcher must fail closed.

Acceptance: local FastAPI0.138.1 API/identity/egress set196passed/2skipped; Linux
FastAPI0.165.0 set194passed/4skipped. The installed API wheel's two modified source
modules match exact source bytes before the Linux source-support aliases load.
The API image smoke now resolves the required templates and performs actual
HTTP401/200 requests, rather than relying on route.path inventory alone. It also
checks schema38, agent0.2.5 and direct-profile schema/validation. The installed
four-wheel release check includes16 critical modules and verifies their bytes.
Exact evidence and hashes are in vpn-route-security-evidence.json.

No database schema, agent version, frontend or VPN wire protocol changed in this
follow-up. The previous actual Platform/native transport/WG packet evidence stays
separate; these API tests do not claim new physical node coverage. The runtime
container here is a test image with pytest added, not a production rollout image.
The original Platform candidate and later direct-profile commit remain ancestors
of this isolated branch. Public repository publication still awaits the user's
pending visibility choice; there was no push, visibility change or live API patch.
