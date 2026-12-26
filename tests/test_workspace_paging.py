"""Bound text-page allocations while validating the whole current file."""

from hashlib import sha256
import json
import os
from pathlib import Path
import sys
import tempfile
import tracemalloc
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from peer_files import handle


class WorkspaceTextPages(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def read(self, **arguments):
        return json.loads(handle("workspace_read", {"path": "notes.txt", **arguments}, self.root))

    def test_small_page_does_not_allocate_a_complete_wide_unicode_copy(self):
        (self.root / "notes.txt").write_bytes(b"a" * (8 * 1024 * 1024 - 4) + "🙂".encode())
        tracemalloc.start()
        try:
            result = self.read(limit=80)
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        self.assertEqual(result["text"], "a" * 80)
        self.assertEqual(result["next_offset"], 80)
        # The verified 8 MiB byte buffer remains live. Leave ample room for
        # bounded decode buffers and the returned page, but not a full wide copy.
        self.assertLess(peak, 16 * 1024 * 1024)

    def test_character_pages_cross_encoding_boundaries_without_losing_bom_or_surrogates(self):
        for encoding, prefix, tail, expected in (
            ("utf-8", 65534, "茶🙂be", "a茶🙂b"),
            ("utf-8-sig", 65531, "茶🙂be", "a茶🙂b"),
            ("utf-16", 32766, "🙂茶be", "a🙂茶b"),
            ("utf-16-be", 32766, "🙂茶be", "a🙂茶b"),
        ):
            with self.subTest(encoding=encoding):
                data = ("a" * prefix + tail).encode(encoding)
                if encoding == "utf-16-be":
                    data = b"\xfe\xff" + data
                (self.root / "notes.txt").write_bytes(data)
                result = self.read(offset=prefix - 1, limit=4)
                self.assertEqual(result["text"], expected)
                self.assertEqual(result["next_offset"], prefix + 3)
                self.assertEqual(result["sha256"], sha256(data).hexdigest())
                final = self.read(offset=result["next_offset"], limit=4)
                self.assertEqual(final["text"], "e")
                self.assertIsNone(final["next_offset"])

    def test_unseen_invalid_or_binary_tail_is_rejected_even_for_a_one_character_page(self):
        for data, reason in (
            (b"a" * 65536 + b"\xff", "encoding"),
            (b"a" * 65536 + b"\xe2\x82", "encoding"),
            (b"a" * 65536 + b"\0", "binary"),
            (("a" * 32768 + "\0").encode("utf-16"), "binary"),
            (("a" * 32768).encode("utf-16") + b"\x00", "encoding"),
            (b"a\0" + b"a" * 65536 + b"\xff", "encoding"),
        ):
            with self.subTest(reason=reason, tail=data[-4:]):
                (self.root / "notes.txt").write_bytes(data)
                with self.assertRaisesRegex(ValueError, reason):
                    self.read(limit=1)

    def test_empty_bom_only_and_out_of_range_pages_keep_digest_and_eof_semantics(self):
        for data in (b"", b"\xef\xbb\xbf", b"\xff\xfe", b"\xfe\xff", "茶🙂".encode()):
            for offset in (20, 1000000):
                with self.subTest(data=data, offset=offset):
                    (self.root / "notes.txt").write_bytes(data)
                    result = self.read(offset=offset, limit=1)
                    self.assertEqual(result["text"], "")
                    self.assertIsNone(result["next_offset"])
                    self.assertEqual(result["sha256"], sha256(data).hexdigest())

    def test_each_page_hashes_the_current_tail_even_when_size_and_mtime_are_unchanged(self):
        path = self.root / "notes.txt"
        old = b"a" * 65536 + b"old"
        new = b"a" * 65536 + b"new"
        path.write_bytes(old)
        info = path.stat()
        first = self.read(limit=1)
        path.write_bytes(new)
        os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))
        second = self.read(limit=1)
        self.assertEqual(first["text"], second["text"])
        self.assertEqual(first["sha256"], sha256(old).hexdigest())
        self.assertEqual(second["sha256"], sha256(new).hexdigest())
        final = self.read(offset=65536, limit=3)
        self.assertEqual(final["text"], "new")
        self.assertIsNone(final["next_offset"])


if __name__ == "__main__":
    unittest.main()
