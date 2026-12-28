from pathlib import Path
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import build_release
import publish_releases


class DesktopReleaseTests(unittest.TestCase):
    def run_cli(self, *args):
        checked = []

        def packages():
            for tag, name in ((build_release.V1, "codex-team"), (build_release.V2, "dsh-codex-task")):
                path = ROOT / "dist" / tag / (name + ".zip")
                item = (tag, path, name, "notes", "a" * 64)
                checked.append(item)
                yield item

        with patch.object(sys, "argv", ["publish_releases.py", *args]), \
                patch.object(publish_releases, "packages", packages), \
                patch.object(publish_releases, "publish_all") as publish, patch("builtins.print"):
            publish_releases.main()
        return checked, publish

    def test_default_checks_both_without_publishing(self):
        checked, publish = self.run_cli()
        self.assertEqual([item[0] for item in checked], [build_release.V1, build_release.V2])
        publish.assert_not_called()

    def test_publish_only_current_v1(self):
        checked, publish = self.run_cli("--publish")
        publish.assert_called_once()
        self.assertEqual(list(publish.call_args.args[0]), [checked[0]])
