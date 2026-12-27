"""Install the DSH skill and its workspace-bound native tool using only the Python standard library."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sys

from install_files import commit, ensure_ready, preflight
from peer_files import bind_workspace


ROOT = Path(__file__).resolve().parents[1]
NAME = "coordinate-codex-sessions"
BEGIN = "# BEGIN coordinate-codex-sessions native tool"
END = "# END coordinate-codex-sessions native tool"
MANIFEST = ".dsh-install.json"
V1_ONLY = {"scripts/develop.py", "scripts/install_codex.py"}
NATIVE = "integrations/dsh/native.yml"
# During a headless-only upgrade the desktop may still use an earlier overlay.
DESKTOP_BASELINE = "@desktop-overlay"

# Both source installs and the public ZIP use this list. Files local to a
# maintainer's checkout must never become part of the distribution.
RUNTIME_FILES = (
    "references/automatic.md", "references/development.md", "references/dsh-account.yml",
    "references/dsh-skill.md", "references/dsh.md", "references/test-cleanup.md", "references/workflow.md",
    "integrations/dsh/index.cjs", "integrations/dsh/project-routing.cjs", "integrations/dsh/edit-routing.cjs",
    "scripts/auto.py", "scripts/auto_run.py", "scripts/board.py", "scripts/develop_files.py",
    "scripts/dsh_bridge.py", "scripts/dsh_check.py", "scripts/dsh_headless.py", "scripts/dsh_work.py",
    "scripts/dsh_work_files.py", "scripts/file_transaction.py", "scripts/install_dsh.py", "scripts/install_files.py",
    "scripts/native_agents.py", "scripts/notify.py", "scripts/peer_files.py", "scripts/peer_interaction.py",
    "scripts/peer_permissions.py", "scripts/peer_rpc.py", "scripts/peer_usage.py", "scripts/review_context.py", "scripts/test_cleanup.py",
    "scripts/desktop_metadata.py", "scripts/desktop_recents.ps1", "scripts/desktop_replay.py",
    "scripts/test_session_store.py", "scripts/worker_models.py",
)


def runtime_files(source):
    files = {}
    for rel in RUNTIME_FILES:
        path = source / rel
        if not path.is_file():
            raise ValueError(f"Skill source is incomplete: {rel} is missing.")
        files[rel] = path.read_bytes()
    files["SKILL.md"] = files["references/dsh-skill.md"]
    return files


def codex_executable(explicit=None):
    """Pin the installer's Codex binary so Desktop need not inherit its PATH."""
    if explicit is None:
        # Full candidate paths avoid searching the project working directory on Windows.
        names = ("codex.exe", "codex.cmd", "codex.bat", "codex.com") if os.name == "nt" else ("codex",)
        candidates = (Path(folder) / name for folder in os.get_exec_path() if Path(folder).is_absolute()
                      for name in names)
    else:
        candidates = [Path(explicit).expanduser().resolve()]
    for candidate in candidates:
        executable = shutil.which(str(candidate))
        if executable:
            return str(Path(executable).resolve(strict=True))
    raise ValueError("Codex executable was not found. Supply --codex with the path to a working Codex CLI.")


def overlay(skill, modules, codex):
    plugin, routing, edit_routing = (json.dumps(str(skill / rel), ensure_ascii=False) for rel in modules)
    python = json.dumps(sys.executable, ensure_ascii=False)
    return ("- insert:\n"
            "    - id: tool-coordinate-codex-sessions\n"
            f"      name: {plugin}\n"
            "      config:\n"
            f"        python: {python}\n"
            f"        codex: {json.dumps(codex, ensure_ascii=False)}\n"
            "    - id: coordinate-codex-project-routing\n"
            f"      name: {routing}\n"
            "    - id: coordinate-codex-edit-routing\n"
            f"      name: {edit_routing}\n")


