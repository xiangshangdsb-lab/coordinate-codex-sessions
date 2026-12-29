"""Stable dependency levels and bounded work for V1 research plans."""

from pathlib import Path
import unittest

from test_research_reliability import route
import auto


def ordered_ids(routes):
    plan = auto.normalize(dict(goal="Compare", acceptance="Verify", routes=routes),
                          Path(__file__).resolve().parent)
    return [item["id"] for item in plan["routes"]]


class RouteLevels(unittest.TestCase):
    def test_reverse_chain_has_bounded_hash_work(self):
        class CountedId(str):
            calls = 0

            def __hash__(self):
                CountedId.calls += 1
                return super().__hash__()

        names = [CountedId(f"r{i}") for i in range(144)]
        routes = [route(names[i], [names[i - 1]] if i else [])
                  for i in reversed(range(len(names)))]
        self.assertEqual(ordered_ids(routes), names)
        # Allow generous bookkeeping per node and edge, but no full scan per level.
        self.assertLessEqual(CountedId.calls, 32 * (2 * len(names) - 1))

    def test_each_level_keeps_plan_order_even_when_parents_finish_in_reverse(self):
        routes = [
            route("join", ["left", "right", "first"]),
            route("right", ["second"]),
            route("other", ["right"]),
            route("first"),
            route("left", ["first"]),
            route("second"),
        ]
        self.assertEqual(ordered_ids(routes),
                         ["first", "second", "right", "left", "join", "other"])

    def test_cycle_after_valid_root(self):
        with self.assertRaisesRegex(ValueError, "Cycle"):
            ordered_ids([route("root"), route("x", ["root", "y"]), route("y", ["x"])])

    def test_unknown_parent_alongside_known_parent(self):
        with self.assertRaisesRegex(ValueError, "Unknown dependency"):
            ordered_ids([route("root"), route("x", ["root", "missing"])])


if __name__ == "__main__":
    unittest.main()
