"""New draft grouping must preserve ownership, dependencies and independent evidence."""
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "tools")]
import develop as dev
import measure_planning as lab
from develop_roots import DevelopmentRPC
from peer_rpc import PeerRPCError


class TaskPlanning(unittest.TestCase):
    def preview(self, raw, code=0, flag=True):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "rules").write_bytes(lab.RULE)
            with patch.object(sys, "stdin", io.StringIO(json.dumps(raw))), redirect_stdout(io.StringIO()) as out, \
                    patch.object(dev, "PeerRPC", side_effect=AssertionError("host")):
                status = dev.main(["--workspace", str(root), "--check-plan", "-"] + (["--auto-plan"] if flag else []))
            self.assertEqual(status, code, out.getvalue()[:180])
            self.assertNotIn("Render table", out.getvalue())
            return json.loads(out.getvalue())

    def test_preflight_predicts_groups_and_ready_order_without_rewriting_fixed_plans(self):
        raw = lab.source("repeat")
        old = self.preview(raw, flag=False)
        self.assertNotIn("planning", old)
        self.assertEqual(len(old["reviewers"]), 10)
        report = self.preview(raw)
        self.assertEqual(report["acceptance_count"], 21)
        planned = report["planning"]
        self.assertEqual(planned["groups"], {f"t{i}": [f"t{i}", f"t{i+1}"] for i in range(0, 8, 2)})
        self.assertEqual(planned["author_batches"], [["base", "audit"], ["t0", "t2", "t4", "t6"]])
        self.assertEqual(planned["turns"], 12)
        self.assertTrue(all(k != v for k, v in planned["reviewers"].items()))
        self.assertEqual(self.preview(lab.source("distinct"))["planning"]["groups"], {})

    def test_ambiguous_or_pinned_work_keeps_separate_owners(self):
        for field in [dict(keep_separate=True), dict(profile={"effort": "low"}), dict(goal="other"),
                      dict(files=["sub/t1"]), dict(files=["t1", "extra"]), dict(read_files=["base"]),
                      dict(role="check", files=[]), dict(goal="exact mismatch ")]:
            raw = lab.source("short")
            raw["tasks"][2].update(field)
            with self.subTest(field=field):
                self.assertNotIn("t0", self.preview(raw)["planning"]["groups"])
        raw = lab.source("short")
        raw["tasks"][-1].update(depends_on=["t1"], read_files=["rules", "t1"])
        self.assertNotIn("t0", self.preview(raw)["planning"]["groups"])
        raw = lab.source("short")
        del raw["tasks"][2]["acceptance"]
        self.assertNotIn("t0", self.preview(raw)["planning"]["groups"])

    def test_invalid_drafts_never_silently_drop_fields_or_constraints(self):
        for change in ({"keep_separate": 1}, {"keep_seperate": True}, {"parts": []}, {"depends_on": ["t0"]}):
            raw = lab.source("short")
            raw["tasks"][1].update(change)
            self.preview(raw, 1)
        raw = lab.source("short")
        del raw["tasks"][1]["depends_on"]
        raw["tasks"][1]["read_files"] = ["rules"]
        self.preview(raw, 1)

    def test_parallel_floor_index_and_original_large_wave_requirement(self):
        for count, remaining in [(2, 2), (3, 2), (4, 2), (5, 5), (6, 5), (10, 5)]:
            raw = dict(goal="team", tasks=[dict(id=f"x{i}", goal="same", acceptance=["pass"], files=[f"x{i}"],
                                                  read_files=["rules"], depends_on=[]) for i in range(count)])
            planned = dev.plan_draft(raw)
            self.assertEqual(len(planned["tasks"]), remaining)
            if count == 10:
                rpc = object.__new__(DevelopmentRPC)
                with patch.object(DevelopmentRPC, "_managed", return_value=False), self.assertRaises(PeerRPCError):
                    rpc.prepare_wave(planned["tasks"])
                self.assertTrue(rpc.require_root_evidence)
        raw = lab.source("repeat")
        raw["tasks"] = [raw["tasks"][0], *raw["tasks"][1:3], raw["tasks"][-1]]
        self.assertEqual(self.preview(raw)["planning"]["groups"], {})

    def test_repeated_contract_reduces_measured_prompts_without_losing_outputs(self):
        for case in ("repeat", "short"):
            original = lab.exercise(case, "batch")
            merged = lab.exercise(case, "auto")
            self.assertEqual((merged["tasks"], merged["roots"], merged["turns"]), (10, 6, 12))
            self.assertEqual((merged["authored"], merged["reviewed"]), (10, 10))
            self.assertLess(merged["wire_bytes"], original["wire_bytes"])
            self.assertLess(merged["prompt_bytes"], original["prompt_bytes"])
            self.assertIsNone(merged["tokens"])
        for case in ("low", "distinct"):
            original, planned = [lab.exercise(case, mode) for mode in ("batch", "auto")]
            for key in ("wire_bytes", "prompt_bytes", "roots", "turns"):
                self.assertEqual(original[key], planned[key])

    def test_no_approval_when_author_or_reviewer_drops_a_part(self):
        original = lab.Transport.answer
        for stage in (True, False):
            for bad in ["[t0] saw only one", "[t0] ok\n[t0] ok", "[t0] ok\n[t1]   ", "[t0] ok\n[other] ok"]:
                def incomplete(rpc, root, body, review):
                    reply = original(rpc, root, body, review)
                    if review == stage and "parts" in body.get("review_assignment", body.get("your_assignment", {})):
                        reply["reason" if review else "summary"] = bad
                    return reply
                with self.subTest(stage=stage, text=bad), patch.object(lab.Transport, "answer", incomplete), \
                        self.assertRaisesRegex(ValueError, "evidence"):
                    lab.exercise("short", "auto")

    def test_internal_plan_never_becomes_an_unchecked_fresh_assignment(self):
        grouped = dev.plan_draft(lab.source("short"))
        with self.assertRaisesRegex(ValueError, "resume"):
            dev.parse_plan(grouped)
        self.assertEqual(dev.restore_plan(grouped), grouped)
        self.assertEqual(lab.encode(dev.restore_plan(grouped)), lab.encode(grouped))

    def test_rejection_of_just_one_part_revises_pair_then_replays_verified_once(self):
        old, new = (lab.exercise("recover", m) for m in ("batch", "auto"))
        self.assertEqual((old["turns"], new["turns"]), (31, 19))
        self.assertEqual((old["authored"], new["authored"]), (11, 12))
        self.assertEqual((old["reviewed"], new["reviewed"]), (20, 20))
        self.assertEqual((old["restarts"], new["restarts"]), (1, 1))
        self.assertLess(new["wire_bytes"], old["wire_bytes"])

    def test_limited_pair_budget_prefers_more_duplicated_goal_bytes(self):
        raw = lab.source("short")
        raw["tasks"] = [raw["tasks"][0], *raw["tasks"][1:5], raw["tasks"][-1]]
        for row in raw["tasks"][3:5]:
            row["goal"] = "重复长要求 \n" * 300
        self.assertEqual(self.preview(raw)["planning"]["groups"], {"t2": ["t2", "t3"]})
        raw["tasks"][4]["keep_separate"] = True
        self.assertEqual(self.preview(raw)["planning"]["groups"], {"t0": ["t0", "t1"]})

    def test_two_file_pair_round_trips_exact_titles_criteria_and_profiles(self):
        raw = lab.source("repeat")
        for t in raw["tasks"][1:3]:
            t["profile"] = {"model": "example", "effort": "low"}
        raw["tasks"][2]["title"] = "  分路二\r\n"
        raw["tasks"][2]["acceptance"].append("tail 🙂   ")
        plan = dev.plan_draft(raw)
        clone = dev.restore_plan(json.loads(lab.encode(plan)))
        self.assertEqual(lab.encode(plan), lab.encode(clone))
        pair = clone["tasks"][1]
        other = raw["tasks"][2]
        self.assertEqual(pair["profile"], other["profile"])
        for k in dev.PART_FIELDS:
            self.assertEqual(pair["parts"][1][k], other[k])
