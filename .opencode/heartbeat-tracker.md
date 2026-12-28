# Heartbeat Task Tracker

## 2026-12-28 — refresh `/v1/models` after a Strata model swap

- [x] Inspect the current discovery/cache lifecycle and reproduction coverage
- [x] Identify the current design gap: `/v1/models` serves the cached snapshot
  while periodic discovery is fixed-rate and not yet adaptive per server
- [x] Root cause found and reproduced (scratch test, since removed):
  `Registry._merge`'s retention branch discarded the FRESH routes a probe had
  just proved whenever the optional `/status` answered 401/403 after prior
  knowledge existed — stale model A re-won every discovery cycle. The
  normal restart/unload/replace paths already converged; only the
  monitoring-auth-anomaly path pinned the stale catalog.
- [x] Implement the smallest safe refresh/invalidation fix
  - `gateway/registry.py::_merge`: discovery is the authority for routes —
    fresh routes replace retained ones when this probe's discovery succeeded;
    failed discovery keeps the retained catalog exactly as before
    (transient-failure retention unchanged).
  - `gateway/registry.py`: generation-tagged in-flight probe map —
    `probe_all` and `_refresh` join the same-generation in-flight probe of a
    server (never two overlapping catalog probes per worker; a different
    generation is never joined, P0.2), joins shielded, `stop()` cancels and
    drains. Discovery interval preserved (owner decision); `GET /v1/models`
    still serves the snapshot with zero network wait.
- [x] Add regression tests for changing the worker's reported model (5 new)
  - registry: monitoring-anomaly A→B freshness + recovery; same-origin
    restart A → outage (last-known retained) → B; non-overlapping probes
    (discovery joins a held refresh; five-trigger burst = one probe).
  - private listener (`tests/test_proxy.py`): catalog A through the outage,
    one refresh → B in list+detail+admission, stale detail 404, reads never
    probe, anonymous catalog still 401.
  - single-port (`tests/test_dialects.py`): anonymous discovery open and
    fresh after one coalesced refresh, reads never probe, anonymous
    inference still 401.
- [x] Run focused and full strict validation
  - focused registry/proxy/dialects: **138 passed**
  - full strict (`-W error::DeprecationWarning -p no:cacheprovider`):
    **567 passed, 0 failed, 0 skipped in 127.01 s**
  - `git diff --check`: clean (LF/CRLF notices only)
- [x] Review the final diff, production-file boundaries, and remaining
  limitations — source changes limited to `gateway/registry.py`; test
  helpers in `tests/conftest.py`; no commits, no live Strata writes, no
  production config/state/secret changes; scratch file removed
- [x] Report the result and working-tree state

## 2026-12-28 — adaptive per-server discovery (DESIGN section 3)

Owner directive: implement the FULL best-practice discovery optimization,
not only the stale-catalog fix. Items are checked only where a test proves
them.

- [x] Inspect the baseline fix and its tests before editing (stale-catalog
  regressions and the overlap test pass unchanged after the rewrite)
- [x] Per-server adaptive discovery state — `_DiscoveryState` in
  `gateway/registry.py`: `next_probe_at`, `last_attempt`, `last_success`,
  `consecutive_failures`, `stale`, `identities`, `in_flight`; recorded
  exactly once per single-flight probe from its completion callback.
  Proven by `test_healthy_worker_skips_the_old_fixed_poll_rate` (full
  state recorded) and the outcome assertions in the other schedule tests.
- [x] Healthy workers probe longer than the fixed 10 s rate, with
  configurable minimum/maximum — default 3× base = 30 s, clamped into
  [`discovery_interval_seconds`, `discovery_max_interval_seconds`].
  Proven by the same test: ticks at 10/20/29 s probe nothing, the tick at
  30 s probes exactly once; `test_adaptive_discovery_bounds` proves the
  config defaults and the max<base rejection.
- [x] Exponential backoff with bounded limits — base doubling capped at the
  maximum (10→20→40→80→160→300 s). Proven by
  `test_failing_worker_backs_off_without_blocking_healthy` (gaps exactly
  10/20/40) and the cap sequence in
  `test_offline_worker_gets_slow_bounded_recovery_probes`.
- [x] Jitter against synchronized bursts — ±20 % (`DISCOVERY_JITTER`) from
  the injectable `Registry._random`, applied to healthy and backoff
  delays. Proven by `test_jitter_bounds_are_exact_and_deterministic`
  (pinned 0.8/1.0/1.2 exact; seeded source in-bounds and varied).
