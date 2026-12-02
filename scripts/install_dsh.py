"""Install the DSH skill and its workspace-bound native tool using only the Python standard library."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import tempfile


ROOT = Path(__file__).resolve().parents[1]
NAME = "coordinate-codex-sessions"
BEGIN = "# BEGIN coordinate-codex-sessions native tool"
END = "# END coordinate-codex-sessions native tool"
MANIFEST = ".dsh-install.json"


def atomic_write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        tmp = Path(stream.name)
        try:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        except BaseException:
            stream.close()
            tmp.unlink()
            raise
    try:
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()


def overlay(skill):
    plugin = json.dumps(str(skill / "integrations" / "dsh" / "index.cjs"), ensure_ascii=False)
    python = json.dumps(sys.executable, ensure_ascii=False)
    return ("- insert:\n"
            "    - id: tool-coordinate-codex-sessions\n"
            f"      name: {plugin}\n"
            "      config:\n"
            f"        python: {python}\n")


def merge_profile(data, addition):
    """Replace only our delimited top-level additive Cordis patch, retaining user bytes elsewhere."""
    bom = b"\xef\xbb\xbf" if data.startswith(b"\xef\xbb\xbf") else b""
    original = data[len(bom):].decode("utf-8")
    newline = "\r\n" if "\r\n" in original else "\n"
    def block():
        return (BEGIN + "\n" + addition + END + "\n").replace("\n", newline)
    if original.count(BEGIN) != original.count(END) or original.count(BEGIN) > 1:
        raise ValueError("Unbalanced DSH profile markers. Restore the existing profile before installing.")
    if BEGIN in original:
        pattern = rf"(?ms)^{re.escape(BEGIN)}\r?\n.*?^{re.escape(END)}(?:\r?\n|$)"
        patched, count = re.subn(pattern, lambda _: block(), original)
        if count != 1:
            raise ValueError("Could not identify the existing managed DSH profile block.")
    else:
        if re.search(r"(?m)^\s*-\s+id:\s*tool-coordinate-codex-sessions\s*$", original):
            raise ValueError("The DSH profile already defines this tool outside the managed block.")
        lines = original.splitlines(keepends=True)
        content = [i for i, line in enumerate(lines) if line.strip() and not line.lstrip().startswith("#")
                   and line.strip() not in ("---", "...")]
        if len(content) == 1 and lines[content[0]].strip() == "[]":
            lines.pop(content[0])
        elif content and not lines[content[0]].startswith("- "):
            raise ValueError("Expected a block-style Cordis patch list. Use --headless-only for this custom profile.")
        end = next((i for i, line in enumerate(lines) if line.strip() == "..."), len(lines))
        prefix = "".join(lines[:end])
        if prefix and not prefix.endswith(("\n", "\r")):
            prefix += newline
        patched = prefix + block() + "".join(lines[end:])
    return bom + patched.encode("utf-8")


def install(home, headless_only=False):
    home = Path(home).expanduser().resolve()
    skill = home / "skills" / NAME
    if skill.resolve() == ROOT:
        raise ValueError("Run the installer from the source checkout or unpacked release outside the DSH skills directory.")
    manifest = skill / MANIFEST
    prior = json.loads(manifest.read_text(encoding="utf-8")) if manifest.exists() else {}
    if skill.exists() and any(skill.iterdir()) and not manifest.exists():
        raise ValueError(f"Existing unmanaged DSH skill at {skill}. Move it to a backup before installing.")
    generated = overlay(skill)
    files = {"SKILL.md": (ROOT / "references/dsh-skill.md").read_bytes(),
             "integrations/dsh/native.yml": generated.encode("utf-8")}
    for subdir, glob in (("scripts", "*.py"), ("references", "*.md"),
                         ("references", "*.yml"), ("integrations/dsh", "*.cjs")):
        for source in sorted((ROOT / subdir).glob(glob)):
            files[source.relative_to(ROOT).as_posix()] = source.read_bytes()
    for required in ("scripts/dsh_bridge.py", "scripts/dsh_work.py", "integrations/dsh/index.cjs"):
        if required not in files:
            raise ValueError(f"Skill source is incomplete: {required} is missing.")
    hashes = {rel: hashlib.sha256(data).hexdigest() for rel, data in files.items()}
    for rel, data in files.items():
        dest = skill / rel
        if dest.exists() and dest.read_bytes() != data:
            if hashlib.sha256(dest.read_bytes()).hexdigest() != prior.get(rel):
                raise ValueError(f"Locally edited DSH skill file: {dest}. Preserve it before updating.")
    profile = home / "profiles" / "desktop" / "cordis.patch.yml"
    original = profile.read_bytes() if profile.is_file() else b""
    updated = original if headless_only else merge_profile(original, generated)
    for rel, data in files.items():
        dest = skill / rel
        if not dest.is_file() or dest.read_bytes() != data:
            atomic_write(dest, data)
    atomic_write(manifest, json.dumps(hashes, indent=2).encode("utf-8"))
    if updated != original:
        if (profile.read_bytes() if profile.is_file() else b"") != original:
            raise ValueError("DSH Desktop profile changed during installation. Re-run the installer.")
        atomic_write(profile, updated)
    return {"skill": str(skill), "native_overlay": str(skill / "integrations/dsh/native.yml"),
            "desktop_profile": str(profile) if not headless_only else None}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dsh-home", type=Path, default=os.environ.get("DSH_HOME") or Path.home() / ".dsh")
    parser.add_argument("--headless-only", action="store_true", help="Install only the skill and per-process overlay")
    args = parser.parse_args()
    try:
        print(json.dumps(install(args.dsh_home, args.headless_only), ensure_ascii=False))
    except (OSError, ValueError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
