"""Registry cleanup retains every live, recovery and manually tagged manifest."""
import importlib.util
import unittest
from pathlib import Path

spec = importlib.util.spec_from_file_location(
    "prune_ghcr", Path(__file__).resolve().parents[1] / "scripts" / "prune-ghcr.py")
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


def record(i, tags=()):
    return {"id": i, "name": f"sha256:{i:064x}", "metadata": {"container": {"tags": list(tags)}}}


class ManifestPruneTests(unittest.TestCase):
    def test_live_child_keeps_parent_sibling_and_shared_child(self):
        items = [
            record(1, ["sha-" + "a" * 40]), record(2), record(3),
            record(4, ["sha-" + "b" * 40]), record(5),
            record(6, ["sha-" + "c" * 40]), record(7),
            record(8, ["stable"]), record(9), record(10),
        ]
        d = [None] + [v["name"] for v in items]
        links = {x["name"]: set() for x in items}
        links.update({d[1]: {d[2], d[3]}, d[4]: {d[3], d[5]},
                      d[6]: {d[7]}, d[8]: {d[9]}})
        remove, keep = module.plan_versions(items, links, {d[2]}, {"c" * 40})
        self.assertEqual([v["id"] for v in remove], [4, 5])
        self.assertEqual(keep, {d[i] for i in (1, 2, 3, 6, 7, 8, 9, 10)})

    def test_missing_dependency_or_live_digest_stops_before_deletion(self):
        items = [record(1, ["sha-" + "a" * 40]), record(2)]
        d1, d2 = [v["name"] for v in items]
        with self.assertRaisesRegex(ValueError, "absent"):
            module.plan_versions(items, {d1: {"missing"}, d2: set()}, {d1}, set())
        with self.assertRaisesRegex(ValueError, "absent"):
            module.plan_versions(items, {d1: {d2}, d2: set()}, {"missing"}, set())
