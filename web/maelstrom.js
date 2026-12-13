"use strict";
/* Maelstrom Protocol — qualitative in-browser simulation.
   Mirrors the core rules (attraction, debris, escape shedding) for
   visualisation only; it is not the Python benchmark. The arrival trace
   is generated once per (seed, scenario) and replayed identically under
   every routing policy. */
(function () {
  var SEED = 20261213, NODES = 8, SERVICE = 2, QUEUE_CAP = 16, TICKS = 900;
  var EDGE_CAP = 7, ESCAPE_DEPTH = 18, ESCAPE_COOLDOWN = 28;

  var POLICIES = {
    balanced: "Balanced: every request goes to the least-loaded node. No affinity, no vortex — and no cache warmth either.",
    maelstrom: "Maelstrom: naive affinity. Requests that want the hot node go there, and its depth pulls in others. No escape.",
    edge: "Edge-riding: use the hot node's warmth only while its queue is short; shed to the least-loaded node beyond that.",
    escape: "Escape: edge-riding plus escape velocity — past a depth threshold it sheds queued work away and circuit-breaks retries for a cooldown."
  };
  var SCENARIOS = {
    calm:     { note: "Calm: light load, little affinity. Every policy should cope.", rate: 7,  affinity: 0.15, retry: 0.25, debris: 0 },
    hot:      { note: "Hot partition: one key suddenly popular — most requests want the same node.", rate: 9, affinity: 0.65, retry: 0.45, debris: 0 },
    retry:    { note: "Retry storm: dropped work mostly comes back, and comes back to the hot node.", rate: 9, affinity: 0.55, retry: 0.85, debris: 0 },
    debris:   { note: "Debris field: the hot node starts buried in old failed/retried work that attracts more.", rate: 8, affinity: 0.35, retry: 0.5, debris: 18, queue: 10 },
    shifting: { note: "Shifting vortex: the hot spot moves to a new node every 90 ticks.", rate: 9, affinity: 0.6, retry: 0.45, debris: 0 },
    overload: { note: "Overload: arrivals exceed total capacity. Nobody wins; the question is who loses least.", rate: 19, affinity: 0.4, retry: 0.4, debris: 0 }
  };

  function rng(seed) { // mulberry32 — deterministic
    var a = seed >>> 0;
    return function () {
      a |= 0; a = (a + 0x6D2B79F5) | 0;
      var t = Math.imul(a ^ (a >>> 15), 1 | a);
      t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
      return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
    };
  }

  var policy = "maelstrom", scenario = "hot";
  var trace = [], nodes = [], particles = [], pendingRetries = [];
  var tick = 0, arrivals = 0, completed = 0, dropped = 0, retries = 0, shed = 0;
  var cooldown = 0, loops = 0, paused = false, retryRand = rng(SEED ^ 0x9e37), routed = [];
  var reduceMotion = window.matchMedia("(prefers-reduced-motion: reduce)").matches;

  function hotIndex(t) {
    return scenario === "shifting" ? Math.floor(t / 90) % NODES : 2;
  }

  function buildTrace() {
    var rand = rng(SEED), sc = SCENARIOS[scenario];
    trace = [];
    for (var t = 0; t < TICKS; t++) {
      var count = Math.max(0, Math.round(sc.rate + (rand() + rand() + rand() - 1.5) * 3));
      var batch = [];
      for (var i = 0; i < count; i++) {
        batch.push({ wantHot: rand() < sc.affinity, pref: Math.floor(rand() * NODES),
                     pull: rand(), angle: rand() * Math.PI * 2 });
      }
      trace.push(batch);
    }
  }

  function reset() {
    buildTrace();
    retryRand = rng(SEED ^ 0x9e37);
    nodes = [];
    for (var i = 0; i < NODES; i++) nodes.push({ queue: 0, debris: 0 });
    nodes[hotIndex(0)].debris = SCENARIOS[scenario].debris;
    nodes[hotIndex(0)].queue = SCENARIOS[scenario].queue || 0;
    particles = []; pendingRetries = []; routed = nodes.map(function () { return 0; });
    tick = 0; arrivals = 0; completed = 0; dropped = 0; retries = 0; shed = 0; cooldown = 0;
    syncButtons(); updateCounters(true); render(0);
  }

  function depth(i) { return nodes[i].queue + nodes[i].debris; }
  function leastLoaded(excludeHot) {
    var best = -1;
    for (var k = 0; k < NODES; k++) { // rotating tie-break, no first-node bias
      var i = (tick + k) % NODES;
      if (excludeHot && i === hotIndex(tick)) continue;
      if (best < 0 || depth(i) < depth(best)) best = i;
    }
    return best;
  }

  function route(req) {
    var hot = hotIndex(tick);
    if (policy === "balanced") return leastLoaded(false);
    if (policy === "maelstrom") {
      if (req.wantHot) return hot;
      var pull = depth(hot) / (depth(hot) + 8); // attraction grows with depth
      return req.pull < pull * 0.85 ? hot : req.pref;
    }
    if (policy === "escape" && cooldown > 0) return leastLoaded(true);
    // edge-riding (and escape outside cooldown)
    if (req.wantHot && nodes[hot].queue < EDGE_CAP) return hot;
    return leastLoaded(false);
  }

  function admit(req, isRetry) {
    var target = route(req);
    if (!isRetry) routed[target]++;
    spawnParticle(req, target);
    if (nodes[target].queue >= QUEUE_CAP) {
      if (!isRetry) dropped++; // a retry failing again is debris, not a new drop
      nodes[target].debris = Math.min(48, nodes[target].debris + 1); // debris attracts
      var circuitBroken = policy === "escape" && cooldown > 0;
      if (!circuitBroken && retryRand() < SCENARIOS[scenario].retry) {
        retries++;
        pendingRetries.push({ at: tick + 3, req: { wantHot: true, pref: target, pull: retryRand(), angle: req.angle } });
      }
    } else {
      nodes[target].queue++;
    }
    return target;
  }

  function step() {
    if (tick >= TICKS) { loops++; reset(); return; }
    var hot = hotIndex(tick);

    // Escape velocity: shed + circuit-break once the vortex is deep enough.
    if (policy === "escape" && cooldown === 0 && depth(hot) >= ESCAPE_DEPTH) {
      cooldown = ESCAPE_COOLDOWN;
      var move = Math.min(6, nodes[hot].queue);
      for (var s = 0; s < move; s++) {
        var dest = leastLoaded(true);
        if (nodes[dest].queue < QUEUE_CAP) { nodes[hot].queue--; nodes[dest].queue++; shed++; }
      }
    }
    if (cooldown > 0) cooldown--;

    var batch = trace[tick];
    arrivals += batch.length;
    batch.forEach(function (req) { admit(req, false); });
    pendingRetries = pendingRetries.filter(function (r) {
      if (r.at <= tick) { admit(r.req, true); return false; }
      return true;
    });

    for (var i = 0; i < NODES; i++) {
      var cap = nodes[i].debris > 10 ? SERVICE - 1 : SERVICE; // debris slows service
      var done = Math.min(cap, nodes[i].queue);
      nodes[i].queue -= done; completed += done;
      // Debris decays slowly; during escape cooldown the hot node clears fast.
      if (i === hot && cooldown > 0) nodes[i].debris = Math.max(0, nodes[i].debris - 2);
      else nodes[i].debris = Math.max(0, nodes[i].debris - Math.ceil(nodes[i].debris * 0.02) - (tick % 3 === 0 ? 1 : 0));
    }
    tick++;
    updateCounters();
  }

  function totals() {
    var q = 0, d = 0, max = 0, total = 0;
    nodes.forEach(function (n) { q += n.queue; d += n.debris; });
    routed.forEach(function (r) { total += r; max = Math.max(max, r); });
    return { queued: q, debris: d, share: total ? max / total : 0 };
  }

  var el = {};
  ["loading","vortex","status","c-completed","c-dropped","c-debris","c-share",
   "c-arrivals","c-tick","policy-note","scenario-note","pause","restart","reduce-motion"]
   .forEach(function (id) { el[id] = document.getElementById(id); });

  function updateCounters(force) {
    if (!el.status) return;
    var t = totals(), hot = hotIndex(Math.min(tick, TICKS - 1));
    el["c-completed"].textContent = completed;
    el["c-dropped"].textContent = dropped;
    el["c-debris"].textContent = t.debris;
    el["c-share"].textContent = Math.round(t.share * 100) + "%";
    el["c-arrivals"].textContent = arrivals;
    el["c-tick"].textContent = tick;
    if (force || tick < 16 || tick % 8 === 0 || cooldown === ESCAPE_COOLDOWN - 1) {
      var msg;
      if (policy === "escape" && cooldown > 0)
        msg = "Escaping: shedding load off node " + (hot + 1) + " and circuit-breaking retries (" + cooldown + " ticks left). Shed so far: " + shed + ".";
      else if (t.share >= 0.55)
        msg = "Vortex: node " + (hot + 1) + " took " + Math.round(t.share * 100) + "% of routed work, depth now " + depth(hot) + " (queue + debris).";
      else if (t.share >= 0.28)
        msg = "Edge of the vortex: busiest node took " + Math.round(t.share * 100) + "% of routed work; debris total " + t.debris + ".";
      else
        msg = "Calm water: busiest node took " + Math.round(t.share * 100) + "% of routed work (even would be about 13%).";
      el.status.textContent = msg + (loops ? " Trace loop " + (loops + 1) + "." : "");
    }
  }

  /* ---------- drawing ---------- */
  var ctx = el.vortex.getContext("2d");
  function nodePos(i, w, h) {
    var a = (i / NODES) * Math.PI * 2 - Math.PI / 2;
    return { x: w / 2 + Math.cos(a) * w * 0.36, y: h / 2 + Math.sin(a) * h * 0.36 };
  }
  function spawnParticle(req, target) {
    if (particles.length > 220) return;
    particles.push({ angle: req.angle, target: target, t: reduceMotion ? 1 : 0,
                     speed: 0.02 + req.pull * 0.02, wantHot: req.wantHot });
  }
  function render(now) {
    var w = el.vortex.width, h = el.vortex.height, hot = hotIndex(Math.min(tick, TICKS - 1));
    ctx.clearRect(0, 0, w, h);
    // Spiral vortex at the centre.
    var rot = reduceMotion ? 0 : now / 1400;
    ctx.strokeStyle = "rgba(79,179,169,0.55)"; ctx.lineWidth = 2;
    for (var arm = 0; arm < 3; arm++) {
      ctx.beginPath();
      for (var s = 0; s <= 60; s++) {
        var f = s / 60, ang = rot + arm * (Math.PI * 2 / 3) + f * Math.PI * 2.6;
        var r = 8 + f * Math.min(w, h) * 0.30;
        var x = w / 2 + Math.cos(ang) * r, y = h / 2 + Math.sin(ang) * r * 0.82;
        s === 0 ? ctx.moveTo(x, y) : ctx.lineTo(x, y);
      }
      ctx.stroke();
    }
    // Debris orbiting the hot node.
    var hp = nodePos(hot, w, h), specks = Math.min(60, nodes[hot].debris * 3);
    ctx.fillStyle = "#9aa39c";
    for (var d = 0; d < specks; d++) {
      var da = (reduceMotion ? 0 : now / 500) + d * 2.39996;
      var dr = 30 + (d % 5) * 7;
      ctx.beginPath();
      ctx.arc(hp.x + Math.cos(da) * dr, hp.y + Math.sin(da) * dr * 0.8, 2.2, 0, 7);
      ctx.fill();
    }
    // Particles, pulled toward the centre/hot node on curved paths.
    particles = particles.filter(function (p) { return p.t <= 1; });
    particles.forEach(function (p) {
      if (!reduceMotion) p.t += p.speed;
      var tp = nodePos(p.target, w, h);
      var sx = w / 2 + Math.cos(p.angle) * w * 0.48, sy = h / 2 + Math.sin(p.angle) * h * 0.48;
      var pull = p.target === hot ? 0.55 : 0.18;
      var cx = (sx + tp.x) / 2 + (w / 2 - (sx + tp.x) / 2) * pull;
      var cy = (sy + tp.y) / 2 + (h / 2 - (sy + tp.y) / 2) * pull;
      var t = Math.min(1, p.t), u = 1 - t;
      var x = u * u * sx + 2 * u * t * cx + t * t * tp.x;
      var y = u * u * sy + 2 * u * t * cy + t * t * tp.y;
      ctx.fillStyle = p.target === hot ? "#e8b34b" : "#cfe6dd";
      ctx.beginPath(); ctx.arc(x, y, 3, 0, 7); ctx.fill();
    });
    // Nodes.
    for (var i = 0; i < NODES; i++) {
      var pos = nodePos(i, w, h), r = 17 + Math.min(15, depth(i) * 0.6);
      ctx.beginPath(); ctx.arc(pos.x, pos.y, r, 0, 7);
      ctx.fillStyle = i === hot ? "#e8b34b" : "#173b42"; ctx.fill();
      ctx.strokeStyle = i === hot ? "#f4cd7d" : "#4fb3a9"; ctx.lineWidth = 2; ctx.stroke();
      ctx.fillStyle = i === hot ? "#1c1607" : "#eef3ec";
      ctx.font = "bold 13px system-ui, sans-serif"; ctx.textAlign = "center";
      ctx.fillText(String(nodes[i].queue), pos.x, pos.y + 1);
      ctx.font = "11px system-ui, sans-serif";
      ctx.fillStyle = "#a9bcb4";
      ctx.fillText("node " + (i + 1) + (i === hot ? " · hot" : "") +
        (nodes[i].debris ? " · debris " + nodes[i].debris : ""), pos.x, pos.y + r + 15);
    }
  }

  /* ---------- controls ---------- */
  function syncButtons() {
    document.querySelectorAll("[data-policy]").forEach(function (b) {
      b.setAttribute("aria-pressed", String(b.dataset.policy === policy));
    });
    document.querySelectorAll("[data-scenario]").forEach(function (b) {
      b.setAttribute("aria-pressed", String(b.dataset.scenario === scenario));
    });
    el["policy-note"].textContent = POLICIES[policy];
    el["scenario-note"].textContent = SCENARIOS[scenario].note;
  }
  document.querySelectorAll("[data-policy]").forEach(function (b) {
    b.addEventListener("click", function () { policy = b.dataset.policy; loops = 0; reset(); });
  });
  document.querySelectorAll("[data-scenario]").forEach(function (b) {
    b.addEventListener("click", function () { scenario = b.dataset.scenario; loops = 0; reset(); });
  });
  function setPaused(v) {
    paused = v;
    el.pause.textContent = paused ? "Play" : "Pause";
    el.pause.setAttribute("aria-pressed", String(paused));
  }
  el.pause.addEventListener("click", function () { setPaused(!paused); });
  el.restart.addEventListener("click", function () { loops = 0; reset(); });
  el["reduce-motion"].checked = reduceMotion;
  el["reduce-motion"].addEventListener("change", function () {
    reduceMotion = el["reduce-motion"].checked;
    if (reduceMotion) particles.forEach(function (p) { p.t = 1; });
    render(0);
  });
  document.addEventListener("keydown", function (e) {
    if (e.metaKey || e.ctrlKey || e.altKey) return;
    var keys = ["balanced", "maelstrom", "edge", "escape"];
    if (e.key >= "1" && e.key <= "4") { policy = keys[Number(e.key) - 1]; loops = 0; reset(); }
    else if (e.key === "r" || e.key === "R") { loops = 0; reset(); }
    else if (e.key === " " && !/BUTTON|INPUT/.test(document.activeElement.tagName)) {
      e.preventDefault(); setPaused(!paused);
    }
  });

  /* ---------- main loop ---------- */
  var last = 0, acc = 0;
  function frame(now) {
    if (!last) last = now;
    acc += now - last; last = now;
    if (!paused) {
      while (acc >= 110) { step(); acc -= 110; }
    } else acc = 0;
    render(now);
    requestAnimationFrame(frame);
  }
  reset(); updateCounters();
  requestAnimationFrame(function (now) {
    el.loading.classList.add("done");
    frame(now);
  });

  // Small read-only hook so headless checks can verify state in words.
  window.__maelstrom = {
    state: function () {
      var t = totals();
      return { policy: policy, scenario: scenario, tick: tick, arrivals: arrivals,
               completed: completed, dropped: dropped, retries: retries, shed: shed,
               debris: t.debris, share: t.share, cooldown: cooldown,
               status: el.status.textContent };
    },
    step: function (n) { for (var i = 0; i < (n || 1); i++) step(); render(0); }
  };
})();