def profile_item_ids(text):
    """Read direct id fields of block-list entries, in any field order."""
    # A column belongs to a sequence item until its mapping is dedented.
    # Remember parent columns across nested settings, but ignore config.id.
    columns = []
    bare_dash = None
    for line in text.splitlines():
        value = line.lstrip(" \t")
        if not value or value.startswith("#"):
            continue
        indent = len(line) - len(value)
        while columns and columns[-1] > indent:
            columns.pop()
        if bare_dash is not None and indent > bare_dash:
            columns.append(indent)
        bare_dash = None
        if re.fullmatch(r"-(?:[ \t]+(?:#.*)?)?", value):
            bare_dash = indent
            continue
        item = re.match(r"-[ \t]+", value)
        if item:
            indent += item.end()
            columns.append(indent)
            value = value[item.end():]
        if not columns or indent != columns[-1]:
            continue
        field = re.fullmatch(r"""(['"]?)id\1[ \t]*:[ \t]+(['"]?)([a-z0-9-]+)\2(?:[ \t]+#.*)?[ \t]*""", value)
        if field:
            yield field.group(3)


def desktop_body(body):
    """Undo only Desktop's line breaks inside generated double-quoted paths."""
    for field, indent in (("name", 6), ("python", 8), ("codex", 8)):
        # Escape pairs consume even runs before a lone backslash can wrap.
        wrap = r"\\\n" + " " * (indent + 2) + r"(?=[^ \t\n])"
        path = rf'^{" " * indent}{field}: "(?:[^"\\\n]|\\[^\n]|{wrap})*"$'
        body = re.sub(path, lambda m: re.sub(wrap, "", m.group()), body, flags=re.M)
    return body.rstrip("\n") + "\n"


def merge_profile(data, addition, previous_hash=None):
    """Replace only our delimited top-level additive Cordis patch, retaining user bytes elsewhere."""
    bom = b"\xef\xbb\xbf" if data.startswith(b"\xef\xbb\xbf") else b""
    original = data[len(bom):].decode("utf-8")
    newline = "\r\n" if "\r\n" in original else "\n"
    def block():
        return (BEGIN + "\n" + addition + END + "\n").replace("\n", newline)
    if original.count(BEGIN) != original.count(END) or original.count(BEGIN) > 1:
        raise ValueError("Unbalanced DSH profile markers. Restore the existing profile before installing.")
    pattern = rf"(?ms)^{re.escape(BEGIN)}\r?\n(.*?)^{re.escape(END)}(?:\r?\n|$)"
    outside = re.sub(pattern, "", original)
    owned_ids = ("tool-coordinate-codex-sessions", "coordinate-codex-project-routing",
                 "coordinate-codex-edit-routing")
    for name in profile_item_ids(outside):
        if name in owned_ids:
            raise ValueError(f"The DSH profile already defines {name} outside the managed block.")
    if BEGIN in original:
        match = re.search(pattern, original)
        if match and previous_hash:
            body = match.group(1).replace("\r\n", "\n")
            def matches(value):
                return value == addition or hashlib.sha256(value.encode()).hexdigest() == previous_hash
            if not matches(body) and not matches(desktop_body(body)):
                raise ValueError("Locally edited DSH desktop block. Preserve your changes before updating.")
        patched, count = re.subn(pattern, lambda _: block(), original)
        if count != 1:
            raise ValueError("Could not identify the existing managed DSH profile block.")
    else:
        lines = original.splitlines(keepends=True)
        markers = {}
        for i, line in enumerate(lines):
            marker = re.fullmatch(r"(---|\.\.\.)(?:[ \t]+(?:#.*)?)?", line.rstrip("\r\n"))
            if marker:
                markers[i] = marker.group(1)
        content = [i for i, line in enumerate(lines) if i not in markers and line.strip()
                   and not line.lstrip().startswith("#")]
        end = next((i for i, mark in markers.items() if mark == "..."), len(lines))
        if len(content) == 1 and re.fullmatch(r"\[\](?:[ \t]+#.*)?", lines[content[0]].strip()):
            line = lines[content[0]]
            lines[content[0]] = line.replace("[]", "", 1) if "#" in line else ""
        elif content and not lines[content[0]].startswith("- "):
            raise ValueError("Expected a block-style Cordis patch list. Use --headless-only for this custom profile.")
        prefix = "".join(lines[:end])
        if prefix and not prefix.endswith(("\n", "\r")):
            prefix += newline
        patched = prefix + block() + "".join(lines[end:])
    return bom + patched.encode("utf-8")


