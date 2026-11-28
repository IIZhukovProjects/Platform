from dataclasses import replace
import unittest

from platform_backend.modules.network.egress_routing import (
    Exit, ExitState, Proxy, RoutePolicy, RouteSession, RouteUnavailable, select_route,
)


class EgressRoutingTests(unittest.TestCase):
    def setUp(self):
        self.policy = RoutePolicy("binding-a", frozenset({"de", "nl"}),
                                  frozenset({"ru-1", "ru-2"}))
        self.exits = (Exit("de", score=10), Exit("nl", score=0))
        self.proxies = (Proxy("ru-1", frozenset({"de", "nl"})),
                        Proxy("ru-2", frozenset({"de", "nl"})))
        self.session = RouteSession("s", "binding-a", "de", "ru-1", 100)

    def choose(self, **kw):
        return select_route(kw.pop("policy", self.policy), kw.pop("exits", self.exits),
                            kw.pop("proxies", self.proxies), now=10,
                            session=kw.pop("session", self.session), **kw)

    def test_proxy_failure_preserves_foreign_exit_despite_cheaper_alternative(self):
        result = self.choose(exclude_proxy_id="ru-1")
        self.assertEqual((result.exit_id, result.proxy_id, result.reason),
                         ("de", "ru-2", "proxy-replaced"))

    def test_sticky_route_ignores_score_improvement(self):
        self.assertEqual(self.choose().reason, "sticky")

    def test_path_loss_does_not_silently_change_exit(self):
        with self.assertRaises(RouteUnavailable):
            self.choose(proxies=(Proxy("ru-2", frozenset({"nl"})),))

    def test_path_loss_can_use_explicit_fallback_policy(self):
        result = self.choose(policy=replace(self.policy, allow_exit_change_on_path_loss=True),
                             proxies=(Proxy("ru-2", frozenset({"nl"})),))
        self.assertEqual((result.exit_id, result.reason), ("nl", "path-lost-policy-fallback"))

    def test_known_exit_failure_allows_failover(self):
        result = self.choose(exits=(Exit("de", ExitState.DOWN), Exit("nl")))
        self.assertEqual((result.exit_id, result.reason), ("nl", "exit-unavailable"))

    def test_pool_narrowing_overrides_stickiness(self):
        result = self.choose(policy=replace(self.policy, permitted_exits=frozenset({"nl"})))
        self.assertEqual(result.reason, "exit-permission-removed")
        self.assertEqual(result.exit_id, "nl")

    def test_empty_pool_blocks_even_when_current_exit_healthy(self):
        with self.assertRaises(RouteUnavailable):
            self.choose(policy=replace(self.policy, permitted_exits=frozenset()))

    def test_unassigned_proxy_cannot_be_selected(self):
        with self.assertRaises(RouteUnavailable):
            self.choose(policy=replace(self.policy, permitted_proxies=frozenset({"ru-1"})),
                        exclude_proxy_id="ru-1")

    def test_foreign_binding_session_rejected_even_if_expired(self):
        with self.assertRaises(RouteUnavailable):
            self.choose(session=replace(self.session, binding_id="other", valid_until=0))

    def test_drain_keeps_session_but_does_not_assign_new_session(self):
        exits = (Exit("de", ExitState.DRAINING), Exit("nl"))
        self.assertEqual(self.choose(exits=exits).exit_id, "de")
        self.assertEqual(self.choose(exits=exits, session=None).exit_id, "nl")

    def test_expiry_causes_new_assignment_without_mutating_grant(self):
        session = replace(self.session, valid_until=10)
        self.assertEqual(self.choose(session=session).reason, "session-expired")
        self.assertEqual(session.valid_until, 10)

    def test_rotation_requires_permission_and_different_exit(self):
        with self.assertRaises(RouteUnavailable):
            self.choose(force_rotate=True)
        result = self.choose(policy=replace(self.policy, allow_rotation=True), force_rotate=True)
        self.assertEqual((result.exit_id, result.reason), ("nl", "explicit-rotation"))

    def test_same_exit_can_be_reached_through_overlapping_proxy_pools(self):
        result = self.choose(proxies=(Proxy("ru-1", frozenset({"nl"})),
                                     Proxy("ru-2", frozenset({"de"}))))
        self.assertEqual((result.exit_id, result.proxy_id), ("de", "ru-2"))

    def test_no_healthy_path_never_returns_direct(self):
        with self.assertRaises(RouteUnavailable):
            self.choose(proxies=())
