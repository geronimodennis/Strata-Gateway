# Strata Gateway implementation contract

17 December 2026 · Design target for the local implementation agent · Baseline 390228c plus working changes

OpenCode selects a model through one OpenAI-compatible base URL. The gateway sends each generation to exactly one independently running Strata worker. An observer can follow the fleet from the gateway without connecting to a worker. Restarting the gateway leaves loaded models intact.

## Start here

Read [repository instructions](../../AGENTS.md), the [plan](../../Strata-Gateway-Plan.md), the [tracker](../review/REVIEW-TRACKER.md) and the [verified backend contract](../phase1-backend-contract.md). The tracker owns status and evidence. This document defines target behavior. The [execution guide](EXECUTION.md) defines work order. Never infer completion from this design.

### Decisions and boundaries

- One Python 3.12+ asynchronous process. Use stdlib, aiohttp 3.x and bundled browser assets. Keep the existing modules and tests. No LiteLLM, external registry, database, additional service, inference engine or GPU allocation in the gateway.
- P1.7 records the owner's target for new installs. The current plan and AGENTS.md still mandate two listeners. Preserve that operating constraint until the governing instructions are reconciled. Prepare migration tests separately. Do not silently switch existing deployments. If the conflict persists, record P1.7 as DISPUTED and continue independent work.
- Keep duplicate-instance exit 3 per AGENTS.md. Record the P2.2 exit-0 conflict before changing tests. Retain exit 2 for invalid config, 4 for lock failure and 0 for normal shutdown.
- Recommendations below for compatibility routes, migration and opaque IDs are design choices. Verify them against existing clients. Record any incompatible change in V3 before implementation.

## 1. Runtime and ownership

| Owner | Responsibilities | Invariant |
|---|---|---|
| __main__.py, locking.py | Dispatch management commands before heavy imports. Acquire native machine lock before server setup. | One server across working directories and config paths. No fallback lock. |
| cli.py, config.py | Interactive setup, offline management, whole-file validation and atomic local saves | Only a confirmed local operation writes configuration. |
| reload.py, app.py | Watch, validate, stage and publish runtime changes | A failed apply leaves the last good revision and credentials active. |
| registry.py, ids.py | Discover workers, build immutable snapshots, resolve identities and aliases | Admission captures route, origin and credential from the same revision. |
| proxy.py | Authenticate through app middleware, enforce limits, translate model identity, forward and cancel | Exactly one upstream dispatch per accepted generation. |
| metrics.py, dashboard.py | Sample once per worker, derive rates, publish separate views | Adding viewers cannot add upstream polling. |
| mock_server.py, tests/ | Reproduce backend behavior deterministically | Test with synthetic requests and disposable config files. |

Startup order is CLI dispatch → native lock → load or interactive setup → validation → initialize shared state → bind all configured sockets → start discovery, telemetry and reload. If any required bind fails, close every opened socket, cancel background tasks and release the lock. On shutdown stop admission, drain or cancel active work within a documented deadline, close sessions and release the lock last. Never send worker shutdown commands.

## 2. Access contract

### Listener migration under P1.7

1. Inspect raw JSON before defaults. A new wizard asks for one gateway port, default 8080, range 1–65535, with loopback bind. Selecting 8981 must open only 8981. Do not write an implicit public port.
2. An explicitly configured public_read_only_port selects legacy dual mode. Require distinct valid ports. Reject null, booleans and out-of-range values. Keep the public socket permanently read-only.
3. Existing files that omitted the field may have relied on the old implicit 8085. Before upgrading, inventory ingress mappings and explicitly preserve the old public port where required. Never repoint public ingress at a combined listener as an automatic migration.
4. Bind address, port and mode changes require restart. Display effective and pending values privately. A failed restart must have a documented rollback to the saved configuration and mappings.

### Route matrix for the combined listener

| Method and path | Anonymous | Valid browser session | Valid owner bearer |
|---|---|---|---|
| GET /, /dashboard | Public view | Admin navigation | Admin navigation |
| GET /health, /v1/models | Sanitized | Same public schema | Same public schema |
| GET /public/overview, /gateway/public/metrics | Sanitized snapshot | Same | Same |
| GET /gateway/public/events | Sanitized SSE | Same | Same |
| GET /admin/unlock | Form | Redirect to admin | Redirect to admin |
| POST /admin/unlock | Validate submitted key | Validate submitted key | Validate submitted key |
| POST /admin/logout | Clear cookie | Revoke session | Clear browser cookie |
| GET /admin, /admin/servers, /admin/metrics, /admin/config, /gateway/status | 401 for data, unlock page for HTML navigation | Allow | Allow |
| POST /v1/chat/completions | 401 | 401 without bearer | Allow |

