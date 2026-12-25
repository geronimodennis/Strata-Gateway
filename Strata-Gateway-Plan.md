# Strata Gateway — implementation and release plan

**Target** — One OpenAI-compatible endpoint for OpenCode and one dashboard for independently running Strata servers on Windows, locally or across Tailscale. All eight capabilities below are required for release. An early working demo is a development checkpoint only.

**Status** — In progress. The Strata checkout was inspected 2026-12-16/17 and the backend contract is recorded in `docs/phase1-backend-contract.md` (upstream revision `51c71e19b53e8628e2c54809a497d2d75525a7c5`, live fleet `mf` and `ally`, engine 0.1.80; no engine rebuild needed). Command names and API route names below remain design targets where they differ from the implementation; recorded deviations are noted inline. Remaining Phase 1 records: per-machine Terminal build version, remote hardware inventory, and unloaded-model/disconnected-client repeats against a real server.

## Deployment and access policy

Use one private gateway base URL for OpenCode and a separate public HTTPS listener for anonymous visitors. Both use the same in-memory model directory and metrics. The public listener is read-only. No public visitor needs a key or a Tailscale account. Anyone can observe model availability, activity patterns and speeds.

**Superseded by P1.7 (owner direction, implemented):** new configurations use a SINGLE listener by default. `public_read_only_port` is omitted, and the same endpoint serves public monitoring (anonymous, server-side rate-limited) and the authenticated admin + inference surface (owner bearer key or an unlocked browser session; authorization is decided server-side per request, generation requires the bearer key). An explicitly configured `public_read_only_port` selects the legacy dual-listener deployment described below, unchanged. The remainder of this section describes the legacy architecture and still governs dual-mode deployments; single-port behaviour, the route matrix and the migration notes are recorded in `docs/implementation/DESIGN.md` and the tracker's P1.7 item.

| Audience | Allowed access |
| --- | --- |
| Public | GET /dashboard, its bundled static assets, GET /v1/models, GET /health, GET /gateway/public/metrics and GET /gateway/public/events |
| Admin (owner) | On the private listener, one gateway API key unlocks generation via POST /v1/chat/completions, detailed GET /gateway/status and the full native monitor. Manage processes locally. |

Public and Admin are the only access levels. No account creation, user database, passwords or role assignment. Private describes network reachability only. Anyone holding the key with private access has full Admin privileges.

**Owner key configuration**

Only the owner edits the top-level `api_key` in the local `gateway.json`. The sample leaves it empty. Reject missing, empty or duplicate key fields before serving requests. No environment or command-line override, fallback key, dashboard key management, remote configuration writes or key export. The unlock form only verifies the supplied key.

Give the owner write access and the gateway service read-only access to the file and its directory. Keep the real configuration out of source control, logs, diagnostics and public assets. Test that even an authenticated Admin cannot change the key over HTTP.

To rotate, stop the gateway, replace the key in the file and restart the gateway. Discard all sessions and close streams on shutdown. Verify the old key and prior sessions fail, then update OpenCode and verify the new key works. If the host may be compromised, secure it before installing a replacement key.

**Config hot reload (implemented)** — The gateway watches `gateway.json` natively (`ReadDirectoryChangesW` on Windows, `os.stat` polling fallback), debounces bursts by 500 ms, validates the entire file before applying, and atomically swaps the live config; on any failure the last known good config stays active and the problems are surfaced on the private admin dashboard and in the terminal with JSON path, line and column — never on the public listener. Owner-key rotation therefore applies live (the old key is invalidated immediately; per-request comparison against the live config), and backend set, aliases, monitoring interval and probe timeout changes apply without restart. Listener fields (`listen`, `port`, `public_read_only_port`) are flagged **Restart required** and never half-applied. The config file is never written back by the gateway. Stop/edit/restart remains the conservative rotation procedure. See `gateway/reload.py`.

OpenCode sends the owner key as an Authorization Bearer token. On the private dashboard, select **Unlock Admin** and enter the same key. Validate it server-side over HTTPS or loopback, then issue a short-lived HttpOnly, SameSite=Strict session cookie (Secure on HTTPS). Clear the input immediately. Never persist the key in browser storage. Locking the dashboard, session expiry or key rotation invalidates the session and closes privileged streams. The public listener never accepts an unlock request.

