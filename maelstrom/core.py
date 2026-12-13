"""Maelstrom Protocol core: a deterministic seeded vortex-load simulation.

Research toy, Python stdlib only. The model in one paragraph:

A request stream lands on N nodes/partitions. Every request has a *preferred*
node (its key's home / cache-warm node): served there it costs less work
(warmth), served elsewhere it costs full work. Popularity is skewed in most
scenarios, so one node is a vortex centre: affinity routing pours work into
it, its queue deepens, jobs time out, and each timeout leaves *debris* on the
node (failed/retried work that must be cleaned up). Debris slows the node's
service, which causes more timeouts and more debris -- the vortex deepens
itself. Timed-out jobs retry, and a retry is re-attracted to the same
preferred node unless the routing policy sends it elsewhere or a circuit
breaker stops it. Escaping therefore takes velocity: shedding/migrating
faster than attraction pulls work back, plus breaking the retry loop.

Policies (all run on the *identical* seeded trace per scenario/seed):

- ``balanced``    -- least-loaded node, warmth ignored (the sane baseline).
- ``maelstrom``   -- naive affinity: always the preferred node, no escape.
- ``edge_riding`` -- affinity only while the preferred node's queue is below
  a load threshold ("ride the edge"); beyond it, shed to the least loaded.
- ``escape``      -- edge riding plus escape velocity: when vortex depth
  (deepest queue + debris) crosses a threshold, enter a cooldown that bans
  affinity to the centre, migrates queued work away from it, and
  circuit-breaks retries aimed at it (fail fast instead of re-entering).
  If the whole system is deep (overload), the retry breaker goes global.
- ``random``      -- uniform random ablation.

Scenarios: ``calm``, ``hot_partition``, ``retry_storm`` (hot partition plus
a service-capacity dip on the hot node), ``debris_field`` (pre-existing
debris), ``shifting_vortex`` (the hot spot moves mid-run), ``overload``
(arrival rate above total capacity).

Accounting invariant (exact, per run)::

    arrivals == completed + dropped + in_system

where ``arrivals`` counts *original* requests only (retries are not new
arrivals), ``completed``/``dropped`` count originals that eventually
completed / were finally abandoned, and ``in_system`` counts originals still
queued or awaiting a retry when the clock stops. ``retries`` counts retry
attempts generated along the way. Latency is completion tick minus original
arrival tick, so retry waits count against the request that suffered them.
``goodput`` is ``completed / arrivals``.

Honest losses, by construction of the model: warmth is real here, so
affinity wins calm outright and naive ``maelstrom`` beats warmth-blind
``balanced`` under overload (it destroys the hot node but keeps every other
node warm); ``escape`` is identical to ``edge_riding`` whenever the vortex
never deepens enough to trigger it, and its circuit breaker trades a few
completions for much lower latency/debris when it does trigger. ``max_share`` is the largest node's
share of routed attempts; ``imbalance`` is ``max / mean`` routed attempts
per node (1.0 is perfectly even, N is everything on one node).
"""

from __future__ import annotations

import hashlib
import math
import random
from collections import deque
from dataclasses import dataclass

__all__ = [
    "POLICIES",
    "SCENARIOS",
    "generate_trace",
    "simulate",
    "run_benchmark",
    "run_demo",
]

POLICIES = ("balanced", "maelstrom", "edge_riding", "escape", "random")
SCENARIOS = (
    "calm",
    "hot_partition",
    "retry_storm",
    "debris_field",
    "shifting_vortex",
    "overload",
)

# --- model constants (ticks are the time unit) ------------------------------
NODES = 8
TICKS = 240
SERVICE_RATE = 4.0        # work units per node per tick
WARM_FACTOR = 0.6         # work multiplier on the preferred (warm) node
MAX_QUEUE = 60            # jobs; routing to a full queue sheds the attempt
TIMEOUT_TICKS = 10        # max queue wait before an attempt times out
MAX_RETRIES = 3           # retries per original request
RETRY_DELAY = 3           # ticks before a retry re-enters (+2 per attempt)
EDGE_QUEUE_WORK = 16.0    # edge_riding affinity cap (queued work units)
ESCAPE_DEPTH = 19.0       # vortex depth (queue work + debris) that triggers escape
ESCAPE_COOLDOWN = 25      # ticks of affinity ban + retry circuit-break
GLOBAL_DEPTH = 18.0       # mean queue work above which the breaker goes global
DEBRIS_PER_TIMEOUT = 0.5
DEBRIS_PER_SHED = 0.05
DEBRIS_DECAY = 0.90       # fraction of debris remaining after each tick
DEBRIS_SLOWDOWN = 0.012   # service-rate fraction lost per unit of debris
MIN_SERVICE_FACTOR = 0.35


