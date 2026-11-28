import unittest

from pydantic import ValidationError
from platform_backend.modules.network.egress_topology import InternetTopology, compile_topology


class TopologyTests(unittest.TestCase):
    def setUp(self):
        self.hosts = {
            "app": {"type": "app", "region": "RU"},
            "unused": {"type": "app", "region": "RU"},
            "ru": {"type": "vpn", "region": "RU", "vpn.proxy": "true", "vpn.ingress": "true"},
            "ru2": {"type": "app", "region": "RU", "vpn.proxy": "true"},
            "de": {"type": "vpn", "region": "DE", "vpn.exit": "true"},
            "nl": {"type": "vpn", "region": "NL", "vpn.exit": "true"},
        }

    def compile(self, **overrides):
        config = {"pools": [{"id": "main", "exits": ["de", "nl"]}, {"id": "shared", "exits": ["de"]}],
                  "gateways": [{"vpsId": "ru", "roles": ["proxy", "ingress"], "poolId": "main"},
                               {"vpsId": "ru2", "roles": ["proxy"], "poolId": "shared"}],
                  "clients": [{"sourceVpsId": "app", "proxyVpsIds": ["ru", "ru2"]}]}
        config.update(overrides)
        return compile_topology(InternetTopology.model_validate(config), self.hosts)

    def test_only_declared_gateway_exit_links_are_created(self):
        compiled = self.compile()
        self.assertEqual({(x.source_vps_id, x.exit_vps_id) for x in compiled.links},
                         {("ru", "de"), ("ru", "nl"), ("ru2", "de")})
        self.assertEqual(compiled.client_proxy_access, (("app", "ru"), ("app", "ru2")))
        self.assertNotIn("unused", str(compiled))

    def test_combined_roles_share_assignment_without_duplicate_tunnel(self):
        link = self.compile().links[0]
        self.assertEqual(link.consumers, frozenset({"proxy", "ingress"}))

    def test_role_labels_do_not_create_access_on_their_own(self):
        result = self.compile(gateways=[], clients=[])
        self.assertEqual(result.links, ())
        self.assertEqual(result.client_proxy_access, ())

    def test_empty_pool_never_expands_to_all_exits(self):
        result = self.compile(pools=[{"id": "main", "exits": []}, {"id": "shared", "exits": []}])
        self.assertEqual(result.links, ())

    def test_arbitrary_host_cannot_be_used_as_proxy(self):
        with self.assertRaises(ValueError):
            self.compile(clients=[{"sourceVpsId": "app", "proxyVpsIds": ["unused"]}])

    def test_bulk_ru_label_would_reject_foreign_exit(self):
        self.hosts["de"]["region"] = "RU"
        with self.assertRaises(ValueError):
            self.compile()

    def test_unknown_vps_and_missing_role_are_rejected(self):
        with self.assertRaises(ValueError):
            self.compile(clients=[{"sourceVpsId": "unknown", "proxyVpsIds": []}])
        self.hosts["ru"].pop("vpn.ingress")
        with self.assertRaises(ValueError):
            self.compile()

    def test_duplicate_memberships_are_invalid(self):
        with self.assertRaises(ValidationError):
            self.compile(pools=[{"id": "main", "exits": ["de", "de"]}])
