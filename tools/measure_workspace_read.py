"""Measure traced Python allocations for a small page of an 8 MiB text file.

Use this same script with --root pointing at either checkout. The fixture is
created before tracing. This measures allocations during one workspace_read,
not process RSS, model tokens, disk-read volume or total task runtime.
"""
import argparse
from hashlib import sha256
import json
from pathlib import Path
import sys
import tempfile
import tracemalloc


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path.cwd(), help="Source checkout to measure")
    args = parser.parse_args()
    root = args.root.resolve()
    if not (root / "scripts" / "peer_files.py").is_file():
        parser.error("--root must contain scripts/peer_files.py")
    sys.path.insert(0, str(root / "scripts"))
    from peer_files import handle

    size = 8 * 1024 * 1024
    fixtures = (
        ("ascii", b"a" * size),
        ("ascii_with_emoji", b"a" * (size - 4) + "🙂".encode("utf-8")),
        ("utf16_le", b"\xff\xfe" + b"a\0" * ((size - 2) // 2)),
    )
    print("fixture,file_bytes,page_characters,peak_python_bytes")
    with tempfile.TemporaryDirectory() as folder:
        workspace = Path(folder)
        for name, data in fixtures:
            (workspace / "notes.txt").write_bytes(data)
            expected = {"path": "notes.txt", "offset": 0, "text": "a" * 80,
                        "sha256": sha256(data).hexdigest(), "next_offset": 80}
            tracemalloc.start()
            try:
                output = handle("workspace_read", {"path": "notes.txt", "limit": 80}, workspace)
                _, peak = tracemalloc.get_traced_memory()
            finally:
                tracemalloc.stop()
            if json.loads(output) != expected:
                raise RuntimeError("The measured reader returned a different page or digest")
            print(name, len(data), 80, peak, sep=",", flush=True)


if __name__ == "__main__":
    main()