@dataclass(frozen=True)
class _Scenario:
    rate: float                 # mean original arrivals per tick
    hot_share: float            # fraction of arrivals preferring the hot node
    hot_node: int = 0
    shift_tick: int | None = None   # hot node moves to shift_node here
    shift_node: int = 4
    dip: tuple[int, int, float] | None = None  # (start, end, factor) on hot node
    initial_debris: tuple[float, ...] = ()
    max_retries: int = MAX_RETRIES


_SCENARIO_DEFS = {
    "calm": _Scenario(rate=32.0, hot_share=0.0),
    "hot_partition": _Scenario(rate=33.0, hot_share=0.55),
    "retry_storm": _Scenario(
        rate=35.0, hot_share=0.45, dip=(55, 125, 0.25), max_retries=4
    ),
    "debris_field": _Scenario(
        rate=32.0, hot_share=0.25,
        initial_debris=(45.0, 30.0, 12.0, 0.0, 0.0, 0.0, 0.0, 0.0),
    ),
    "shifting_vortex": _Scenario(
        rate=33.0, hot_share=0.50, shift_tick=120, shift_node=4
    ),
    "overload": _Scenario(rate=58.0, hot_share=0.30),
}


class _Job:
    __slots__ = ("job_id", "arrival", "preferred", "base_work",
                 "work_left", "enqueued", "retries_left", "attempts")

    def __init__(self, job_id, arrival, preferred, base_work, retries_left):
        self.job_id = job_id
        self.arrival = arrival
        self.preferred = preferred
        self.base_work = base_work
        self.work_left = base_work
        self.enqueued = arrival
        self.retries_left = retries_left
        self.attempts = 0


def _check(name, value, allowed):
    if value not in allowed:
        raise ValueError(f"unknown {name} {value!r}; expected one of {allowed}")


def generate_trace(scenario, seed, ticks=TICKS, nodes=NODES):
    """The seeded request stream for one scenario/seed.

    Returns ``(trace, digest)`` where ``trace`` is a list per tick of
    ``(preferred_node, base_work)`` pairs and ``digest`` is a sha256 over the
    canonical stream. The trace depends only on (scenario, seed, ticks,
    nodes) -- never on the policy -- so every policy faces identical load.
    """
    _check("scenario", scenario, SCENARIOS)
    if ticks < 0:
        raise ValueError("ticks must be >= 0")
    if nodes < 1:
        raise ValueError("nodes must be >= 1")
    spec = _SCENARIO_DEFS[scenario]
    rng = random.Random(f"maelstrom-trace:{scenario}:{seed}:{ticks}:{nodes}")
    trace = []
    for tick in range(ticks):
        hot = spec.hot_node % nodes
        if spec.shift_tick is not None and tick >= spec.shift_tick:
            hot = spec.shift_node % nodes
        count = max(0, int(round(rng.gauss(spec.rate, math.sqrt(spec.rate)))))
        arrivals = []
        for _ in range(count):
            if rng.random() < spec.hot_share:
                preferred = hot
            else:
                preferred = rng.randrange(nodes)
            base_work = rng.choice((0.8, 1.0, 1.0, 1.2))
            arrivals.append((preferred, base_work))
        trace.append(arrivals)
    canonical = ";".join(
        ",".join(f"{p}:{w}" for p, w in arrivals) for arrivals in trace
    )
    digest = hashlib.sha256(canonical.encode()).hexdigest()
    return trace, digest