Keep /public/overview for existing clients. Implement planned metrics and status paths as adapters over shared data. Events are a distinct stream. Treat unimplemented paths as pending until tested. In legacy mode keep the private listener's existing protection. The public listener registers only public GET routes, never unlock, admin, logout or inference, even with a valid key.

- Reject ambiguous paths, unapproved methods, method overrides and unknown routes before dispatch. Explicitly decide HEAD handling. Do not register a catch-all upstream proxy.
- Invalid explicit authorization returns 401 on recognized combined routes even with a valid cookie. Never downgrade to anonymous or silently use a different credential. Check authorization before reading large generation bodies. Unauthorized requests must cause zero dispatches.
- Use only top-level api_key for owner access. Compare securely. Never log or forward it. Exchange a valid unlock for a short-lived random server-side session, HttpOnly, SameSite and Secure over HTTPS. Validate origin on browser state changes. Use POST for logout and migrate existing links. No credentials in URLs, browser storage, telemetry or source.
- Revoke sessions and privileged streams on committed key rotation. Unrelated reloads preserve them. Failed rotation leaves the old key active and warns privately. Private responses and authentication-dependent HTML use Cache-Control no-store. Serve bundled assets with a restrictive CSP and escape dynamic labels.
- Derive client IP from the socket unless a configured trusted ingress overwrites forwarding headers. Ignore untrusted chains. Bound and expire buckets. Apply per-IP and global HTTP budgets plus independent public stream ceilings. Return 429 with Retry-After. Reserve capacity for inference. Require HTTPS for remote credentials. Never expose combined or private routes through unrestricted Funnel.

## Native model serving

The gateway must expose the inference capabilities actually enabled by the selected worker, regardless of client. This extends the route matrix above. Keep unimplemented routes closed until their contracts are verified. Apply owner authentication to every inference operation, token count and generated artifact. Keep legacy public listeners read-only. Support native client credential conventions through explicit validation against the same owner key. Reject conflicting credentials and never forward client secrets.

Use the deployed Strata contract as the reference. Inventory POST /v1/chat/completions, /v1/responses, /v1/messages, /v1/messages/count_tokens, /completion and /v1/images/generations, GET /v1/models/{id}, /models and /v1/images/files/{id}, and any additional serving routes found on supported versions. Route presence alone does not prove a capability is enabled. Stateless Responses workers must not advertise stored responses. Verify embeddings, audio and other modalities independently before exposing them.

Preserve protocol-specific messages, multimodal data, reasoning controls, tools, structured output, sampling, cache options, extensions, usage and finish reasons wherever supported. Preserve native SSE events and terminal semantics. Never inject a Chat Completions terminator into another protocol. Bind generated file references to the originating worker and authorized gateway route with bounded expiry. Do not expose upstream URLs. Reject ambiguous or unavailable targets before dispatch. Keep worker-managed acceleration and caching local to the worker.

Derive discovery from sanitized, revision-bound snapshots. Preserve standard model metadata and provide documented extensions for additional capabilities. Never claim a feature because a different worker supports it. Never proxy arbitrary paths, worker lifecycle controls, filesystems or settings. Require direct-versus-gateway tests under P1.17–P1.19 for every advertised operation.

### Worker settings exception (19 December 2026)

The owner authorizes the two fixed, validated worker settings adapters described in [the Monitor and About API map](STRATA-MONITOR-API.md). This supersedes the settings restriction above for those operations only. Gateway configuration remains local. Arbitrary paths, engine restarts and lifecycle controls remain excluded.

## 3. Discovery, admission and forwarding

At startup, poll GET /v1/models and /status concurrently across workers. After
startup, use adaptive per-server discovery rather than probing every worker on
every fixed tick. A healthy, unchanged server uses a longer catalog interval
than the fixed poll (implemented: `discovery_healthy_interval_seconds`,
default three times the `discovery_interval_seconds` base — 30 seconds with
the default 10-second base, inside the 30–60 second target range; the base is
the configurable minimum, `discovery_max_interval_seconds` the configurable
maximum); a server with a model-identity mismatch, recovery, or explicit
stale-catalog signal gets one coalesced immediate refresh. Keep the existing
validated origins including path prefixes, TLS verification, worker-specific
credentials and disabled redirects. Reject self-routing and duplicate
identities. Never probe with generation.

Maintain independent discovery state per server: last successful catalog time,
last attempt, consecutive failure count, next allowed probe time, catalog-stale
flag, known model identities and whether a refresh is in flight. Never allow
two catalog probes for the same server to overlap, and never let a slow or
failed server delay healthy workers: the loop wakes for the earliest due
server and probes exactly the due ones, while servers that are not due are
carried over from the published snapshot untouched.

