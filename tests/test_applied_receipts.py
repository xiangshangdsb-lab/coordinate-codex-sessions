"""Applied verified replies retain their authenticated bytes after validation and a replay."""
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from test_dispatch_persistence import Host, Peer, run
import auto_run


class PreservedReceipts(unittest.TestCase):
    def test_single_review_damage_is_checked(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp).resolve()
            self.assertEqual(run(path, Peer(path))["status"], "completed")
            with auto_run.transaction(path / "board.sqlite3") as conn:
                conn.execute("UPDATE dispatches SET output=replace(output,'reasoned','unverified') WHERE stage='review'")
            with self.assertRaises(auto_run.AutoRunError):
                run(path, Peer(path))

    def test_submit_cannot_invalidate_an_ack_before_applying_its_result(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp).resolve()
            with patch.object(auto_run.Run, "ensure_peers", side_effect=InterruptedError):
                with self.assertRaises(InterruptedError):
                    run(path, Peer(path), pair=True)
            with auto_run.transaction(path / "board.sqlite3") as conn:
                conn.execute("CREATE TRIGGER reaction AFTER INSERT ON events WHEN NEW.kind='submit' "
                             "BEGIN UPDATE dispatch_delivery SET answer_sha256=zeroblob(32) WHERE dispatch_id=1; END")
            peer = Peer(path)
            with self.assertRaises(auto_run.AutoRunError):
                run(path, peer, pair=True)
            self.assertEqual(len(peer.prompts), 2)

    def test_skipped_or_rewritten_application_preserves_original_buffers(self):
        for timing, statement in (
                ("BEFORE", "SELECT RAISE(IGNORE)"),
                ("AFTER", "UPDATE dispatches SET output=replace(output,'one','bad'),reply_format=NULL WHERE id=1")):
            with self.subTest(timing=timing), TemporaryDirectory() as tmp:
                path = Path(tmp).resolve()
                with patch.object(auto_run.Run, "ensure_peers", side_effect=InterruptedError):
                    with self.assertRaises(InterruptedError):
                        run(path, Peer(path), pair=True)
                with auto_run.transaction(path / "board.sqlite3") as conn:
                    conn.execute(f"CREATE TRIGGER reaction {timing} UPDATE OF state ON dispatches "
                                 f"WHEN NEW.state='applied' AND NEW.id=1 BEGIN {statement}; END")
                original = Peer(path)
                with self.assertRaises(auto_run.AutoRunError):
                    run(path, original, pair=True)
                self.assertEqual(len(original.prompts), 2)
                with auto_run.transaction(path / "board.sqlite3") as conn:
                    self.assertEqual(conn.execute("SELECT count(*) FROM dispatches WHERE state='buffered'").fetchone()[0], 2)
                    conn.execute("DROP TRIGGER reaction")
                resumed = Peer(path)
                self.assertEqual(run(path, resumed, pair=True)["status"], "completed")
                self.assertEqual(len(resumed.prompts), 2)
                self.assertTrue(all("submission" in p["context"] for p in resumed.prompts))

    def test_restart_checks_retained_bytes_before_reuse_or_new_dispatch(self):
        for sql in (
                "UPDATE dispatches SET output=replace(output, 'one', 'two') WHERE id=1",
                "UPDATE dispatch_delivery SET answer_sha256=NULL WHERE dispatch_id=1",
                "UPDATE dispatch_delivery SET thread_id='another' WHERE dispatch_id=1"):
            with self.subTest(sql=sql), TemporaryDirectory() as tmp:
                path = Path(tmp).resolve()
                first = run(path, Peer(path), pair=True)
                self.assertEqual(first["status"], "completed")
                with auto_run.transaction(path / "board.sqlite3") as conn:
                    conn.execute(sql)
                resumed = Peer(path)
                with self.assertRaises(auto_run.AutoRunError):
                    run(path, resumed, pair=True)
                self.assertFalse(resumed.prompts)

    def test_applied_replies_keep_the_exact_authenticated_json(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp).resolve()
            first, second = Peer(path), Peer(path)
            initial = run(path, first, pair=True)
            replay = run(path, second, pair=True)
            self.assertEqual(initial["status"], "completed")
            self.assertEqual(initial["routes"], replay["routes"])
            self.assertEqual(len(first.prompts), 4)
            self.assertFalse(second.prompts)
            with auto_run.transaction(path / "board.sqlite3", write=False) as conn:
                rows = conn.execute(
                    "SELECT state, proof, output, answer_sha256 FROM dispatches "
                    "JOIN dispatch_delivery ON dispatch_id=id ORDER BY id"
                ).fetchall()
                self.assertEqual(len(rows), 4)
                for state, proof, output, answer_sha in rows:
                    self.assertEqual((state, proof), ("applied", "V"))
                    self.assertIsInstance(json.loads(output), dict)
                    self.assertEqual(sha256(output.encode()).digest(), answer_sha)
                self.assertEqual(conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
                self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_ambiguous_or_padded_json_falls_back_to_normalization(self):
        send = Host.run_turns

        def unusual(host, prompts, **options):
            replies = send(host, prompts, **options)
            for thread, text in replies.items():
                if '"findings"' in text:
                    # Duplicate nested keys can be escaped differently in JSON.
                    text = text.replace('{"reference"', '{"r\\u0065ference":"ignored","reference"')
                else:
                    text += " " * 5000
                replies[thread] = text
            return replies

        with TemporaryDirectory() as tmp, patch.object(Host, "run_turns", unusual):
            path = Path(tmp).resolve()
            peer = Peer(path)
            result = run(path, peer, pair=True)
            self.assertEqual(result["status"], "completed")
            self.assertEqual(len(peer.prompts), 4)
            with auto_run.transaction(path / "board.sqlite3", write=False) as conn:
                rows = conn.execute("SELECT output FROM dispatches WHERE state='applied'").fetchall()
                self.assertEqual(len(rows), 4)
                for output, in rows:
                    self.assertEqual(output, auto_run.encode(json.loads(output)))

    def test_prior_boards_keep_normalizing_without_a_migration(self):
        schema = auto_run.ENGINE_SCHEMA.replace("reply_format TEXT CHECK (reply_format='R'), ", "")
        with TemporaryDirectory() as tmp:
            path = Path(tmp).resolve()
            with patch.object(auto_run, "ENGINE_SCHEMA", schema):
                with patch.object(auto_run.Run, "ensure_peers", side_effect=InterruptedError):
                    with self.assertRaises(InterruptedError):
                        run(path, Peer(path), pair=True)
            result = run(path, Peer(path), pair=True)
            self.assertEqual(result["status"], "completed")
            with auto_run.transaction(path / "board.sqlite3", write=False) as conn:
                self.assertNotIn("reply_format", {r["name"] for r in conn.execute("PRAGMA table_info(dispatches)")})
                rows = conn.execute("SELECT output FROM dispatches WHERE state='applied'").fetchall()
                self.assertEqual(len(rows), 4)
                for output, in rows:
                    self.assertEqual(output, auto_run.encode(json.loads(output)))

    def test_submit_cannot_replace_the_validated_answer_before_application(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp).resolve()
            with patch.object(auto_run.Run, "ensure_peers", side_effect=InterruptedError):
                with self.assertRaises(InterruptedError):
                    run(path, Peer(path), pair=True)
            db = path / "board.sqlite3"
            with auto_run.transaction(db) as conn:
                conn.execute("CREATE TRIGGER change_reply AFTER INSERT ON events WHEN NEW.kind='submit' "
                             "BEGIN UPDATE dispatches SET output='{}' WHERE task_id=NEW.task_id "
                             "AND state='buffered'; END")
            result = run(path, Peer(path), pair=True)
            self.assertEqual(result["status"], "completed")
            with auto_run.transaction(db, write=False) as conn:
                rows = conn.execute("SELECT output, answer_sha256 FROM dispatches "
                                    "JOIN dispatch_delivery ON dispatch_id=id").fetchall()
                self.assertEqual(len(rows), 4)
                for output, answer_sha in rows:
                    self.assertEqual(sha256(output.encode()).digest(), answer_sha)
