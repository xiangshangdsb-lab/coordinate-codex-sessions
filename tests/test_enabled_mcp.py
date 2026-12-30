from copy import deepcopy
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))


class EnabledMCP(unittest.TestCase):
    def test_visible_tools_follow_server_policy(self):
        from peer_readiness import expected_servers

        config = {"mcp_servers": {
            "comfy-cloud": {"enabled": True, "enabled_tools": ["get_server_info", "write", "unseen"],
                            "disabled_tools": ["write"]},
            "local": {"disabled_tools": ["delete"]},
            "off": {"enabled": False},
            "empty": {"enabled_tools": []},
            "hidden": {"enabled": True, "enabled_tools": ["read"]},
        }}
        observed = {"comfy_cloud": ["get_server_info", "write", "extra"],
                    "local": ["read", "delete"], "off": ["read"], "empty": ["read"],
                    "unrelated": ["read", "unseen"]}
        original = deepcopy(config)
        self.assertEqual(expected_servers(config, observed),
                         {"comfy-cloud": {"get_server_info"}, "local": {"read"}})
        self.assertEqual(config, original)

    def test_other_namespaces_cannot_supply_missing_evidence(self):
        from peer_readiness import expected_servers

        config = {"mcp_servers": {"alpha": {"enabled_tools": ["read"]}}}
        self.assertEqual(expected_servers(config, {"alpha": ["write"], "beta": ["read"]}), {})
        self.assertEqual(expected_servers(config, {}), {})

    def test_ambiguous_namespace_is_rejected(self):
        from peer_readiness import expected_servers
        from peer_rpc import PeerRPCError

        config = {"mcp_servers": {"comfy-cloud": {}, "comfy_cloud": {}}}
        original = deepcopy(config)
        with self.assertRaises((PeerRPCError, ValueError)):
            expected_servers(config, {"comfy_cloud": ["get_server_info"]})
        self.assertEqual(config, original)
