"""Shared journal transitions for Codex Team and DSH development waves."""

from contextlib import ExitStack


def publication_pending(record, *, legacy_evidence=False):
    # Older records did not distinguish writing the stage from linking it.
    # An editor may have removed the visible link, leaving only the stage.
    if "publication" not in record:
        return "stage" in record or legacy_evidence
    return record["publication"] not in ("writing", "withdrawn")


def settle_reviewed(root, directory, journal, *, files, install, check_approvals, write_json):
    """Resume one wave, keeping the edition's approval rules and journal names."""
    def save():
        write_json(directory / "transaction.json", journal)

    def check_inputs(baseline, message):
        for rel, fingerprint in baseline.items():
            if files.sha(files.baseline_read(root, rel)) != fingerprint:
                raise ValueError(f"{message}: {rel}")

    changes = journal["changes"]
    changed = {change["path"] for change in changes}
    unchanged = {key: value for key, value in journal["baseline"].items() if key not in changed}

    def verify_wave(message, **options):
        for change in changes:
            files.verify_after(root, change, **options)
        check_inputs(unchanged, message)

    with files.transaction_scope(root, journal, save):
        if journal["phase"] == "reviewed":
            check_approvals(directory, journal)
            check_inputs(journal["baseline"], "Changed since dispatch")
            journal["phase"] = "applying"
            save()
        if journal["phase"] == "applying":
            # Older journals marked an attempt before each install. Starting
            # the next path proves all earlier installs already returned.
            installed = journal.get("installed", max(0, journal["attempted"] - 1))
            if (type(installed) is not int or not 0 <= installed <= journal["attempted"] <= len(changes)
                    or journal["attempted"] > installed + 1):
                raise ValueError("Invalid transaction progress")
            if installed < journal["attempted"]:
                pending = changes[installed]
                record = journal.get("auxiliary", {}).get(pending["nonce"], {})
                if publication_pending(record):
                    installed += 1
            # Verify the completed prefix before mutating anything on resume.
            # A missing visible file could be a deliberate concurrent deletion.
            for change in changes[:installed]:
                files.verify_after(root, change)
            journal["installed"] = installed
            try:
                check_approvals(directory, journal)
                check_inputs(unchanged, "Changed since dispatch")
                for index, change in enumerate(changes[installed:], start=installed):
                    if index >= journal["attempted"]:
                        journal["attempted"] = index + 1
                        save()
                    install(root, change["path"], files.decode(change["before"]),
                            files.decode(change["after"]), change["nonce"])
                    journal["installed"] = index + 1
                # Earlier completions are already persisted with the next attempt.
                if installed < len(changes):
                    save()
                verify_wave("Subsequent concurrent change in assigned file")
                journal["phase"] = "committed"
                save()
            except (OSError, ValueError, KeyError, TypeError) as exc:
                journal.update(phase="rolling_back", error=str(exc))
                save()
        if journal["phase"] == "rolling_back":
            errors = []
            installed = journal.get("installed", max(0, journal["attempted"] - 1))
            for index in reversed(range(journal["attempted"])):
                try:
                    files.rollback_one(root, changes[index], installed=index < installed)
                except (OSError, ValueError) as exc:
                    errors.append(str(exc))
            if errors:
                raise ValueError("Concurrent changes or filesystem errors prevented rollback: " + " | ".join(errors))
            journal["phase"] = "rolled_back"
            save()
        if journal["phase"] != "committed":
            raise ValueError(f"Edits were rolled back: {journal.get('error', 'incomplete transaction')}")
        # A cold resume may see an edit to a later path. Check the whole batch
        # before disposing of even the first preimage, and recheck after cleanup.
        check_approvals(directory, journal)
        with ExitStack() as pins:
            verify_wave("Committed file has since changed", pins=pins)
            for change in changes:
                files.cleanup_one(root, change, receipt=directory)
            verify_wave("Committed file has since changed")
