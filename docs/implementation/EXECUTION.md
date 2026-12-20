# Local agent execution guide

Use this as the entry point for implementing Strata Gateway. Read the [design contract](DESIGN.md) before editing. Keep [REVIEW-TRACKER.md](../review/REVIEW-TRACKER.md) as the only review status list. Keep phase gates in [Strata-Gateway-Plan.md](../../Strata-Gateway-Plan.md).

## Operating instructions

Work autonomously through the next eligible item. Do not ask for a routine continuation. At each restart read the latest evidence and inspect the actual working tree. Never assume earlier test counts or an earlier agent's DONE status are current. Preserve unrelated edits, including untracked files. Do not commit, push, alter real gateway.json, change machine permissions, modify ingress or interrupt real inference as part of local development.

Run from the repository root in PowerShell. Use the existing virtual environment.

```powershell
git rev-parse --short HEAD
git status --short
$python = '.\.venv\Scripts\python.exe'
& $python --version
& $python -m pytest -q -W error::DeprecationWarning
```

Capture exit status and failing test names. If pytest cannot write its cache, repeat with -p no:cacheprovider and retain both runs. The previous review saw two ProgramData lock permission failures and one listener connection failure. Reproduce independently. Inject temporary lock paths in tests only, including subprocesses. Keep a separate authorized machine-wide lock test. Capture startup exceptions and wait on readiness with a deadline instead of sleeping a fixed time.

### Required cycle for every ID

1. Read the exact tracker acceptance text and linked plan gate. Record ACTIVE, revision, dirty files and baseline. Choose one failing behavior. If it already works, run the missing acceptance checks before editing.
2. Add the smallest deterministic regression test. Confirm the intended failure. For review-only work record the inspection evidence. Never weaken existing assertions to obtain a pass.
3. Make the smallest complete change in the owner modules. Include schema, CLI, documentation and compatibility coverage when behavior changes. Use synthetic secrets and disposable mock workers on loopback.
4. Run the focused tests below, then the full baseline command. Record results immediately, including failures and skips. Inspect git diff --check, git diff --stat and untracked changes. Review newly created files separately.
5. Mark VERIFY while evidence is incomplete. Mark DONE only when all criteria pass. Use BLOCKED for an unavailable dependency and DISPUTED for contradictory requirements. Record the specific next action and continue independent work. Reopen regressions.
6. Update the matching plan checkbox and gate only when fully proven. A skipped platform or missing live check stays open. Never advance a release gate on mock evidence alone.

## Work order and exit tests

Run each listed test group with the command pattern below. Add focused test cases where coverage is absent. Do not assume a module's current tests cover the entire row.

```powershell
& $python -m pytest -q -W error::DeprecationWarning tests/test_auth.py tests/test_config.py
```

| Order and IDs | Test files under tests/ | Required evidence before closure |
|---|---|---|
| 1 · P0.4 | test_auth.py, test_config.py | Same direct peer with varied forwarding headers stays in one bucket. Configured ingress distinguishes clients. Expiry, 429, live limit changes, bounded state and private responsiveness pass. |
| 2 · P0.5 | test_registry.py, test_proxy.py | Pause after discovery of A, switch worker to B, resume admission. Verify 409, zero generation on B, refreshed discovery and unchanged direct clients. Require real worker evidence for the atomic guard. |
| 3 · P0.6 | test_ids.py, test_registry.py, test_dashboard.py, test_auth.py | Seed private host and path labels. Verify no accidental disclosure across every public surface. Route duplicate model names correctly. Repeat after restart and owner-key rotation. |
| 4 · P0.1–P0.3 regression | test_reload.py, test_registry.py, test_metrics.py, test_auth.py | Inject apply failure, late probe and delayed metrics from replaced worker. Verify rollback, key isolation, session expiry, logout and rotation. Retest after access changes. |
| 5 · P1.4.1–P1.4.5 | test_cli.py, test_locking.py, test_config.py | Reproduce the tracker's missing-file procedure in a temporary working directory. Verify interactive save-to-start, unattended exit 2, duplicate exit, online/offline commands, alias conflicts, removal, re-registration, clean JSON, concurrent edits and interrupted writes. |
| 6 · P1.1, P1.2, P1.12 | test_proxy.py | Fragment success and error bodies, exceed bounds, split SSE at every byte boundary, send literal terminal text, invalid media type, tools, usage and truncation. Verify exact output, one dispatch and cancellation. |
| 7 · P1.6, P1.8, P2.4 | test_registry.py, test_reload.py, test_config.py | Fail status with valid models, recover, remove all during probes and add again. Cover anonymous and keyed workers, path prefixes, TLS, LAN and tailnet where available. |
| 8 · P1.3, P1.7, P2.5 | test_auth.py, test_cli.py, test_config.py, test_reload.py | Apply the listener decision gate below. Run the full route matrix, expired sessions, invalid bearer with valid cookie, successful and rejected rotation, and legacy public-only isolation. |
| 9 · P1.9, P1.5 | test_metrics.py, test_dashboard.py | Run numerical examples in DESIGN.md, resets and stale samples. Compare prefill, decode and idle with both native monitors. Switch servers mid-request. Prove no worker requests from the browser and no viewer-driven sampling. |
| 10 · P1.10, P1.11 | test_auth.py, test_dashboard.py, test_proxy.py | Test initial snapshot, deltas, slow viewer coalescing, disconnect cleanup, global limits, malformed paths, methods, CSP, redaction and staging ingress. |
| 11 · P2.1–P2.3 | test_cli.py, test_locking.py, test_proxy.py, test_metrics.py | Measure cold CLI imports, memory and latency. Test simultaneous starts, crash recovery, denied lock access and aggregate buffering under concurrent large bodies. Retain exit-code conflict until resolved. |
| 12 · V1–V4 | Entire suite and live records | Complete the release protocol below. Reconcile the plan, AGENTS.md, README, installation, example JSON and CLI help. Verify the example using the actual validator. |

