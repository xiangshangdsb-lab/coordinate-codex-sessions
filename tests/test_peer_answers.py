from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from peer_rpc import MissingPeerAnswers, PeerRPC, PeerRPCError


class PeerAnswers(unittest.TestCase):
    @staticmethod
    def completed(text):
        return {
            "status": "completed",
            "items": [{"type": "agentMessage", "phase": "final_answer", "text": text}],
        }

    def run_batch(self, **turns):
        rpc = PeerRPC(Path.cwd(), codex=sys.executable)
        rpc.roots.update(turns)
        for request_id, (thread_id, turn) in enumerate(turns.items(), 1):
            turn_id = f"turn-{request_id}"
            rpc.finished_turns[thread_id, turn_id] = {"id": turn_id, **turn}
            rpc.messages.put({"id": request_id, "result": {"turn": {"id": turn_id}}})
        with patch.object(rpc, "_send"):
            return rpc.run_turns(dict.fromkeys(turns, "Inspect transport"), timeout=5)

    def test_empty_final_preserves_valid_sibling(self):
        for empty_text in ("", " \n"):
            with self.subTest(empty_text=empty_text):
                with self.assertRaises(MissingPeerAnswers) as caught:
                    self.run_batch(empty=self.completed(empty_text), valid=self.completed("reviewed"))
                self.assertIsInstance(caught.exception, PeerRPCError)
                self.assertEqual(caught.exception.replies, {"valid": "reviewed"})
                self.assertEqual(str(caught.exception), "Peer turns failed: empty produced no final answer")

    def test_failed_or_interrupted_turn_raises_ordinary_error_with_empty_sibling(self):
        for status, error, diagnostic in (
            ("failed", {"code": -32001}, "Codex RPC error -32001"),
            ("interrupted", None, "Codex reported a failure"),
        ):
            with self.subTest(status=status):
                unsuccessful = {**self.completed("partial output"), "status": status, "error": error}
                with self.assertRaises(PeerRPCError) as caught:
                    self.run_batch(empty=self.completed(""), unsuccessful=unsuccessful)
                self.assertIs(type(caught.exception), PeerRPCError)
                self.assertIn(f"unsuccessful {diagnostic}", str(caught.exception))

    def test_all_success_returns_original_final_texts(self):
        first, second = "  first answer\n", "second answer"
        replies = self.run_batch(first=self.completed(first), second=self.completed(second))
        self.assertEqual(replies, {"first": first, "second": second})


if __name__ == "__main__":
    unittest.main()
