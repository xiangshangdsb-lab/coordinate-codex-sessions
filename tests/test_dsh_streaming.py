"""DSH output stays streaming even when its caller consumes slowly."""
from pathlib import Path
import sys
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from dsh_headless import DSHTimeout, stdout_lines


class OutputStream:
    def __init__(self, count):
        self.count = count
        self.exhausted = threading.Event()
        self.closed = threading.Event()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.closed.set()

    def __iter__(self):
        for index in range(self.count):
            yield f"event {index}\n".encode()
        self.exhausted.set()


class StreamingOutputTests(unittest.TestCase):
    def test_slow_consumer_does_not_buffer_the_entire_output(self):
        stream = OutputStream(4096)
        finished = threading.Event()
        messages = stdout_lines(stream, time.monotonic() + 10, finished)
        try:
            first = next(messages)
            self.assertEqual(first, b"event 0\n")
            self.assertFalse(stream.exhausted.wait(0.25),
                             "the producer consumed all output while the caller was paused")
            self.assertEqual([first, *messages],
                             [f"event {index}\n".encode() for index in range(4096)])
            self.assertTrue(stream.closed.wait(1))
        finally:
            finished.set()
            messages.close()

    def test_closing_a_paused_consumer_releases_the_reader(self):
        stream = OutputStream(4096)
        messages = stdout_lines(stream, time.monotonic() + 10, threading.Event())
        self.assertEqual(next(messages), b"event 0\n")
        messages.close()
        self.assertTrue(stream.closed.wait(1), "reader remained blocked after consumer closed")
        self.assertFalse(stream.exhausted.is_set())

    def test_deadline_releases_a_reader_with_output_still_pending(self):
        stream = OutputStream(4096)
        deadline = time.monotonic() + 10
        messages = stdout_lines(stream, deadline, threading.Event())
        self.assertEqual(next(messages), b"event 0\n")
        with patch("dsh_headless.time.monotonic", return_value=deadline + 1):
            with self.assertRaisesRegex(DSHTimeout, "reading its output"):
                next(messages)
        self.assertTrue(stream.closed.wait(1), "reader remained blocked after deadline")

    def test_reader_error_follows_all_preceding_output(self):
        class BrokenStream(OutputStream):
            def __iter__(self):
                yield from super().__iter__()
                raise OSError("output pipe failed")

        stream = BrokenStream(256)
        received = []
        with self.assertRaisesRegex(OSError, "output pipe failed"):
            for line in stdout_lines(stream, time.monotonic() + 10, threading.Event()):
                received.append(line)
        self.assertEqual(received, [f"event {index}\n".encode() for index in range(256)])
        self.assertTrue(stream.closed.wait(1))


if __name__ == "__main__":
    unittest.main()