### Listener decision gate

P1.7 is the recorded owner direction for new installs. The two-listener constraint remains in the repository instructions. Until reconciled, retain the existing runtime default and document the outstanding decision. Do not use this guide to override AGENTS.md. Once consistent, implement the following as one coordinated change.

| Input | Expected sockets and test |
|---|---|
| New setup, gateway port 8981 | Only 8981. No second port prompt or implicit bind. |
| Explicit legacy ports 8080 and 8085 | Both open. Owner credentials never unlock 8085 or enable generation there. |
| Invalid 80081, duplicate ports, boolean or null | Reject before binding. Interactive wizard retries. |
| Live change to port, bind or mode | Current sockets unchanged. Private restart warning. Restart activates chosen mode. |
| Invalid live candidate | Last valid routes, keys and sockets remain in effect. |

Use isolated sockets and inspect the app's own bound sockets. A connection to another process on 8085 is not evidence of an extra gateway listener.

## Release protocol

**Local checkpoint.** Start from a temporary config and two independent mock workers advertising the same model ID. Confirm both stable IDs through discovery. Send one JSON and one streaming tool request to different IDs. Verify receiving-worker traces, then simulate outage, recovery and model change. Confirm dashboard refresh and no public secret leakage. Record initial boot separately from release.

**V1 and V2.** Repeat the full suite. Inspect tools/bench_reload.py for isolation before running the following from the root.

```powershell
& $python tools/bench_reload.py --cycles 1000 --verbose
```

Validate alternating valid and invalid edits. Record process RSS, peak memory, CPU, handles, connections, threads, tasks and startup/reload times before and after. On the 32 GB Windows host measure 10 minutes idle after warm-up with two workers, then one hour with two generations and five viewers. Include 32 viewers, slow readers, excess attempts, reconnects and repeated registration/removal. Apply plan targets of at most 100 MiB idle, 150 MiB normal p95, 256 MiB peak, mean idle CPU below 1% of host capacity, zero inference GPU allocation and one active sample per second. Record actuals, sampling method and limitations.

**V3 and V4.** When authorized for live work, inventory both machines and existing Serve/Funnel mappings first. Preserve unrelated routes. Back up provider settings, gateway config, mappings and affected packages privately. Keep direct endpoints operational. Use a separate OpenCode provider. Verify remote client and remote worker connectivity, denied access, unloaded and disconnected captures, busy state, receiver traces, completed tool conversation, two native timing comparisons and recovery. Use sanitized fixtures. Do not unload an active user's model to complete a test.

Fill all eight Phase 7 rows with dated artifacts, commands and outcomes. Include clean installation and dependency inspection. Keep daily traffic unchanged until every gate passes. For rollback disable only the new public exposure, restore the prior provider and mappings, stop the gateway and verify direct inference on both workers. Record rollback evidence.

## Evidence and handoff

Append one row per attempt to the existing evidence log using its seven columns. Preserve earlier failures. Never paste credentials, private addresses, user content or raw production logs.

| Date and agent | ID | Revision and platform | Changed files | Command or procedure | Observed result | Remaining work |
|---|---|---|---|---|---|---|
| YYYY-MM-DD / agent | ID | SHA, dirty state, OS, Python | Relative paths | Exact sanitized command | Exit code, passed, failed, skipped, measured values | Specific dependency or next test |

End each handoff with counts by status, unresolved IDs, next executable action, files changed and release risks. If the next step is independent and authorized, perform it before ending the session.