def simulate(policy, scenario, seed, ticks=TICKS, nodes=NODES, trace=None):
    """Run one policy on one scenario/seed. Returns a JSON-serialisable dict.

    ``trace`` may be a pre-generated ``(trace, digest)`` pair from
    :func:`generate_trace` so several policies share the identical stream.
    """
    _check("policy", policy, POLICIES)
    _check("scenario", scenario, SCENARIOS)
    if ticks < 0:
        raise ValueError("ticks must be >= 0")
    if nodes < 1:
        raise ValueError("nodes must be >= 1")
    spec = _SCENARIO_DEFS[scenario]
    if trace is None:
        trace, digest = generate_trace(scenario, seed, ticks=ticks, nodes=nodes)
    else:
        trace, digest = trace
    # Policy-private randomness (only `random` uses it); never touches the trace.
    policy_rng = random.Random(f"maelstrom-policy:{policy}:{scenario}:{seed}")

    queues = [deque() for _ in range(nodes)]
    queue_work = [0.0] * nodes
    debris = [0.0] * nodes
    for i, amount in enumerate(spec.initial_debris[:nodes]):
        debris[i] = amount
    routed = [0] * nodes

    arrivals = completed = dropped = retries = migrations = 0
    latencies = []
    debris_peak = sum(debris)
    retry_due = {}          # tick -> list[_Job]
    awaiting_retry = 0
    next_id = 0

    cooldown_until = -1     # escape: affinity ban / breaker active while tick < this
    cooldown_centre = -1
    global_breaker = False
    escapes = 0

    def effective_load(i):
        if len(queues[i]) >= MAX_QUEUE:
            return math.inf
        factor = max(MIN_SERVICE_FACTOR, 1.0 - DEBRIS_SLOWDOWN * debris[i])
        return queue_work[i] / factor

    def least_loaded():
        return min(range(nodes), key=lambda i: (effective_load(i), len(queues[i]), routed[i], i))

    def breaker_blocks(job, tick):
        """Escape circuit breaker: retries into the vortex fail fast."""
        return (
            policy == "escape"
            and tick < cooldown_until
            and (global_breaker or job.preferred == cooldown_centre)
        )

    def fail(job, node, tick, debris_amount):
        nonlocal dropped, retries, awaiting_retry
        debris[node] += debris_amount
        if job.retries_left > 0 and not breaker_blocks(job, tick):
            job.retries_left -= 1
            retries += 1
            awaiting_retry += 1
            due = tick + RETRY_DELAY + 2 * job.attempts
            retry_due.setdefault(due, []).append(job)
        else:
            dropped += 1

    def route(job, tick):
        job.attempts += 1
        preferred = job.preferred
        if policy == "balanced":
            node = least_loaded()
        elif policy == "maelstrom":
            node = preferred
        elif policy == "random":
            node = policy_rng.randrange(nodes)
        else:  # edge_riding / escape
            banned = (
                policy == "escape"
                and tick < cooldown_until
                and preferred == cooldown_centre
            )
            least = least_loaded()
            if not banned and (
                queue_work[preferred] <= EDGE_QUEUE_WORK
                or queue_work[preferred] <= queue_work[least] + EDGE_QUEUE_WORK / 2
            ):
                node = preferred
            else:
                node = least
        routed[node] += 1
        if len(queues[node]) >= MAX_QUEUE:
            fail(job, node, tick, DEBRIS_PER_SHED)
            return
        job.work_left = job.base_work * (WARM_FACTOR if node == preferred else 1.0)
        job.enqueued = tick
        queues[node].append(job)
        queue_work[node] += job.work_left

    def maybe_escape(tick):
        """Escape velocity: detect a deep vortex, shed/migrate, break retries."""
        nonlocal cooldown_until, cooldown_centre, global_breaker, escapes, migrations
        if policy != "escape" or tick < cooldown_until:
            return
        depths = [queue_work[i] + debris[i] for i in range(nodes)]
        centre = max(range(nodes), key=lambda i: (depths[i], -i))
        mean_work = sum(queue_work) / nodes
        if depths[centre] <= ESCAPE_DEPTH and mean_work <= GLOBAL_DEPTH:
            return
        escapes += 1
        cooldown_until = tick + ESCAPE_COOLDOWN
        cooldown_centre = centre
        global_breaker = mean_work > GLOBAL_DEPTH
        # Actively migrate the back half of the centre's queue to calmer nodes.
        queue = queues[centre]
        to_move = len(queue) // 2
        moved = []
        for _ in range(to_move):
            job = queue.pop()
            queue_work[centre] -= job.work_left
            moved.append(job)
        for job in reversed(moved):
            target = least_loaded()
            if queue_work[target] > queue_work[centre] - 8.0 or len(queues[target]) >= MAX_QUEUE:
                # Nowhere calmer: put it back rather than churn.
                job.work_left = job.base_work * (
                    WARM_FACTOR if centre == job.preferred else 1.0
                )
                queues[centre].append(job)
                queue_work[centre] += job.work_left
                continue
            job.work_left = job.base_work * (
                WARM_FACTOR if target == job.preferred else 1.0
            )
            job.enqueued = tick  # migration buys a fresh timeout window
            queues[target].append(job)
            queue_work[target] += job.work_left
            routed[target] += 1
            migrations += 1

    for tick in range(ticks):
        maybe_escape(tick)

        # Timeout sweep: attempts that waited too long leave debris behind.
        # Enqueue ticks are non-decreasing within each queue (arrivals,
        # retries and migrations all append with the current tick), so only
        # the front of each queue can be timed out.
        for node in range(nodes):
            queue = queues[node]
            while queue and tick - queue[0].enqueued > TIMEOUT_TICKS:
                job = queue.popleft()
                queue_work[node] -= job.work_left
                fail(job, node, tick, DEBRIS_PER_TIMEOUT)

        # Retries re-enter (re-attracted to their preferred node by policy),
        # unless the escape breaker drops them at the gate.
        for job in retry_due.pop(tick, []):
            awaiting_retry -= 1
            if breaker_blocks(job, tick):
                dropped += 1
            else:
                route(job, tick)

        # Fresh arrivals from the identical seeded trace.
        for preferred, base_work in trace[tick]:
            arrivals += 1
            job = _Job(next_id, tick, preferred, base_work, spec.max_retries)
            next_id += 1
            route(job, tick)

        # Service: debris and scenario dips slow a node down.
        for node in range(nodes):
            factor = max(MIN_SERVICE_FACTOR, 1.0 - DEBRIS_SLOWDOWN * debris[node])
            rate = SERVICE_RATE * factor
            if spec.dip is not None:
                start, end, dip_factor = spec.dip
                if start <= tick < end and node == spec.hot_node % nodes:
                    rate *= dip_factor
            budget = rate
            queue = queues[node]
            while queue and budget > 0:
                job = queue[0]
                spend = min(budget, job.work_left)
                job.work_left -= spend
                queue_work[node] -= spend
                budget -= spend
                if job.work_left <= 1e-9:
                    queue.popleft()
                    completed += 1
                    latencies.append(tick - job.arrival)
                else:
                    break

        for node in range(nodes):
            debris[node] *= DEBRIS_DECAY
        debris_peak = max(debris_peak, sum(debris))

    in_system = sum(len(q) for q in queues) + awaiting_retry
    assert arrivals == completed + dropped + in_system, (
        arrivals, completed, dropped, in_system,
    )

    latencies.sort()
    if latencies:
        mean_latency = sum(latencies) / len(latencies)
        p95_latency = latencies[min(len(latencies) - 1,
                                     math.ceil(0.95 * len(latencies)) - 1)]
    else:
        mean_latency = 0.0
        p95_latency = 0
    total_routed = sum(routed)
    max_share = (max(routed) / total_routed) if total_routed else 0.0
    imbalance = (max(routed) / (total_routed / nodes)) if total_routed else 0.0

    return {
        "policy": policy,
        "scenario": scenario,
        "seed": seed,
        "trace_digest": digest,
        "arrivals": arrivals,
        "completed": completed,
        "dropped": dropped,
        "in_system": in_system,
        "retries": retries,
        "migrations": migrations,
        "escapes": escapes,
        "mean_latency": round(mean_latency, 4),
        "p95_latency": p95_latency,
        "max_share": round(max_share, 4),
        "imbalance": round(imbalance, 4),
        "debris_peak": round(debris_peak, 4),
        "debris_final": round(sum(debris), 4),
        "goodput": round(completed / arrivals, 4) if arrivals else 0.0,
    }


