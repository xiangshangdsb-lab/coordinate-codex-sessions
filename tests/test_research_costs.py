"""Research prompt costs at the runner's dispatch boundary."""

from pathlib import Path
import tempfile
import unittest

from test_research_reliability import Host, review, route, work

import auto
import auto_run


class ResearchPromptCostTests(unittest.TestCase):
    def dispatch(self, routes, handoffs):
        def answer(data):
            context = data["context"]
            if "submission" in context:
                return review(context)
            return work(context, handoffs=handoffs.get(data["route"]["id"], ()))

        with tempfile.TemporaryDirectory() as tmp:
            plan = auto.normalize({"goal": "Compare", "acceptance": "Check evidence", "routes": routes}, Path(tmp))
            host = Host(answer)
            result = auto_run.run(plan, Path(tmp), host, timeout_seconds=30)
            self.assertEqual(result["status"], "completed")
            return host.prompts

    def test_independent_reviews_do_not_grow_with_unrelated_routes(self):
        for count in (2, 16):
            names = [f"r{i}" for i in range(count)]
            prompts = self.dispatch([route(name) for name in names], {})
            self.assertEqual(len(prompts), count * 2)
            for data in prompts:
                if "submission" in data["context"]:
                    self.assertNotIn("known_routes", data)
                    self.assertNotIn("dependent_routes", data)
                else:
                    self.assertEqual(data["known_routes"], names)

    def test_review_and_recheck_keep_dependencies_handoffs_and_downstream_routes(self):
        routes = [route("base"), route("hint"), route("unrelated"), route("target", ["base"]),
                  route("later", ["target"]), route("recipient")]
        prompts = self.dispatch(routes, {"hint": ["target"], "target": ["recipient"], "later": ["target"]})
        reviews = [data for data in prompts if data["route"]["id"] == "target" and "submission" in data["context"]]
        self.assertEqual(len(reviews), 2)
        for data, late in zip(reviews, (False, True)):
            self.assertNotIn("known_routes", data)
            self.assertEqual(data["route"]["depends"], ["base"])
            self.assertEqual(data["dependent_routes"], ["later"])
            context = data["context"]
            self.assertEqual("late_review" in context, late)
            self.assertEqual(context["submission"]["handoffs"][0]["route_id"], "recipient")
            sources = {item["from_route"]: item for item in context["cross_route_context"]}
            self.assertEqual(set(sources), {"base", "hint", "later"} if late else {"base", "hint"})
            self.assertEqual(sources["base"]["evidence"], work(context)["evidence"])
            self.assertEqual(sources["hint"]["handoffs"][0]["observation"], "Relevant observation")


if __name__ == "__main__":
    unittest.main()