Use bounded exponential backoff after catalog failures (implemented: the base
interval doubles per consecutive failure and caps at the maximum — 10, 20, 40,
80, 160, then 300 seconds with the defaults). Every scheduled delay — healthy
cadence, backoff and recovery alike — carries ±20% jitter from an injectable
random source, so independent workers never drift into synchronized discovery
bursts. An offline or unreachable server keeps its last-known catalog and is
excluded from normal catalog probing; only its slow, bounded recovery probes
remain scheduled so recovery is detected. When the recovery probe succeeds,
immediately publish the new complete catalog and reset the backoff. A
transient failure never replaces a known catalog with an empty or partial
one. The outcome of each single-flight probe is recorded exactly once, from
the probe's completion callback.

| Observation | State and admission |
|---|---|
| No completed check | Starting, reject |
| Valid inventory and verified readiness | Ready or busy, list and admit within capacity |
| Verified empty inventory | Unloaded, withdraw routes |
| Authentication failure | Unauthorized, withdraw routes |
| Timeout or transport failure | Unreachable, withdraw routes |
| Invalid schema or unsupported readiness | Incompatible, withdraw routes |

Keep last successful time and private diagnostics on failure. A failed status
probe cannot manufacture readiness. Publish only complete snapshots. Discard
late results from prior revisions, including same-name replacements. A
successful discovery response that reports a different model replaces the old
model in the catalog; an outage, timeout or unload retains the last-known model
until a valid replacement or an explicit removal is proven. Removing the last
server clears routes and telemetry immediately. Already admitted work keeps its
original connection.

`GET /v1/models` serves the current coherent snapshot without starting an
unbounded probe storm. If a catalog read detects a stale server, it may
schedule the server's already-coalesced background refresh, but it must not
launch a duplicate probe or block unrelated servers. Identity checks and
inference failures may schedule the same refresh; requests are never replayed.

**Public identity.** Separate internal worker keys from approved public labels. Use stable server-qualified IDs for safe labels. For sensitive names or paths, persist an approved opaque mapping through local management or derive deterministic opaque IDs using a dedicated persistent local secret independent of the owner key. Document any schema addition first. Never expose raw internal IDs through fallback fields. Enforce uniqueness across canonical IDs and aliases. Preserve IDs through restarts and key rotation. An alias pins one worker and one model.

**Dispatch sequence**

1. Authenticate, reserve bounded capacity, enforce cumulative request size before JSON parsing and validate the requested ID.
2. Resolve under the registry lock. Copy the route and matching server revision, then release the lock before any network wait.
3. Translate only the request model to its original backend ID. Preserve multimodal content, reasoning, sampling, tools, usage and unknown extensions. Construct outbound headers from an allowlist. Attach only the selected worker credential.
4. P0.5 requires a worker-side identity check under the same lock as model changes. Inspect the worker contract first. A gateway cache comparison or second probe cannot close this race. If unsupported, record the dependency, fail closed for guarded requests and keep the gate open. Do not invent a header or modify live workers. Preserve ordinary direct clients.
5. Dispatch once. Never retry after dispatch or switch workers. Stream bytes incrementally with backpressure. Separate connect, first meaningful token and idle deadlines. Keep-alive comments cannot postpone first-token timeout indefinitely. Cancel upstream work on disconnect and release every reservation in finally.

| Condition | Result |
|---|---|
| Missing model, unauthorized, unknown ID | 400, 401, 404 respectively |
| Stale identity | 409 and schedule discovery, no replay |
| Capacity exhausted or request too large | 429 with Retry-After or 413 |
| Malformed upstream, known unavailable worker, pre-header timeout | 502, 503, 504 respectively |
| Failure after stream headers | Signal interruption, close, never synthesize successful completion |

Read normal and error JSON to EOF under cumulative bounds. Validate response media type before committing SSE headers. Parse complete SSE events separately from the forwarded bytes. Handle split UTF-8, CRLF, multiline data, comments, interleaved tools and usage-only events. Only a complete terminal data event ends the stream. Preserve safe error detail and redact upstream secrets.

## 4. Measurement and dashboard

Use the [backend contract](../phase1-backend-contract.md) for field meanings and units. Reuse verified native counters. Never estimate phase timing from network latency. No engine rebuild is justified by current timing evidence.