_METRIC_KEYS = (
    "arrivals", "completed", "dropped", "in_system", "retries", "migrations",
    "escapes", "mean_latency", "p95_latency", "max_share", "imbalance",
    "debris_peak", "debris_final", "goodput",
)


def _seed_list(seeds):
    if isinstance(seeds, int):
        if seeds < 1:
            raise ValueError("seeds must be >= 1")
        return list(range(1, seeds + 1))
    seed_list = list(seeds)
    if not seed_list:
        raise ValueError("seeds must not be empty")
    return seed_list


def run_benchmark(seeds=5, scenarios=SCENARIOS, policies=POLICIES):
    """Mean metrics per scenario/policy over seeds. JSON-serialisable.

    ``seeds`` is either a count (seeds 1..n) or an iterable of seed values.
    Every policy in a scenario/seed cell runs on the identical trace; the
    per-seed trace digests are included so that can be checked, not trusted.
    """
    seed_list = _seed_list(seeds)
    for scenario in scenarios:
        _check("scenario", scenario, SCENARIOS)
    for policy in policies:
        _check("policy", policy, POLICIES)

    results = {}
    for scenario in scenarios:
        traces = {seed: generate_trace(scenario, seed) for seed in seed_list}
        per_policy = {}
        for policy in policies:
            runs = [
                simulate(policy, scenario, seed, trace=traces[seed])
                for seed in seed_list
            ]
            per_policy[policy] = {
                key: round(sum(run[key] for run in runs) / len(runs), 4)
                for key in _METRIC_KEYS
            }
        results[scenario] = {
            "trace_digests": {str(seed): traces[seed][1] for seed in seed_list},
            "policies": per_policy,
        }
    return {
        "seeds": seed_list,
        "ticks": TICKS,
        "nodes": NODES,
        "scenarios": results,
    }


def run_demo(seed=1):
    """One-seed summary across scenarios: every policy, headline metrics."""
    scenarios = {}
    for scenario in SCENARIOS:
        trace = generate_trace(scenario, seed)
        scenarios[scenario] = {
            policy: simulate(policy, scenario, seed, trace=trace)
            for policy in POLICIES
        }
    return {"seed": seed, "ticks": TICKS, "nodes": NODES, "scenarios": scenarios}
