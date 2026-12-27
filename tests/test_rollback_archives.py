"""Exercise the risky rollback paths with real ZIPs on both repository CI hosts."""
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
from check_downgrade import held, invoke
from check_upgrade import EDITIONS, release


class ArchiveRollback(unittest.TestCase):
    def test_pre_receipt_replay_and_interrupted_binding_recovery(self):
        with TemporaryDirectory(prefix="rollback-") as tmp:
            root = Path(tmp).resolve()
            for name, prior, current in EDITIONS:
                with self.subTest(edition=name):
                    def extract(tag):
                        return release(ROOT / "dist" / tag / (name + ".zip"), root / tag, tag == current)[0]

                    new = extract(current)
                    old = extract(prior)
                    # Only the pre-guard release writes ambiguous empty ACKs.
                    # A newer immediate predecessor must not replace this fixture.
                    empty_writer = extract("v1.6.20" if name == "codex-team" else "v2.2.30")
                    legacy = extract("v1.6.15" if name == "codex-team" else "v2.2.25")
                    previous = extract("v1.6.19" if name == "codex-team" else "v2.2.29")

                    lost = root / (name + "-lost")
                    lost.mkdir()
                    invoke(new, lost, "ambiguous")
                    invoke(legacy, lost, "replay")

                    empty = root / (name + "-empty")
                    empty.mkdir()
                    invoke(new, empty, "ready")
                    invoke(empty_writer, empty, "legacy-empty")
                    invoke(new, empty, "ambiguous-history")

                    dispute = root / (name + "-dispute")
                    dispute.mkdir()
                    invoke(old, dispute, "lost")
                    invoke(new, dispute, "wrong")
                    before, _ = held(dispute)
                    invoke(new, dispute, "crash-verify")
                    after, receipt = held(dispute)
                    self.assertEqual(after, before)
                    self.assertEqual(receipt, ("expected-" + before[3], "started"))
                    invoke(previous, dispute, "wrong")
                    invoke(empty_writer, dispute, "wrong")
                    invoke(new, dispute, "match")
                    invoke(empty_writer, dispute, "clean")
                    invoke(old, dispute, "clean")