def install(home, headless_only=False, codex=None):
    codex = codex_executable(codex)
    home = Path(home).expanduser().resolve()
    pending = home / ".coordinate-v2-install-pending"
    ensure_ready(pending)
    home.mkdir(parents=True, exist_ok=True)
    workspace = bind_workspace(home)
    skill = home / "skills" / NAME
    if skill.resolve() == ROOT:
        raise ValueError("Run the installer from the source checkout or unpacked release outside the DSH skills directory.")
    manifest = skill / MANIFEST
    original_manifest = preflight(workspace, manifest)
    prior = json.loads(original_manifest.data) if original_manifest else {}
    if not isinstance(prior, dict):
        raise ValueError(f"Invalid DSH install manifest: {manifest}")
    if original_manifest is None and any(entry.is_symlink() or not entry.is_dir() for entry in skill.rglob("*")):
        raise ValueError(f"Existing unmanaged DSH skill at {skill}. Move it to a backup before installing.")
    files = runtime_files(ROOT)
    # An already running Desktop can keep the CommonJS module for a fixed path.
    # A changed implementation needs a new module identity when the profile reloads.
    modules = []
    for stem in ("index", "project-routing", "edit-routing"):
        data = files[f"integrations/dsh/{stem}.cjs"]
        fingerprint = hashlib.sha256(data).hexdigest()[:16]
        rel = f"integrations/dsh/{stem}.{fingerprint}.cjs"
        files[rel] = data
        modules.append(rel)
    generated = overlay(skill, modules, codex)
    files[NATIVE] = generated.encode("utf-8")
    hashes = {rel: hashlib.sha256(data).hexdigest() for rel, data in files.items()}
    changes = []
    for rel, data in files.items():
        dest = skill / rel
        old = preflight(workspace, dest)
        if old is not None and old.data == data:
            continue
        if old is not None and hashlib.sha256(old.data).hexdigest() != prior.get(rel):
            raise ValueError(f"Locally edited DSH skill file: {dest}. Preserve it before updating.")
        changes.append((dest, old, data))
    profile = home / "profiles" / "desktop" / "cordis.patch.yml"
    original_profile = preflight(workspace, profile)
    original = original_profile.data if original_profile else b""
    old_overlay = prior.get(DESKTOP_BASELINE, prior.get(NATIVE))
    updated = original if headless_only else merge_profile(original, generated, old_overlay)
    if headless_only and old_overlay and old_overlay != hashes[NATIVE] and BEGIN.encode() in original:
        hashes[DESKTOP_BASELINE] = old_overlay
    if updated != original:
        changes.append((profile, original_profile, updated))
    # Unfold YAML continuations for reference checks only, including user entries.
    references = re.sub(rb"\\\r?\n[ \t]*", b"", updated)
    for rel, old_hash in prior.items():
        alias = re.fullmatch(r"integrations/dsh/(?:index|project-routing|edit-routing)\.[0-9a-f]{16}\.cjs", rel)
        if rel in files or not (alias or rel in V1_ONLY):
            continue
        if (alias and headless_only) or Path(rel).name.encode() in references:
            # Keep tracking the alias until Desktop has switched away from it.
            hashes[rel] = old_hash
            continue
        stale = skill / rel
        if stale.is_file() and not stale.is_symlink():
            old = preflight(workspace, stale)
            if old is not None and hashlib.sha256(old.data).hexdigest() == old_hash:
                changes.append((stale, old, None))
    updated_manifest = json.dumps(hashes, indent=2).encode("utf-8")
    if original_manifest is None or updated_manifest != original_manifest.data:
        changes.append((manifest, original_manifest, updated_manifest))
    commit(workspace, pending, changes)
    return {"skill": str(skill), "codex": codex, "native_overlay": str(skill / NATIVE),
            "desktop_profile": str(profile) if not headless_only else None}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dsh-home", type=Path, default=os.environ.get("DSH_HOME") or Path.home() / ".dsh")
    parser.add_argument("--headless-only", action="store_true", help="Install only the skill and per-process overlay")
    parser.add_argument("--codex", type=Path, help="Path to the Codex CLI; default: resolve it from the installer's PATH")
    args = parser.parse_args()
    try:
        print(json.dumps(install(args.dsh_home, args.headless_only, args.codex), ensure_ascii=False))
    except (OSError, ValueError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
