# Strata Gateway — implementation and release plan

**Target** — One OpenAI-compatible endpoint for OpenCode and one dashboard for independently running Strata servers on Windows, locally or across Tailscale. All eight capabilities below are required for release. An early working demo is a development checkpoint only.

**Status** — Proposed extension. Command names, configuration and new API routes in this document are design targets. The local checkout was unavailable for inspection. Verify its revision before choosing module paths or deciding whether an engine rebuild is needed.

## Deployment and access policy

Use one private gateway base URL for OpenCode and a separate public HTTPS listener for anonymous visitors. Both use the same in-memory model directory and metrics. The public listener is read-only. No public visitor needs a key or a Tailscale account. Anyone can observe model availability, activity patterns and speeds.

| Audience | Allowed access |
| --- | --- |
| Public | GET /dashboard, its bundled static assets, GET /v1/models, GET /health, GET /gateway/public/metrics and GET /gateway/public/events |
| Admin (owner) | On the private listener, one gateway API key unlocks generation via POST /v1/chat/completions, detailed GET /gateway/status and the full native monitor. Manage processes locally. |

Public and Admin are the only access levels. No account creation, user database, passwords or role assignment. Private describes network reachability only. Anyone holding the key with private access has full Admin privileges.

**Owner key configuration**

Only the owner edits the top-level `api_key` in the local `gateway.json`. The sample leaves it empty. Reject missing, empty or duplicate key fields before serving requests. No environment or command-line override, fallback key, dashboard key management, remote configuration writes or key export. The unlock form only verifies the supplied key.

Give the owner write access and the gateway service read-only access to the file and its directory. Keep the real configuration out of source control, logs, diagnostics and public assets. Test that even an authenticated Admin cannot change the key over HTTP.

To rotate, stop the gateway, replace the key in the file and restart the gateway. Discard all sessions and close streams on shutdown. Verify the old key and prior sessions fail, then update OpenCode and verify the new key works. If the host may be compromised, secure it before installing a replacement key.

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

## Phase 1 — Establish the backend contract

- [ ] Record the Git revision, Terminal build, engine version and hardware for every target machine. Identify CLI registration, the API handlers, the web UI and the engine timing source.
- [ ] Capture authenticated model lists, health responses, tool calls, streaming events and timing records using synthetic prompts. Repeat with an unloaded model, a busy server and a disconnected client.
- [ ] Identify the exact point where prompt evaluation ends and generation begins. Confirm how each build counts cached tokens, speculative drafts and accepted tokens. Implement missing timing hooks before dashboard sign-off.
- [ ] Build two controllable mock servers and retain sanitized fixtures. Use two real Strata instances for final acceptance, including one reached through Tailscale.

## Phase 2 — Automatic discovery and server health

Proposed configuration. Only server origins and stable public labels are required for discovery. The remote address is illustrative. Secret fields name environment variables.

```json
{
  "listen": "127.0.0.1",
  "port": 8080,
  "public_read_only_port": 8085,
  "metrics_interval_seconds": 1,
  "history_seconds": 900,
  "public_requests_per_minute_per_ip": 120,
  "max_public_streams": 32,
  "max_streams_per_ip": 3,
  "api_key": "",
  "discovery_interval_seconds": 10,
  "probe_timeout_seconds": 3,
  "servers": [
    {"name": "local", "origin": "http://127.0.0.1:8081"},
    {"name": "remote", "origin": "https://worker.example.ts.net", "api_key_env": "STRATA_REMOTE_KEY"}
  ]
}
```

- [ ] Validate unique server names, allowed origins, configured secrets and self-routing loops. Disable redirects. Reject invalid configuration without replacing the last valid registry.
- [ ] Poll each origin's `GET /v1/models` concurrently on startup and every 10 seconds. Discover additions, removals and changes without restarting or manually listing model IDs. Accept only valid IDs. Preserve verified limits.
- [ ] Publish stable IDs such as `local--qwen4-iq3-s` and `remote--qwen4-iq3-s`. Use reversible escaping for reserved characters and reject collisions. Optional aliases must remain pinned to a specific server and model.
- [ ] Track starting, ready, busy, unloaded, unauthorized, unreachable and incompatible states. Combine discovery with verified readiness signals. Keep a busy worker visible. Never trigger generation to probe health.
- [ ] Exclude failed routes from new traffic after a failed probe. Keep status and last success visible. Recover on a valid readiness check. Pin in-flight requests to their original connection.
- [ ] Guard against a model swap between discovery and inference. Add an opt-in expected-model check at backend admission under the same lock used for model changes. Reject stale routes and refresh discovery. Preserve ordinary direct client behavior.

**Gate** — Add, remove, rename and duplicate a model across two servers. Within 13 seconds of a stable change, discovery reflects exactly the ready routes. An offline server cannot delay a healthy server's traffic. A forced mid-request model swap never produces a response from the wrong model.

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

- [ ] Preserve messages, multimodal content, sampling settings, reasoning options, tools, tool choice, usage data and unknown extensions. Translate only model identity fields. Never execute client tools in the gateway.
- [ ] Support JSON and incremental server-sent events. Handle UTF-8 split across reads, multiline events, partial tool arguments, interleaved tool calls, usage-only events, finish reasons and a single terminal marker. Flush events as they arrive.
- [ ] Bound connection pools, request sizes and stream queues. Separate connection, first-token and idle timeouts. Propagate cancellation and release connections on client disconnect. Never replay a request after dispatch or silently switch quantizations.
- [ ] Return structured errors for missing model (400), failed authentication (401), unknown model (404), stale identity (409), saturation (429), malformed backend response (502), unavailable server (503) and timeout before headers (504). Preserve safe backend error details. After streaming begins, report interruption without a false success marker.

**Gate** — Compare direct and gateway traffic with deterministic fixtures. Verify destination counters for concurrent requests. Complete a real OpenCode tool round trip including the tool result and follow-up answer. Cancel a long generation and verify the worker becomes available. Disconnect a backend mid-stream and verify no duplicate request occurs.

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
- [ ] Build a dedicated public response schema. Include public server labels, approved model IDs, verified context limits, coarse health, uptime, active counts, queue depth when available, rates, aggregate latency, error counts and timestamps. Never serialize raw backend responses. Replace internal names or paths with stable opaque IDs shared by private routing and public discovery.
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
- [ ] Deliver source changes, automated tests, validated sample configuration, Windows startup instructions, dashboard, troubleshooting guide and acceptance report together.
