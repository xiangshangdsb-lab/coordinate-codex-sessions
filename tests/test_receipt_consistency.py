"""Contradictory Desktop tool receipts must not verify a handoff."""
import json
import unittest

if __package__:
    from . import test_desktop_member as fixture, test_native_slides as slides, test_stitch_receipts as stitch
else:
    import test_desktop_member as fixture
    import test_native_slides as slides
    import test_stitch_receipts as stitch


class ReceiptConsistency(unittest.TestCase):
    setUp = slides.NativeSlidesTests.setUp
    delivery = slides.NativeSlidesTests.delivery
    start = slides.NativeSlidesTests.start
    check = fixture.DesktopTests.check

    def test_reset_rebinds_version_and_ref_but_cannot_change_account(self):
        self.job["tools"] = [slides.EDIT]
        reset = fixture.call("artifact_session", "js_reset")
        reconnect = slides.connect()
        block = reconnect["result"]["content"][0]
        block["text"] = block["text"].replace(slides.REF, "new-ref")
        runs = [slides.js(0), slides.js(1, True), slides.js(1)]
        targets = []
        for item in runs:
            artifact = item["result"]["_meta"][slides.SESSION]["artifact"]
            artifact["ref"] = "new-ref"
            targets.append(artifact["externalTarget"])
        self.delivery(slides.connect(), slides.js(8), reset, reconnect, *runs)
        self.assertEqual(self.check()["status"], "received")
        for uri in (slides.URI.replace("=abc", "=other"), slides.URI.split("?")[0]):
            with self.subTest(uri=uri):
                for target in targets:
                    target["uri"] = uri
                result = self.check()
                self.assertEqual(result["status"], "unverified")
                self.assertFalse(result["calls"].get("space_slides_readback"))

    def test_successful_tool_transport_cannot_hide_a_failed_operation(self):
        turn = self.delivery()
        for where in ("connect", "artifact_session", "session", "finished", "reset"):
            with self.subTest(where=where):
                connect, run = slides.connect(), slides.js()
                reset = fixture.call("artifact_session", "js_reset")
                turn["items"][1:-1] = [connect, run, reset]
                block = connect["result"]["content"][0]
                data = json.loads(block["text"])
                meta = run["result"]["_meta"]
                sources = {"connect": data, "artifact_session": data["artifact_session"],
                           "session": meta[slides.SESSION],
                           "finished": meta[slides.SUMMARY]["runs"][0]["finished"],
                           "reset": reset["result"]}
                sources[where]["error"] = {"message": "private-diagnostic"}
                block["text"] = json.dumps(data)
                result = self.check()
                self.assertEqual(result["status"], "unverified")
                self.assertNotIn("private-diagnostic", json.dumps(result))

    def test_stitch_matching_payloads_still_require_success_and_matching_lists(self):
        self.job = dict(stitch.JOB)
        self.rpc.config["mcp_servers"] = {"stitch": {"enabled": True}}
        turn = self.delivery()
        for tool, field, other in ((stitch.PROJECTS, "projects", "designSystems"),
                                   (stitch.SYSTEMS, "designSystems", "projects")):
            pair = {name: stitch.probe(name) for name in (stitch.PROJECTS, stitch.SYSTEMS)}
            turn["items"][1:-1] = pair.values()
            data = pair[tool]["result"]
            for payload, status in [({}, "received"), ({field: [{"name": "private-name"}]}, "received"),
                                    ({"isError": True}, "unverified"), ({"ok": False}, "unverified"),
                                    ({field: {}}, "unverified"), ({field: [None]}, "unverified"),
                                    ({other: []}, "unverified")]:
                with self.subTest(tool=tool, payload=payload):
                    data["content"][0]["text"] = json.dumps(payload)
                    data["structuredContent"] = payload
                    result = self.check()
                    self.assertEqual(result["status"], status)
                    self.assertNotIn("private-name", json.dumps(result))
