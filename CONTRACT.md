# Maelstrom Protocol — Contract
Research toy simulation. Python stdlib only. GeltraxGT only. No backdating, no credentials.
Idea: vortex load — a whirlpool attracts and destroys, edge riding, debris accumulation, escape velocity; a hot partition as vortex. Load does not just land on a hot node: popularity attracts more load (preferential attachment / retry storms / cache gravity), the vortex deepens, debris (queued/failed/retried work) accumulates and itself attracts, and escaping requires shedding faster than attraction pulls work back.

## Slice A (core, clone -a, branch slice-a-core): package `maelstrom/` with `core.py` + `__init__.py`
Deterministic seeded simulation. N nodes/partitions, request stream identical across policies (prove with trace digest or same seeded generation). Vortex dynamics: a hot node exerts attraction proportional to its load/debris (preferential routing / client affinity / retries), service capacity per node, queueing, drops/timeouts generating retry debris that re-enters and can be re-attracted, debris decay/clearing. Policies on identical traces:
- `balanced` (least-loaded / round-robin balanced load baseline)
- `maelstrom` (naive affinity: route toward hot/cache-warm node — rides the vortex, no escape)
- `edge_riding` (exploit warmth only at the edge: affinity capped by load threshold, shed beyond it)
- `escape` (edge riding + escape velocity: when vortex depth crosses threshold, actively shed/migrate + circuit-break retries for a cooldown)
- optionally `random` ablation.
Scenarios: calm, hot_partition (one key/node suddenly popular), retry_storm, debris_field (pre-existing debris), shifting_vortex (hot spot moves), overload.
Metrics per policy/scenario (means over seeds): completed, dropped, mean/p95 latency (ticks), max node load share / imbalance (max/mean), debris peak/final, retries generated, goodput. Accounting invariants: arrivals = completed + dropped + in-system (state precisely). Tests tests/test_core.py: determinism, invariants, policy ordering sanity where robust, edge cases.
Public API for bench/CLI: `run_benchmark(seeds=...) -> dict` JSON-serialisable with scenarios/policies/metrics, and `run_demo(seed=...) -> dict` summary. Keep runtime of full bench < ~60s.

## Slice B (SPEC/bench/CLI, clone -b, branch slice-b-spec)
SPEC.md RFC-style explicitly not IETF: vortex model (attraction, depth, debris, escape velocity definitions), routing policies, measurement rules, abuse (attraction gaming, debris flooding, retry amplification, hot-key DoS), honest limits, why balanced load / consistent hashing / circuit breakers already exist.
bench/bench.py: runs core if present else refuses exit 2 no fabricated results; writes bench/results.json. CLI bin/maelstrom demo|bench|sim exit 0/2/1, exec bit 100755. Tests tests/test_cli.py tolerant of core absence (skip/refusal paths).

## Slice C (demo, clone -c, branch slice-c-demo)
web/index.html + web/maelstrom.js + web/style.css, zero external resources: animated vortex (canvas/SVG spiral), nodes/partitions, request particles attracted to hot node, debris orbiting, policy toggle (balanced/maelstrom/edge-riding/escape) on same seeded trace, scenario toggle, counters/status in words (completed/dropped/debris/max share), labelled in-browser simulation, keyboard + reduced-motion, loading state, favicon. Root index.html redirects to web/.

## Integration (coordinator)
Merge PRs only after green CI (Python 3.10+3.12). Real benchmark numbers in README with honest losses, screenshots/GIF docs/screenshots/, verify fresh clone tests+bench reproducibility, CI green, Pages 200, exec bits 100755, topics/homepage set.
