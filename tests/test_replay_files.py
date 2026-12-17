"""The history guard must be private, temporary and process scoped."""

import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from uuid import uuid4

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

from desktop_replay import replay_cache
from test_cleanup import _private_mkdir


class ReplayFileTests(unittest.TestCase):
    def test_process_exit_releases_guard_without_granting_new_authority(self):
        with TemporaryDirectory() as folder:
            home = Path(folder).resolve()
            uid = str(uuid4())
            script = """
from pathlib import Path
import os, sys
sys.path.insert(0, sys.argv[1])
from desktop_replay import replay_cache
from test_cleanup import _private_mkdir
with replay_cache(Path(sys.argv[2]), [11, 12], "d" * 64, "44/55", _private_mkdir) as record:
    os._exit(73)
"""
            child = subprocess.run([sys.executable, "-B", "-c", script, str(SCRIPTS), str(home)],
                                   cwd=home, stdin=subprocess.DEVNULL, timeout=25,
                                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            self.assertEqual(child.returncode, 73)
            with replay_cache(home, [11, 12], "d" * 64, "44/55", _private_mkdir) as cache:
                self.assertFalse(cache.matches("descriptions", uid, "not approved"))

    def test_writer_contention_never_replaces_another_batches_record(self):
        with TemporaryDirectory() as folder:
            home = Path(folder).resolve()
            args = home, [11, 12], "d" * 64, "44/55", _private_mkdir
            item = ("descriptions", str(uuid4()), "private")
            with replay_cache(*args) as cache:
                cache.remember([item])
                with self.assertRaises((OSError, ValueError)):
                    with replay_cache(*args):
                        self.fail("second writer admitted")
                self.assertTrue(cache.matches(*item))
            with replay_cache(*args) as cache:
                self.assertTrue(cache.matches(*item))

    def test_home_account_process_and_database_identity_are_all_bound(self):
        with TemporaryDirectory() as folder:
            home = Path(folder).resolve()
            args = home, [11, 12], "d" * 64, "44/55", _private_mkdir
            item = ("descriptions", str(uuid4()), "private")
            with replay_cache(*args) as cache:
                cache.remember([item])
            for field, other in [(1, [11, 99]), (2, "e" * 64), (3, "44/56"), (3, "45/55")]:
                values = list(args)
                values[field] = other
                with replay_cache(*values) as cache:
                    self.assertFalse(cache.matches(*item))
            with replay_cache(*args) as cache:
                self.assertTrue(cache.matches(*item))
                self.assertFalse(cache.matches(item[0], item[1], "new text"))
                self.assertFalse(cache.matches("migrated_pins", item[1], None))