- [x] Offline workers leave normal discovery for slow bounded recovery
  probes — proven by `test_offline_worker_gets_slow_bounded_recovery_probes`
  (no probe before due, exactly one at due, complete catalog + schedule
  reset on recovery).
- [x] Recovery / model-identity mismatch triggers ONE immediate coalesced
  refresh — `_refresh_soon`/`_mark_stale` (flag + due immediately, cleared
  only by success). Proven by
  `test_identity_mismatch_triggers_one_immediate_coalesced_refresh`
  (mismatch → one probe shared with a concurrent tick, stale cleared,
  healthy cadence restored).
- [x] Single-flight refreshes; no overlapping probes or duplicate storms —
  `test_catalog_probes_of_one_server_never_overlap` extended: refresh +
  discovery round + stale due-tick = ONE probe, max concurrency 1.
- [x] Last-known catalog through transient failures; only complete
  successful responses publish — proven by
  `test_last_known_catalog_is_fully_replaced_after_recovery` (retained
  complete through three failing ticks, then wholesale replacement with
  list/detail/admission agreement) plus the earlier restart/anomaly tests.
- [x] `GET /v1/models` stays zero-network-wait and serves the coherent
  snapshot — unchanged code path; re-proven by the private/single-port
  tests (reads trigger zero probes) in the stale-catalog batch above.
- [x] Preserve route IDs, revision safety, auth, listeners, in-flight
  requests, no replay — no changes to `_merge` publication IDs, the
  generation guards (both periodic paths share the R1 guard), auth
  middleware or admission; the full strict suite covers all of it.
- [x] Run focused and full strict validation
  - focused registry/proxy/dialects/adaptive/config/redaction/reload:
    **253 passed**
  - full strict (`-W error::DeprecationWarning -p no:cacheprovider`):
    **576 passed, 0 failed, 0 skipped in 102.92 s**
  - `git diff --check`: clean (LF/CRLF notices only)
- [x] Update design/review evidence honestly — DESIGN §3 reconciled to the
  implemented schedule; REVIEW-TRACKER section + evidence row added
- [x] Report changed files, test counts, design decisions and limitations

Limitations recorded (not blockers): jitter span fixed at ±20 % (not
configurable); the loop's wake timer is captured before a hot reload
(reload re-probes everything itself); a refresh probe already in flight at
swap time may return the pre-swap catalog once (the next scheduled probe
corrects it); live two-worker confirmation stays open with the Phase 4/6
live work. No commits, no live Strata writes, production
`gateway.json`/`gateway.state.json`/secrets untouched.

## 2026-12-28 — adaptive discovery code/security review

- [x] Review configuration validation, scheduling, route publication,
  generation guards, task cancellation and secret/isolation boundaries
- [x] Run focused review suite: **211 passed**
- [x] Resolve review finding: different-generation probes can overlap because
  the in-flight map replaces an old-generation task without cancelling and
  draining it; `stop()` only drains the currently registered task — FIXED:
  a newer generation's caller cancels and drains the obsolete probe before
  starting its own (re-checking the map, so never two probes and never an
  orphan); an obsolete caller joins the replacement's fresh probe.
  Proven by `test_hot_replacement_drains_obsolete_probe_before_new_one`
  (events `start-1, cancelled-1, start-2`, max concurrency 1) and
  `test_stop_drains_every_probe_across_generations` (stop drains refresh
  then probe, both maps empty, rounds complete, never hangs).
- [x] Resolve review finding: each `_refresh_soon()` trigger creates a waiting
  task even when a refresh is already pending; add a refresh-task single-flight
  guard to prevent task amplification under repeated identity failures —
  FIXED: per-server `_refresh_tasks` map (`_start_refresh`/
  `_refresh_forgotten`, self-clearing on success/failure/cancellation/
  generation change), shielded join in `refresh()`, `stop()` cancels and
  drains every refresh, post-`stop()` starts refused. Proven by
  `test_repeated_refresh_triggers_share_one_task_and_publication` (10
  triggers → one coroutine, one probe, one publication; cancellation
  cleans the guard; stop drains with no extra publication).
- [x] Add documentation for the new discovery interval fields to
  `docs/installation.md` — both keys in the field table (defaults, bounds,
  max<base rejection) plus an **Adaptive discovery** paragraph (cadence,
  backoff sequence, offline recovery, retention, jitter, coalesced refresh,
  zero-wait reads, hot-reload scope).
- [x] Re-run the full strict suite after review fixes — focused
  registry/adaptive/config: **135 passed**; full strict:
  **579 passed, 0 failed, 0 skipped in 125.03 s**; `git diff --check`
  clean (LF/CRLF notices only). No commits, no live Strata writes,
  production config/state/secrets untouched.