- Final prefill tok/s = freshly evaluated prompt tokens × 1000 / active prompt milliseconds. Subtract verified cache hits exactly once. Final decode tok/s = accepted output tokens × 1000 / active decode milliseconds. Exclude rejected drafts and queue time.
- Live rates use monotonic samples every second and a trailing five-second window per worker. Keep a baseline timestamp and counters. Divide the sum of valid deltas by the matching elapsed wall time once across concurrent requests. Include zero-progress intervals. Never sum overlapping request durations. Reset baselines at request changes, counter rollback or restart. Mark partial windows as warming up.
- Oracle tests: 0, 10, 20 tokens at seconds 0, 1, 2 yield 10 tok/s over the observed interval. At second 5 with no further progress the five-second rate is 4 tok/s. Two requests adding 20 and 30 tokens over the same five seconds yield 10 tok/s. A 100-token prompt with 40 reused over 300 ms yields 200 tok/s. Zero duration is unavailable.
- Keep 15 minutes of bounded history. Mark idle, cached, warming up, stale and missing values explicitly. Timestamp last completed measurements. Suppress stale live rates. Separate monitoring errors from admission.
- Overview rows show approved label, health, model, activity, queue, rates, first-token latency, errors and last probe. Private drill-down retains server selection and shows native phase progress, context, cache, speed charts, requests, expert residency and hardware where available. Count host hardware once. Reuse compatible Strata components through a gateway adapter. Record deviations with evidence.
- Build public data from an explicit allowlist. Exclude addresses, private names, paths, versions, request IDs, raw errors, client data, prompts, generated text and tools. Seed synthetic secrets in tests. Check HTML, JSON, SSE, errors and browser traffic. Send an initial snapshot then deltas. Keep only the newest pending update per viewer, resynchronize after dropped deltas, reconnect with backoff and remove abandoned subscriptions.

### 4.1 Monitor portlet presentation

The private worker Monitor follows the native Strata layout while keeping the
gateway's telemetry and isolation rules:

- **Speed** remains one portlet, but Decode and Prefill are independent
  half-columns. Each column owns its live/average label, value and min/max
  range, plus its own sparkline. The combined portlet spans two metric-grid
  tracks on desktop and collapses to one track on narrow screens.
- **Recent requests** is a horizontally scrollable, sticky-header table with
  the columns Time, Caller, Status, Prompt, Reused, Output, Prefill t/s,
  Decode t/s, VRAM hit rate and Duration. Rows are reconciled by stable
  request identity and patched in place during polling; no row rebuild may
  reset scroll, focus or the expansion state.
- The Recent requests header carries icon-labelled **Request diagnostics** and
  **Sample History** buttons. Each opens its own theme-aware modal dialog with
  a close button, Escape/backdrop close behavior and live in-place updates.
  Their navigation state remains independent and may be restored per private
  dashboard tab.
- Missing values use the single en dash marker. Hit rate is formatted as a
  percentage from the allowlisted metric field. Caller identity is not
  relayed raw: the adapter may publish only a validated logical client label,
  opaque `#thread` token and normalized dialect/shape. Upstream addresses,
  user agents, raw request IDs and other client identifiers remain private and
  are never shown merely to match native presentation.
- Icons are inline SVGs using current theme colors; no external assets or
  network requests are introduced. The same DOM safety rules apply as
  elsewhere in the dashboard: telemetry is written with text setters, modal
  labels are static, and public monitoring remains sanitized.
- **Request hover info card:** hovering or focusing a recent-request caller/status
  chip may show a compact, theme-aware information card with the approved
  logical caller label, an opaque short display token (never the raw request
  ID), the normalized HTTP operation/dialect, stream or plain response shape,
  and bounded tool-count metadata when available. The card is non-invasive,
  follows the chip on desktop, remains viewport-contained, and becomes a
  focus/tap popover on touch or keyboard navigation. It must not add a network
  request or rebuild the table row. Raw LAN addresses, upstream origins,
  request IDs, credentials, prompts, client headers and untrusted full
  user-agent strings are excluded; missing or unsafe fields render as `–`.
- **UI security acceptance:** the hover card, request columns, dialogs and
  icons must be rendered from allowlisted values with `textContent`-style
  setters or fixed trusted templates only; no telemetry field may become an
  HTML attribute, selector, URL or executable script. These controls exist
  only in the authenticated private dashboard, are absent from sanitized
  public monitoring, make no privileged API call, and store no request data
  in browser storage. Regression tests must include hostile caller labels,
  finish values, tool metadata and user-agent-like strings, and assert that
  addresses, credentials, raw IDs and markup never appear in rendered HTML
  or persisted state.

## 5. Local changes and recovery

Use ConfigWriteLock only for saving. Recheck the source fingerprint while locked, validate the whole candidate, preserve permissions and supported encoding, then replace from the same directory. Cancellation and failed writes leave the original intact. Distinguish saved, activated, pending restart and rejected states. No remote editor or dashboard key management.

Watch with the existing native Windows watcher and polling fallback. Debounce 500 ms. Stage config, registry, telemetry and auth changes as a single revision. Publish without awaiting network I/O inside the lock. On apply failure restore all components and keep prior success counters. Expose diagnostics only to the owner. Never rewrite the file from the watcher.

For deployment, use the [execution guide](EXECUTION.md) and [installation guide](../installation.md). Live acceptance, ingress changes and production cutover are separate from local implementation.
