import json
import unittest

from maelstrom import POLICIES, SCENARIOS, generate_trace, run_benchmark, run_demo, simulate


class DeterminismAndTraces(unittest.TestCase):
    def test_same_seed_same_result(self):
        for policy in POLICIES:
            self.assertEqual(
                simulate(policy, "hot_partition", 7),
                simulate(policy, "hot_partition", 7),
            )

    def test_identical_trace_across_policies(self):
        for scenario in SCENARIOS:
            digests = {simulate(p, scenario, 3)["trace_digest"] for p in POLICIES}
            self.assertEqual(len(digests), 1, scenario)
            self.assertEqual(digests.pop(), generate_trace(scenario, 3)[1])

    def test_different_seed_different_trace(self):
        self.assertNotEqual(
            generate_trace("calm", 1)[1], generate_trace("calm", 2)[1]
        )

    def test_trace_shape(self):
        trace, _ = generate_trace("calm", 1, ticks=10, nodes=4)
        self.assertEqual(len(trace), 10)
        for arrivals in trace:
            for preferred, work in arrivals:
                self.assertIn(preferred, range(4))
                self.assertGreater(work, 0)


class Invariants(unittest.TestCase):
    def test_accounting_invariant_everywhere(self):
        for scenario in SCENARIOS:
            for policy in POLICIES:
                r = simulate(policy, scenario, 1)
                self.assertEqual(
                    r["arrivals"],
                    r["completed"] + r["dropped"] + r["in_system"],
                    (scenario, policy),
                )
                self.assertAlmostEqual(
                    r["goodput"], r["completed"] / r["arrivals"], places=3
                )
                self.assertGreaterEqual(r["max_share"], 1 / 8 - 1e-9)
                self.assertLessEqual(r["max_share"], 1.0)
                self.assertAlmostEqual(r["imbalance"], r["max_share"] * 8, places=2)
                self.assertLessEqual(r["debris_final"], r["debris_peak"] + 1e-9)
                self.assertGreaterEqual(r["retries"], 0)
                self.assertGreaterEqual(r["mean_latency"], 0)
                self.assertGreaterEqual(r["p95_latency"], 0)


class PolicyOrderings(unittest.TestCase):
    """Orderings with wide margins in the seeded model (means over 3 seeds)."""

    @classmethod
    def setUpClass(cls):
        cls.bench = run_benchmark(seeds=3)["scenarios"]

    def pol(self, scenario, policy):
        return self.bench[scenario]["policies"][policy]

    def test_affinity_wins_calm_latency(self):
        self.assertLess(
            self.pol("calm", "maelstrom")["mean_latency"],
            self.pol("calm", "balanced")["mean_latency"],
        )
        self.assertGreater(self.pol("calm", "maelstrom")["goodput"], 0.99)

    def test_maelstrom_collapses_on_hot_partition(self):
        self.assertLess(
            self.pol("hot_partition", "maelstrom")["goodput"],
            self.pol("hot_partition", "edge_riding")["goodput"] - 0.3,
        )
        self.assertGreater(self.pol("hot_partition", "maelstrom")["max_share"], 0.7)
        self.assertGreater(
            self.pol("hot_partition", "maelstrom")["debris_peak"],
            self.pol("hot_partition", "edge_riding")["debris_peak"] + 10,
        )
        self.assertGreater(self.pol("hot_partition", "edge_riding")["goodput"], 0.98)
        self.assertGreater(self.pol("hot_partition", "balanced")["goodput"], 0.98)

    def test_edge_and_escape_survive_retry_storm(self):
        for policy in ("edge_riding", "escape"):
            self.assertGreater(self.pol("retry_storm", policy)["goodput"], 0.98)
        self.assertLess(self.pol("retry_storm", "maelstrom")["goodput"], 0.7)
        # Escape triggers here: less debris, far fewer retries, lower latency
        # than edge riding, at the cost of a few breaker-dropped completions.
        self.assertGreater(self.pol("retry_storm", "escape")["escapes"], 0)
        self.assertLess(
            self.pol("retry_storm", "escape")["mean_latency"],
            self.pol("retry_storm", "edge_riding")["mean_latency"],
        )
        self.assertLess(
            self.pol("retry_storm", "escape")["retries"],
            self.pol("retry_storm", "edge_riding")["retries"],
        )

    def test_escape_helps_in_debris_field(self):
        self.assertGreater(self.pol("debris_field", "escape")["escapes"], 0)
        self.assertLessEqual(
            self.pol("debris_field", "escape")["mean_latency"],
            self.pol("debris_field", "edge_riding")["mean_latency"],
        )
        self.assertLess(
            self.pol("debris_field", "maelstrom")["goodput"],
            self.pol("debris_field", "balanced")["goodput"] - 0.1,
        )

    def test_shifting_vortex_punishes_naive_affinity(self):
        self.assertLess(
            self.pol("shifting_vortex", "maelstrom")["goodput"],
            self.pol("shifting_vortex", "balanced")["goodput"] - 0.3,
        )
        self.assertGreater(self.pol("shifting_vortex", "edge_riding")["goodput"], 0.98)

    def test_escape_breaks_retry_amplification_under_overload(self):
        escape = self.pol("overload", "escape")
        edge = self.pol("overload", "edge_riding")
        self.assertGreater(escape["escapes"], 0)
        self.assertLess(escape["retries"], edge["retries"] / 10)
        self.assertLess(escape["debris_peak"], edge["debris_peak"])
        self.assertLess(escape["p95_latency"], edge["p95_latency"])
        self.assertGreaterEqual(escape["goodput"], edge["goodput"] - 0.02)
        # Honest loss: warmth-blind balanced collapses under overload, and
        # even naive affinity beats it by keeping non-hot nodes warm.
        self.assertLess(
            self.pol("overload", "balanced")["goodput"],
            self.pol("overload", "maelstrom")["goodput"],
        )