Keep OpenCode on the private listener by default. The public website never forwards generation requests, even with a valid key. Verify the API used by the installed OpenCode provider in phase 1. If it requires another protocol, implement and test that route before sign-off. Reject unsupported paths, including unimplemented completions, responses and messages routes.

## Architecture

Add an optional `strata gateway --config gateway.json` command to Strata Terminal. Run it independently of inference so gateway restarts leave loaded models intact. Reuse Strata's HTTP, authentication and dashboard components where practical. No LiteLLM service, library or external model registry.

| Component | Responsibility |
| --- | --- |
| Server registry | Poll configured origins, verify model identities and publish immutable route snapshots. |
| Request handler | Authenticate, select one destination, forward requests and cancel disconnected streams. |
| Metrics collector | Read per-request phase counters from each Strata server and maintain bounded history. |
| Dashboard | Show live traffic, backend health and measured throughput from the same registry used for routing. |

[Strata API documentation](https://github.com/Niko1221/Strata/blob/main/docs/DETAILS.md) describes a server that may ignore the requested model name. Verify routing at the receiving server. A successful answer alone cannot prove which model generated it.

**Single instance and CLI (implemented)** — Exactly one gateway server instance runs per machine, regardless of config path, working directory or account. Enforcement is a native OS file lock (`msvcrt.locking` on Windows, `fcntl.flock` elsewhere) on a fixed machine-wide path (`%ProgramData%\Strata-Gateway\gateway.lock`; `/tmp/strata-gateway.lock` on POSIX), taken before any component starts or the config loads. Ownership is decided by a live lock attempt, never by the lock file's existence; the OS releases the lock when the owning process dies, so abandoned locks need no cleanup. There is no silent fallback: a permission or filesystem failure is reported and the process exits. Exit codes: `0` normal stop, `2` config error, `3` another instance already running, `4` the lock itself could not be established. The lock descriptor is non-inheritable so children cannot keep it alive. Administrative CLI commands never take the instance lock; a `ConfigWriteLock` (same mechanism, per config file, `<config>.lock`) serializes admin writes to `gateway.json` and is independent of the instance lock. See `gateway/locking.py` and `gateway/__main__.py`.

## Phase 1 — Establish the backend contract

- [ ] Record the Git revision, Terminal build, engine version and hardware for every target machine. Identify CLI registration, the API handlers, the web UI and the engine timing source. *(Upstream revision, this host's hardware, CLI registration, API handlers, web UI and the timing source are recorded in `docs/phase1-environment.md` and `docs/phase1-backend-contract.md`; engine versions 0.1.80 verified on `mf` and `ally`. Remaining: per-machine Terminal build version and remote hardware inventory — see "Open items" in the contract doc.)*
- [ ] Capture authenticated model lists, health responses, tool calls, streaming events and timing records using synthetic prompts. Repeat with an unloaded model, a busy server and a disconnected client. *(Sanitized captures from two real tailnet servers are retained in `fixtures/mf/` and `fixtures/ally/` — endpoints, streaming/non-streaming completions, tool-call streams, `/status` and `/metrics` before/after, captured while both servers were busy, exercising the queued path. Remaining: unloaded-model and disconnected-client repeats against a real server; mock coverage exists.)*
- [x] Identify the exact point where prompt evaluation ends and generation begins. Confirm how each build counts cached tokens, speculative drafts and accepted tokens. Implement missing timing hooks before dashboard sign-off. *(Resolved in `docs/phase1-backend-contract.md`: `prompt_ms` ends prompt evaluation and `decode_ms` covers generation; `reused`/`cache_n`, `drafts_offered`/`drafts_accepted`/`draft_n` and `output_tokens`/`predicted_n` are natively reported; no engine rebuild is needed, so no timing hooks remain to implement.)*
- [ ] Build two controllable mock servers and retain sanitized fixtures. Use two real Strata instances for final acceptance, including one reached through Tailscale. *(Mock servers built — `gateway/mock_server.py`, factory with N independent instances, `/__control` API, mirrors the verified contract including ignored-model behavior; fixtures retained. Remaining: final acceptance runs on the two real instances.)*

## Phase 2 — Automatic discovery and server health

Proposed configuration. Only server origins and stable public labels are required for discovery. The remote address is illustrative. Secret fields name environment variables. Single-port mode (P1.7): `public_read_only_port` is omitted; an explicit value opts in to the legacy dual listeners.

```json
{
  "listen": "127.0.0.1",
  "port": 8080,
  "metrics_interval_seconds": 1,
  "history_seconds": 900,
  "public_requests_per_minute_per_ip": 120,
  "max_public_streams": 32,
  "max_streams_per_client_per_server": 0,
  "api_key": "",
  "discovery_interval_seconds": 10,
  "probe_timeout_seconds": 3,
  "servers": [
    {"name": "local", "origin": "http://127.0.0.1:8081"},
    {"name": "remote", "origin": "https://worker.example.ts.net", "api_key_env": "STRATA_REMOTE_KEY"}
  ]
}
```

*Owner decision (25 December 2026): the inference concurrency cap is enforced per client identity PER resolved backend server — the canonical key is `max_streams_per_client_per_server` (all models on one server share that server's bucket; the same model on different servers has independent buckets). The legacy key `max_streams_per_ip` is accepted as an alias when the canonical key is absent; specifying both is rejected. Zero remains unlimited at the gateway; Strata Serve owns admission. See `docs/review/REVIEW-TRACKER.md`.*

- [x] Validate unique server names, allowed origins, configured secrets and self-routing loops. Disable redirects. Reject invalid configuration without replacing the last valid registry. *(Implemented in `gateway/config.py` — duplicate-key rejection, unique names, origin normalization, env secrets, self-routing loop, unknown-key rejection; redirects disabled on every outbound request (`allow_redirects=False` in registry probes, metrics poll and proxy forwarding). Invalid configs never replace the live registry — proven by hot reload (last known good stays active) and `tests/test_config.py`.)*
- [x] Poll each origin's `GET /v1/models` concurrently on startup and every 10 seconds. Discover additions, removals and changes without restarting or manually listing model IDs. Accept only valid IDs. Preserve verified limits. *(Implemented in `gateway/registry.py` — concurrent probe loop, `discovery_interval_seconds` default 10, validated-ID acceptance, verified limits preserved; `tests/test_registry.py` covers add/remove/rename and the background loop.)*
- [x] Publish stable IDs such as `local--qwen4-iq3-s` and `remote--qwen4-iq3-s`. Use reversible escaping for reserved characters and reject collisions. Optional aliases must remain pinned to a specific server and model. *(Stable IDs, reversible escaping, injectivity and collision rejection implemented in `gateway/ids.py` with round-trip/escape/collision tests. Config-level optional aliases implemented: `models[].alias` in `gateway.json` (uniqueness validated), resolved and pinned by the registry (`gateway/registry.py::_alias_targets`, `tests/test_registry.py::test_alias_resolves_to_pinned_server_and_model`, alias collision retry in the CLI wizard, `tests/test_cli.py::test_add_model_alias_collision_retries`).)* *Superseded by P0.6 (18 December 2026): the readable escaped `server--model` scheme is retired — public IDs are now opaque HMAC tokens over a dedicated persistent secret (`gateway/ids.py`, `<config>.id-secret`), server-qualified and injective, shared by private routing and public discovery.* *Owner decision (21 December 2026): readable advertisement is restored in human-readable form — the catalog advertises `{model-name}-{server-display-name}-{computed-id}` by default (`gateway/ids.py::readable_model_id`); the secret-derived token (with the `m_` prefix stripped) stays the injective routing core, and the opaque `m_` IDs remain valid keys resolving to the SAME route. See `docs/review/REVIEW-TRACKER.md`, follow-up "Readable public model IDs".*
- [x] Track starting, ready, busy, unloaded, unauthorized, unreachable and incompatible states. Combine discovery with verified readiness signals. Keep a busy worker visible. Never trigger generation to probe health. *(All seven states implemented in `gateway/registry.py`; readiness via `GET /status` (busy/phase) without generating; `tests/test_registry.py` covers busy-visible, unloaded-loses-routes, unauthorized, unreachable-does-not-delay-healthy and incompatible.)*
- [x] Exclude failed routes from new traffic after a failed probe. Keep status and last success visible. Recover on a valid readiness check. Pin in-flight requests to their original connection. *(Implemented in `gateway/registry.py` (failed states excluded from the routable set, status/last-success retained, recovery on valid readiness) and `gateway/proxy.py` (dispatch resolved and pinned at admission; in-flight requests are never re-routed or replayed).)*
- [x] Guard against a model swap between discovery and inference. Add an opt-in expected-model check at backend admission under the same lock used for model changes. Reject stale routes and refresh discovery. Preserve ordinary direct client behavior. *(Implemented in two layers: per-server `expected_model` checked at admission under the registry lock (`gateway/registry.py`) — cached `StaleIdentity` → 409 with discovery refresh; and the review item P0.5 dispatch-time worker check `Registry.verify_worker_model` — the registry lock cannot serialize a worker load and Strata may ignore the requested model name, so the proxy proves the worker's CURRENTLY loaded model via `GET /health` under its model-change lock before any token: mismatch/unloaded → 409 `stale_identity`, failed probe → 503 `identity_unverified`, both refreshing discovery. Tests: `tests/test_registry.py::test_expected_model_guard`, `test_verify_worker_model_at_dispatch`; `tests/test_proxy.py::test_stale_identity_409`, `test_expected_model_worker_check_rejects_stale_load`, `test_worker_check_skipped_without_expected_model`, `test_expected_model_unloaded_worker_is_stale`, `test_expected_model_probe_failure_is_unverified`. The 20 December independent review reopened this item (P0.5) as **BLOCKED**: the response guards verify the reported identity AFTER dispatch, so a late swap can still let one generation reach the worker (fail closed — the client never receives a success on the wrong model); atomic admission binding identity to generation under the worker's model-change lock requires a native Strata engine change, which is not authorized in this pass. Dependency and next action are recorded in `docs/review/REVIEW-TRACKER.md`.*

**Gate** — Add, remove, rename and duplicate a model across two servers. Within 13 seconds of a stable change, discovery reflects exactly the ready routes. An offline server cannot delay a healthy server's traffic. A forced mid-request model swap never produces a response from the wrong model.

**Evidence (mock-level, 2026-12-17)** — `tests/test_registry.py`: `test_add_remove_rename_across_two_servers` (add/remove/rename plus duplicate model IDs on two servers yield distinct stable IDs with own limits), `test_background_loop_reflects_changes` (periodic loop reflects changes without restart; default interval 10 s ≤ 13 s), `test_unreachable_does_not_delay_healthy_server`, `test_expected_model_guard` and `tests/test_proxy.py::test_stale_identity_409` (forced swap rejected at admission, discovery refreshed). Full suite: 119 passed. Final acceptance on the two real Strata instances remains open (Phase 1, item 4).

## Phase 3 — Model routing, streaming and tool calls

| Gateway route | Contract |
| --- | --- |
| GET /v1/models | Return an OpenAI-style list from the current registry without waiting for network probes. |
| POST /v1/chat/completions | Resolve the exact public ID and forward to one backend using its original model ID. |
| GET /health | Report gateway process liveness without exposing server details. |
| GET /gateway/status | Return administrator-only readiness, errors, active requests and timing samples. |
| GET /dashboard | Serve the anonymous read-only consolidated UI. |
| GET /gateway/public/metrics | Serve a cached sanitized snapshot and bounded chart history. |
| GET /gateway/public/events | Stream sanitized updates once per second over SSE. |

*Implemented route names (deviation from the table above): single-port mode (P1.7, the default) serves `GET /health`, `GET /v1/models`, `POST /v1/chat/completions` (bearer), `GET /public/overview`, `GET /gateway/public/metrics`, `GET /dashboard` and `GET /` (adaptive: public page anonymous, admin dashboard authenticated), `GET /admin`, `/admin/servers`, `/admin/metrics`, `/admin/config`, `GET /gateway/status` (protected), and unlock/logout at `GET/POST /admin/unlock` and `GET/POST /admin/logout`. Legacy dual mode keeps the private listener with admin/inference and the public read-only listener (`GET /health`, `GET /v1/models`, `GET /public/overview`, `GET /gateway/public/metrics`, `GET /dashboard`, `GET /`). The `GET /gateway/public/events` SSE stream is still pending; `/public/overview` is the cached sanitized JSON snapshot today.*

- [x] Preserve messages, multimodal content, sampling settings, reasoning options, tools, tool choice, usage data and unknown extensions. Translate only model identity fields. Never execute client tools in the gateway. *(Implemented in `gateway/proxy.py` — only `payload["model"]` is translated; `tests/test_proxy.py::test_routes_public_id_and_translates_only_model_identity` and `test_multimodal_and_unknown_fields_pass_through`.)*
- [x] Support JSON and incremental server-sent events. Handle UTF-8 split across reads, multiline events, partial tool arguments, interleaved tool calls, usage-only events, finish reasons and a single terminal marker. Flush events as they arrive. *(Implemented and fixture-verified against the captured Strata streaming shape (keep-alive comments, delta.role/content/reasoning_content, tool-call argument fragments, final usage+timings chunk, single `[DONE]`): `tests/test_proxy.py::test_streaming_passthrough_fidelity`, `test_keepalive_comments_pass_through`, `test_tool_call_streaming`, `test_truncated_stream_reports_interruption_no_false_success`, `test_malformed_backend_line_passes_through`; each chunk is awaited as it arrives (`_safe_write`).)*
- [x] Bound connection pools, request sizes and stream queues. Separate connection, first-token and idle timeouts. Propagate cancellation and release connections on client disconnect. Never replay a request after dispatch or silently switch quantizations. *(Implemented: pool limits 128/32 per host, 64 MiB body cap (413), per-IP stream slots (429 + Retry-After), separate `CONNECT_TIMEOUT_S`/`FIRST_TOKEN_TIMEOUT_S`/`IDLE_TIMEOUT_S`; `handler_cancellation` + `_client_gone` propagation cancels the backend request on disconnect with no replay (`tests/test_proxy.py::test_client_disconnect_propagates_to_backend`, `test_saturation_per_ip`, `test_body_too_large`).)*
- [x] Return structured errors for missing model (400), failed authentication (401), unknown model (404), stale identity (409), saturation (429), malformed backend response (502), unavailable server (503) and timeout before headers (504). Preserve safe backend error details. After streaming begins, report interruption without a false success marker. *(Implemented in `gateway/proxy.py` (`GatewayError` codes 400/404/409/429/502/503/504) and `gateway/app.py` (401 on missing/wrong owner key before any backend call); backend error details preserved (`test_backend_error_keeps_status_and_details`); mid-stream interruption emits an interrupt comment instead of a false `[DONE]` (`test_truncated_stream_reports_interruption_no_false_success`).)*

**Gate** — Compare direct and gateway traffic with deterministic fixtures. Verify destination counters for concurrent requests. Complete a real OpenCode tool round trip including the tool result and follow-up answer. Cancel a long generation and verify the worker becomes available. Disconnect a backend mid-stream and verify no duplicate request occurs.

**Evidence (mock-level, 2026-12-17)** — Deterministic fixtures: the mock servers mirror the captured Strata contract (`fixtures/mf`, `fixtures/ally`). `tests/test_proxy.py` (19 tests) verifies routing translation, streaming fidelity, tool-call streaming, client-disconnect cancellation propagating to the backend without replay (`test_client_disconnect_propagates_to_backend`), truncated streams reporting interruption without a false success marker, per-IP saturation, and the full structured-error set. Remaining for gate sign-off: direct-vs-gateway paired comparison on real servers and a real OpenCode tool round trip.

## Phase 4 — Native Strata monitoring inside the gateway

Selecting a server in the gateway overview opens its existing Strata monitor inside the same dashboard. Keep the server selector and return to overview visible. Users stay on the gateway URL even when the server runs on another machine.

- [ ] Inspect the installed Strata dashboard assets, data requests, live updates and authentication on both servers. Document which fields are available and their units before adding any instrumentation.
- [ ] Reuse Strata’s monitor components and charts with a gateway data adapter. If the UI is inseparable from Terminal, serve a scoped copy of its assets using gateway data URLs. Keep native labels and calculations. Limit new UI to navigation, cross-server summaries and unavailable states.
- [ ] Use one shared upstream feed or polling loop per server. Map configured server IDs to fixed backends. Serve only approved fields from gateway snapshots. Never forward arbitrary paths, credentials or backend controls to a browser. Keep detailed request rows private and use sanitized summaries for anonymous viewers.
- [ ] Preserve native phase progress, context fill, cache reuse, speed charts, recent requests, expert residency and hardware readings wherever reported. Show unavailable values explicitly. Share host readings across models on the same host without double counting.
- [ ] Compare the embedded view with the original during prefill, generation and idle. Switch between two servers mid-request and check for mixed data, stale charts and leaked subscriptions. Verify no browser connection goes directly to a worker and no additional upstream polling starts when viewers join.

### Consolidated measurements

- [ ] Expose server-side monotonic timestamps, request ID, freshly evaluated prompt tokens, cache hits, accepted output tokens and active phase durations. Reuse verified counters first. Only for required measurements missing from native telemetry, extend Terminal or the engine and rebuild affected targets, including the custom Radeon 780M HIP build where necessary.
- [ ] Compute prefill tok/s as newly evaluated prompt tokens divided by active prefill seconds. Compute decode tok/s as accepted generated tokens divided by the matching active generation seconds. Exclude rejected drafts, queue time and network time. Align numerator and denominator at the same phase boundaries.
- [ ] Publish live per-server rates from counter deltas over a rolling five-second window, refreshed every second. For concurrent requests sum token deltas over one wall-clock window per server. Label these aggregate rates separately from final per-request phase averages.
- [ ] Handle counter resets, zero-duration samples, fully cached prompts and restarts. Label idle, cached, warming up and stale states explicitly. Keep the last completed measurement timestamped. Missing instrumentation on an active supported backend blocks release.
- [ ] Build a dashboard with one row per server showing health, model ID, active requests, queue depth when available, prefill tok/s, decode tok/s, first-token latency, error count and last successful probe. Add expandable history, filters and a reconnect indicator. Show units and text labels independently of color.
- [ ] Keep 15 minutes of bounded in-memory history. Close abandoned subscriptions. Redact secrets, prompts, generated content and tool arguments from telemetry. Keep monitoring failures isolated from inference.

*Implementation status (2026-12-17, review items P1.5/P2.x): the monitoring stack is implemented in `gateway/metrics.py` and `gateway/dashboard.py` — one shared upstream feed (a single polling loop per cycle samples every server; private drill-down rows and the public sanitized summary render the same immutable sample, `tests/test_dashboard.py::test_one_sample_feeds_both_views`); native phase progress, context, cache reuse (`reused`/`prompt_read`), live and per-request speeds, speculative-draft counts and request rows appear in the private per-server drill-down (`GET /admin` selector + detail pane, backed by `/admin/metrics`); the public listener serves the anonymous read-only page (`GET /dashboard`, `GET /`) rendering `/public/overview` only. Missing metrics and stale telemetry are marked explicitly; both pages reconnect by polling. Bounded history ring (`history_seconds`, default 900 s) with redaction (`tests/test_metrics.py`). Deviations: the gateway bundles its own HTML/CSS/JS (hard constraint — standalone process, no external assets), so Strata's native chart components are not embedded; hardware and expert-residency fields are not reported by the backend's `/metrics` and are shown as N/A rather than invented. Remaining for this phase: the paired live comparison against both real servers (Phase 4 gate), filters in the dashboard, and the 24 h soak.*

*Update (2026-12-19, superseding the note above where they differ): the private dashboard was rewritten to the approved native Strata Monitor layout (L01–L08, M01–M10 in `docs/implementation/MONITOR-REQUIREMENTS.md`) and now renders silently — build-once/patch-in-place DOM updates preserve identity, focus, selection, scroll, disclosure state, the active tab and per-worker drafts across polls; native formatting (en-dash missing values, full-width five-column layout, complete Model portlet run statistics, Speed min/max window). Hardware and expert-residency fields are rendered when the worker reports them, never invented. The critical live-browser defects found the same day are fixed: SVG-safe class attribute updates (the `className` assignment on the temperature sparkline aborted the whole render pass and blanked every downstream panel), raw-byte VRAM/RAM converted to binary GB with the total inline, per-component failure isolation under a render guard, and classified poll failures (network / HTTP status / session expired / invalid JSON / invalid payload). Live Chrome acceptance passed — zero console errors over 60+ polling cycles with every component populated and interaction state preserved; 310 tests green. `docs/review/REVIEW-TRACKER.md` is the source of truth for status (P1.5 VERIFY: Dennis's final acceptance and live paired comparisons owed).*

**Gate** — A fixture with 800 uncached prompt tokens in 2 seconds and 120 accepted output tokens in 3 seconds must show 400 prefill tok/s and 40 decode tok/s. Compare final rates against real backend counters within 5% for long runs on both servers. Test concurrent load, cache hits, a server restart and dashboard reconnection. Confirm live updates before generation ends.

## Phase 5 — Tailscale and access control

- [ ] Support both traffic directions. A remote OpenCode client reaches the gateway over private Tailscale HTTPS. The gateway can also reach a remote Strata server over its private address.
- [ ] Keep loopback as the default bind. Use a private Tailscale Serve mapping for remote access. Inspect existing mappings first and preserve unrelated routes. Keep the private listener off Funnel. Validate certificates and configure only the required hostnames in Strata's host checks.
- [ ] Restrict client access to the gateway and gateway access to backend ports with tailnet grants and host firewall rules. Use the top-level `api_key` in `gateway.json` for both inference and Admin access. Keep worker credentials separate and server-side. Never put keys in URLs or browser logs.
- [ ] Strip inbound credentials and hop-by-hop headers. Attach only the selected backend's credentials. Allow only configured destinations and API paths. Keep administrative load, unload and shutdown routes private.
- [ ] Document the exact tested Windows setup, secret rotation and rollback commands against the installed Tailscale version. Include troubleshooting for DNS rebinding rejection, path prefixes, 404 responses and stream buffering.

**Gate** — From a second authorized machine, list models, stream a tool call and open the dashboard. Verify an unauthorized device and a client with a bad key cannot access private data. Disconnect and restore the remote worker. Local generation must continue throughout.

### Anonymous public surface

- [ ] Publish only the read-only loopback listener on port 8085 through a dedicated HTTPS ingress. Keep port 8080 private. Disable generic proxying. Match normalized methods and paths exactly. Reject ambiguous encodings, method overrides and unknown paths before dispatch.
- [ ] Build a dedicated public response schema. Include public server labels, approved model IDs, verified context limits, coarse health, uptime, active counts, queue depth when available, rates, aggregate latency, error counts and timestamps. Never serialize raw backend responses. Replace internal names or paths with stable opaque IDs shared by private routing and public discovery. *(P0.6 done 18 December 2026: the opaque-ID replacement is implemented — secret-derived `m_`/`s_` tokens shared by private routing and public discovery (`gateway/ids.py`, `Registry.public_server_label`, both overview emitters); internal names and paths are gone from every anonymous payload. Remaining open sub-items: queue depth, aggregate latency, error counts and timestamps in the snapshot.)*
- [ ] Exclude keys, addresses, hostnames, paths, raw errors, client identifiers, prompts, generated text, tool data, request IDs and software versions from every public payload including history, error responses and events. Escape display text and serve bundled assets with a restrictive content security policy.
- [ ] Render from one shared sanitized snapshot. No anonymous request may trigger a probe, inference, model load or metrics collection. Send a snapshot on connect, then deltas. Reconnect with backoff. Keep only the newest pending update per slow viewer.
- [ ] Enforce the configured per-IP and global stream limits plus a global HTTP request budget at ingress. Trust forwarded addresses only from the configured ingress. Bound rate-limit state and expire idle entries. Reject excess demand with 429 and Retry-After. Reserve capacity for private inference.
- [ ] Fail closed if a required credential is missing. Test rotation and revocation. Seed private fields with synthetic secrets and verify zero matches across public HTML, JSON, SSE, errors and browser network captures. Verify absent, incorrect and revoked gateway keys cause zero backend calls.

**Gate** — From outside the tailnet, open the dashboard and discover models without credentials. Confirm public generation and admin requests fail, including with a valid key. From inside, verify one owner key enables both generation and Admin diagnostics. Verify dashboard lock, session expiry and key rotation remove access. Saturate public limits and confirm backend probe frequency stays constant and private generation remains usable.

## Phase 6 — Memory and long-running operation

Use one asynchronous Python process with bundled HTML, CSS and JavaScript. No model weights, GPU context, Redis or database in the gateway. Store 900 samples per server in compact ring buffers. Share immutable snapshots across viewers. Bound request bodies, concurrent inference, pending connections and response buffers. Stream large responses incrementally. Reject oversized bodies with 413 before parsing.

| Release target | Measurement on the 32 GB Windows host |
| --- | --- |
| Idle RAM ≤ 100 MiB | After warm-up, 10 minutes with two servers and no clients |
| Normal RAM ≤ 150 MiB | p95 during one hour with two concurrent generations and five live viewers |
| Peak RAM ≤ 256 MiB | All tests including 32 viewers, slow consumers and excess connection attempts |
| Idle CPU < 1% | Mean of total host CPU capacity used by the gateway over the idle interval |
| Gateway GPU allocation | Zero dedicated or shared GPU allocations attributable to inference in the gateway |
| Dashboard refresh | One sample per second during active generation |

These are proposed pass criteria, not measured results. Sample gateway process-tree private bytes and working set every five seconds, reporting both and applying memory limits to private bytes. Report browser, ingress and engine costs separately. Track open handles, sockets, queue lengths and live tasks. Under pressure shed public connections first and reject new work before exceeding the budget.

**Interim measured results (2026-12-17)** — `tools/bench_reload.py` drives the full component stack (registry + metrics + proxy + hot reload) against two mock servers through 1,000 alternating valid/invalid config reloads (500 ms debounce in production; 50 ms used here for tractability) in ~101 s. Measured on the 32 GB Windows host: 1,000/1,000 valid reloads applied and 1,000/1,000 invalid rejected with the last known good config active; working-set delta +4.79 MiB (< 5 MiB requirement), private bytes +2.8 MiB; handles stable at 234 (+10, plateaued); asyncio tasks plateau (no accumulation; the reload task is released on shutdown); backend connections bounded at the keep-alive pool; idle CPU 0.000 s over a 5 s idle window; problems never leaked secrets. The Phase 6 targets below (idle/normal/peak RAM under viewers and load, 24-hour soak) remain to be measured against the full dashboard workload.

**24-hour soak** — Warm up for 30 minutes, then repeat hourly cycles of generation, idle periods, cancellations, viewer churn and remote outages. Compare the median private bytes in matched idle periods of the first and last three hours. Fail on growth above 10 MiB, persistent upward drift, accumulating handles, stuck tasks, process restarts or exceeded peak budget. Save time series and rerun after corrections.

## Phase 7 — Release checklist

Every row and all prior security, resource and soak gates require recorded evidence. A skipped test remains open.

| Required capability | Evidence required |
| --- | --- |
| Automatic discovery | Before and after model lists showing changes without manual ID edits. |
| Model routing | Backend request traces proving zero misroutes, including duplicate IDs and model changes. |
| Streaming and tools | Incremental event tests and a completed OpenCode tool conversation. |
| Consolidated dashboard | Live two-server view, outage state and recovery recording. |
| Per-server speeds | Independent timing comparison for both phases on both machines. |
| Health detection | Timed failure, authorization, busy, unloaded and recovery tests. |
| Tailscale | Remote client and worker tests, including denied access. |
| No LiteLLM | Clean installation, dependency inspection and successful run with no LiteLLM package or service. |

### Performance and resilience

1. Compare direct and proxied requests using identical prompts, sampling and warmed models. Run at least 30 paired trials per backend. Record median and p95 time to first token, decode throughput, CPU and memory.
2. Proposed local release targets are at most 50 ms added p95 first-token latency and less than 2% loss in median decode throughput. Measure remote overhead against the same Tailscale path. Investigate regressions before release.
3. Run a one-hour mixed workload with simultaneous streams, cancellations, slow readers and repeated outages. Require zero crossed streams, leaked credentials or duplicate generations. Check that active counters return to zero and memory and handles stabilize.
4. Run existing direct Serve regression tests. Verify gateway startup never loads a model or changes engine calibration. Record versions, results, known limitations and reproducible commands in the release report.

### Rollout and rollback

- [ ] Back up provider settings, gateway configuration, private network mappings and any modified backend packages. Keep direct endpoints operational.
- [ ] Start on loopback, validate both models through a separate OpenCode provider, then enable private access and test the public listener on a staging hostname. Switch daily use only after all release checks pass.
- [ ] To roll back, disable public ingress, restore the old OpenCode provider, remove only the new gateway mapping and stop the gateway. Verify direct inference on both servers. If backend instrumentation must also be reverted, drain affected workers and restore their previous packages one at a time.
- [ ] Deliver source changes, automated tests, validated sample configuration, Windows startup instructions, dashboard, troubleshooting guide and acceptance report together. *(Source changes, 238 automated tests, validated `gateway.json.example` (`tests/test_config.py` checks it against the schema), Windows startup instructions and troubleshooting guide (`docs/installation.md`, verified by a clean `pip install .` run and live listener probes), the management CLI with first-run setup wizard (`gateway/cli.py`, `tests/test_cli.py`), the admin dashboard with per-server drill-down and the anonymous public read-only page (`gateway/dashboard.py`, `tests/test_dashboard.py`) are delivered. Remaining: the final acceptance report against the two real Strata instances.)*