class PublicApiAndEdgeCases(unittest.TestCase):
    def test_benchmark_json_serialisable_and_complete(self):
        bench = run_benchmark(seeds=[11, 12])
        json.dumps(bench)
        self.assertEqual(bench["seeds"], [11, 12])
        self.assertEqual(set(bench["scenarios"]), set(SCENARIOS))
        for scenario, data in bench["scenarios"].items():
            self.assertEqual(set(data["policies"]), set(POLICIES))
            self.assertEqual(set(data["trace_digests"]), {"11", "12"})
            for metrics in data["policies"].values():
                for key in ("completed", "dropped", "mean_latency", "p95_latency",
                            "max_share", "imbalance", "debris_peak",
                            "debris_final", "retries", "goodput"):
                    self.assertIn(key, metrics)

    def test_demo_json_serialisable(self):
        demo = run_demo(seed=5)
        json.dumps(demo)
        self.assertEqual(demo["seed"], 5)
        self.assertEqual(set(demo["scenarios"]), set(SCENARIOS))
        self.assertEqual(
            set(demo["scenarios"]["calm"]), set(POLICIES)
        )

    def test_zero_ticks(self):
        r = simulate("escape", "overload", 1, ticks=0)
        self.assertEqual(r["arrivals"], 0)
        self.assertEqual(r["completed"], 0)
        self.assertEqual(r["goodput"], 0.0)
        self.assertEqual(r["mean_latency"], 0.0)

    def test_single_node(self):
        r = simulate("balanced", "calm", 1, ticks=20, nodes=1)
        self.assertEqual(r["arrivals"], r["completed"] + r["dropped"] + r["in_system"])
        self.assertEqual(r["max_share"], 1.0)

    def test_unknown_policy_and_scenario(self):
        with self.assertRaises(ValueError):
            simulate("teleport", "calm", 1)
        with self.assertRaises(ValueError):
            simulate("balanced", "tsunami", 1)
        with self.assertRaises(ValueError):
            run_benchmark(seeds=1, policies=("teleport",))

    def test_bad_seeds_and_sizes(self):
        with self.assertRaises(ValueError):
            run_benchmark(seeds=0)
        with self.assertRaises(ValueError):
            run_benchmark(seeds=[])
        with self.assertRaises(ValueError):
            simulate("balanced", "calm", 1, ticks=-1)
        with self.assertRaises(ValueError):
            simulate("balanced", "calm", 1, nodes=0)


if __name__ == "__main__":
    unittest.main()
