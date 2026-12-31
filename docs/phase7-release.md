# Phase 7 release report — Strata Gateway

## 0.2.14 — 31 December 2026

This release updates the private Monitor dashboard and strengthens streaming
observability:

- Expands the Speed portlet to a double-width card with separate Decode and
  Prefill values, ranges and sparklines.
- Updates Recent requests with the native-style columns, safe logical caller
  labels, VRAM hit rate, icons and vertically aligned header controls.
- Adds modal Request diagnostics and Sample History views with bounded
  scrolling, mount-safe restoration and theme-aware controls.
- Keeps caller data allowlisted: logical client/thread/dialect/shape may appear
  privately; IP addresses, user agents and raw request IDs never do.
- Adds direct-vs-gateway stream timing capture and regression coverage. The
  measurements found no gateway-induced Strix streaming overhead; worker queue
  and prefill time remain the cause of observed pauses.

Validation:

- Full strict suite: **591 passed, 0 failed, 0 skipped**
- `-W error::DeprecationWarning`
- Dashboard suite: **83 passed**
- Clean sdist/wheel build, strict Twine check and `tools/check_release.py`
  metadata validation passed
- `git diff --check`

Release verification:

- Commit: `c0130daf724d6f808a09f240adabee2a799ed590`
- Tag: [`v0.2.14`](https://github.com/geronimodennis/Strata-Gateway/releases/tag/v0.2.14)
- GitHub Actions: [run 52945296199](https://github.com/geronimodennis/Strata-Gateway/actions/runs/52945296199)
- PyPI: [strata-gateway 0.2.14](https://pypi.org/project/strata-gateway/0.2.14/)
- Ubuntu, macOS and Windows tests, build, Trusted Publishing and PyPI
  metadata/hash/clean-install verification: passed

## 0.2.13 — release preparation

Prepared but **not released or published**. This candidate updates the context
gauge presentation so the semantic colors are easier to distinguish:

- Reading is blue.
- Answer is green.
- Cached is purple.
- Free remains charcoal.
- Dark and light themes use matching legend and SVG gauge colors, with a
  browser-safe stylesheet fallback for SVG custom properties.

Validation:

- Full strict suite: **581 passed, 0 failed**
- `-W error::DeprecationWarning`
- Dashboard suite: **80 passed**
- Wheel and source distribution passed strict Twine and release metadata checks
- `git diff --check`
- No production `gateway.json`, runtime state, or identifier secret changes
- No live Strata writes

Release verification:

- Commit: `5849a1695f50f04d2f5c8f92c8586c9d58f738dd`
- Tag: [`v0.2.13`](https://github.com/geronimodennis/Strata-Gateway/releases/tag/v0.2.13)
- GitHub Actions: [run 52462584214](https://github.com/geronimodennis/Strata-Gateway/actions/runs/52462584214)
- PyPI: [strata-gateway 0.2.13](https://pypi.org/project/strata-gateway/0.2.13/)
- Ubuntu, macOS and Windows tests, build, Trusted Publishing and PyPI
  metadata/hash/clean-install verification: passed

## 0.2.12 — 29 December 2026

This release makes model discovery adaptive and resilient across the worker
fleet:

- Uses independent per-worker discovery schedules with healthy-worker cadence,
  bounded exponential backoff, jitter and slow offline recovery probes.
- Coalesces immediate identity-triggered refreshes and prevents overlapping
  probes across concurrent triggers or hot-reload generations.
- Retains last-known catalogs during transient failures and replaces them only
  after complete successful discovery, including model swaps.
- Documents the new `discovery_healthy_interval_seconds` and
  `discovery_max_interval_seconds` configuration fields.

Validation:

- Full strict suite: **579 passed, 0 failed**
- `-W error::DeprecationWarning`
- Focused review suite: **214 passed**
- `git diff --check`
- No production `gateway.json`, runtime state, or identifier secret changes
- No live Strata writes

Release verification:

- Commit: `dfe19c58ca88ddf8aee11a6ad61586613ea0bdd7`
- Tag: [`v0.2.12`](https://github.com/geronimodennis/Strata-Gateway/releases/tag/v0.2.12)
- GitHub Actions: [run 52340377506](https://github.com/geronimodennis/Strata-Gateway/actions/runs/52340377506)
- PyPI: [strata-gateway 0.2.12](https://pypi.org/project/strata-gateway/0.2.12/)
- Ubuntu, macOS and Windows tests, build, Trusted Publishing and PyPI
  metadata/hash/clean-install verification: passed

## 0.2.11 — 27 December 2026

This release completes the owner-only model settings workflow:

- Adds a native model-settings confirmation dialog for **Apply to request** and
  **Save for next start**, including scope, worker, lifetime and changed-value
  details before any write.
- Renders settings controls from native metadata: numeric inputs, boolean and
  enum dropdowns, inherited/default states, and explicit reset behavior.
- Sanitizes worker-published setting metadata and preserves changed-key-only
  writes, draft state, scope isolation and uncertain-write safety.
- Uses the loaded model's native `reasoning_effort` vocabulary instead of
  offering unsupported values such as `max` or `medium`; the safe fallback is
  `off`, `low`, `high`, and `xhigh`.

Validation:

- Full strict suite: **562 passed, 0 failed**
- `-W error::DeprecationWarning`
- `node --check tests/dashboard_harness.js`
- `git diff --check`
- No production `gateway.json`, runtime state, or identifier secret changes
- No live Strata settings writes

Release verification:

- Commit: `42925bc`
- Tag: [`v0.2.11`](https://github.com/geronimodennis/Strata-Gateway/releases/tag/v0.2.11)
- GitHub Actions: [run 52052897811](https://github.com/geronimodennis/Strata-Gateway/actions/runs/52052897811)
- PyPI: [strata-gateway 0.2.11](https://pypi.org/project/strata-gateway/0.2.11/)
- Ubuntu, macOS and Windows tests, build, Trusted Publishing and PyPI
  metadata/hash/clean-install verification: passed

## 0.2.10 — 26 December 2026

This release adds accessible skeleton loading states to the dashboard. Fleet
cards and selected-worker content now show theme-aware placeholders while the
first snapshot is loading, then replace them atomically with real content.
Failed initial requests retain the existing visible error and empty registries
retain the existing empty state.

Skeletons are available in both private and public dashboard modes, contain no
worker or telemetry data, support reduced-motion preferences, and preserve the
existing silent-polling/DOM-identity behavior after the first successful load.

Validation:

- Full strict suite: **554 passed, 0 failed**
- `-W error::DeprecationWarning`
- `git diff --check`, `py_compile`, and `node --check`
- No production `gateway.json`, runtime state, or identifier secret changes

## 0.2.9 — 25 December 2026

This release keeps previously discovered models visible and routable during
transient discovery timeouts or worker unloads. A known worker is no longer
marked `OFFLINE` solely because its `/v1/models` probe briefly failed when the
configured origin is unchanged and the prior route was healthy.

Inference remains a transparent, single-dispatch proxy: backend HTTP statuses,
error bodies and `Retry-After` headers are preserved, and no automatic retries
or request replay are introduced. Gateway `503`/`504` responses are reserved
for cases where no upstream HTTP response exists.

Validation:

- Full strict suite: **551 passed, 0 failed**
- `-W error::DeprecationWarning`
- `git diff --check`
- No production `gateway.json`, runtime state, or identifier secret changes

## 0.2.8 — 25 December 2026

This release adds the canonical `max_streams_per_client_per_server` setup and
configuration option. The cap is enforced per client identity and resolved
backend server, is hot-reloadable for new admissions, and defaults to `0` so
Strata Serve owns inference admission. The legacy `max_streams_per_ip` key
remains accepted as an alias when the canonical key is absent.

The first-run setup wizard now prompts for the stream cap, validates
non-negative integers, persists the canonical key, and includes it in the
redacted summary. Documentation covers the setting and operational behavior.

The embedded-browser sign-out regression is fixed: POST logout accepts an
opaque `Origin: null` only with `Sec-Fetch-Site: same-origin` and a valid Host.
Cross-site and mismatched origins remain rejected.

Validation:

- Full strict suite: **550 passed, 0 failed**
- `-W error::DeprecationWarning`
- `git diff --check`
- No production `gateway.json`, runtime state, or identifier secret changes

## 0.2.7 — 25 December 2026

Follow-up release for the post-v0.2.6 security review. Public monitoring now
uses the version-cached public overview in production, retained request timing
identifiers and finish reasons obey the telemetry string caps, and bounded
unlock/admin body readers use the public aiohttp stream API rather than a
private request attribute. Validation and publication evidence will be
recorded here after the release workflow completes.

## 0.2.6 — 24 December 2026

Release candidate following the v0.2.5 dashboard release. This release fixes
opaque-browser unlock loops: `Origin: null` is accepted only for the
unauthenticated unlock form when the browser reports
`Sec-Fetch-Site: same-origin`, while authenticated state changes remain
strict. Dashboard fetches now explicitly include the same-host session
cookie, so a successful unlock remains authenticated during admin polling.
Loopback host aliases are normalized narrowly and same-port only.

The candidate also carries the 24 December security review batch: finite
64 MiB request-body bounds with 64 KiB unlock/admin-form limits and read
deadlines, POST-based Origin-validated sign-out, a precomputed
Content-Security-Policy, Host validation before the image-file URL echo,
ingest-bounded monitoring memory (series, request rows, history ring, strings,
ids) with version-cached views, and the unreachable-worker OFFLINE verdict
(red status dot + exact uppercase label, aria-labelled).

Validation and publication evidence will be recorded here after the release
workflow completes.

## 0.2.5 — 23 December 2026

Published [GitHub release v0.2.5](https://github.com/geronimodennis/Strata-Gateway/releases/tag/v0.2.5)
at `4ffaa57b6d0bb0e4f0289cd9ca6895b641c1d072`. This release carries the
R1–R8 dashboard and security fixes from 0.2.4 plus the R7/R8 follow-ups and
Fleet rates dialog width fix. The configured `pageTitle` is visible beside the
SVG logo (sized to the heading's cap height), the unlock page uses a house icon
for Home, and CI logs now report skip reasons. Native P0.5 atomic admission
remains outstanding.

Local strict pytest: 497 passed. `python -m build`,
`python -m twine check --strict` on both files and
`python tools/check_release.py --dist <fresh-dir>` passed. [Manual
validation](https://github.com/geronimodennis/Strata-Gateway/actions/runs/51261070515)
passed Ubuntu, macOS and Windows (496 passed, one skip each) and built both
distributions. The skip is
`test_tailnet_peer_plain_http_is_admitted_like_any_peer` because hosted
runners have no Tailscale interface.

The [release workflow](https://github.com/geronimodennis/Strata-Gateway/actions/runs/51277542018)
passed all three OS test jobs (496 passed, one Tailscale skip each), tag/version
consistency, strict build checks, Trusted Publishing and
`tools/check_release.py --published` (README, both SHA-256 hashes, clean PyPI
install, `pip check`, CLI and module help). The [PyPI release](https://pypi.org/project/strata-gateway/0.2.5/)
serves both the wheel and sdist; the API confirms the description includes the
logo, badges, installation command and guide link. PyPI served a Client
Challenge in Chrome, so visual rendering remains unverified.

## 0.2.4 — 23 December 2026

See [R1–R8](review/REVIEW-TRACKER.md#independent-code-review--22-december-2026)
for local validation. Check existing aliases against the reserved formats in
[installation](installation.md) before deployment. The gateway wheel now bundles
the dashboard SVG. Native P0.5 atomic admission remains outstanding.

Published [GitHub release v0.2.4](https://github.com/geronimodennis/Strata-Gateway/releases/tag/v0.2.4)
at `e34138b16d5c3ff17639fe30e4478f9a63c4b697`. Local strict pytest: 497 passed
in 87.40 s. `python -m build`, `python -m twine check --strict` on both files
and `python tools/check_release.py --dist <fresh-dir>` passed. Installed wheel
rendered the bundled logo. [Manual validation](https://github.com/geronimodennis/Strata-Gateway/actions/runs/51245542978)
passed on Ubuntu, macOS and Windows (496 passed, one skip each; hosted skip
reason unreported) and built both distributions.

The [release workflow](https://github.com/geronimodennis/Strata-Gateway/actions/runs/51246120300)
passed Windows and Ubuntu. GitHub cancelled macOS before allocating a runner.
Confirmed no v0.2.4 on PyPI and retried job `158294007164` with its dependents.
The second macOS job `158301879852` also received no runner. PyPI still
listed 0.2.3 as latest before the second targeted retry. The visible-title
and Home icon follow-ups `9ca1b47` and `23958c3` are outside this tag.

**Published and verified.** Attempt 3 succeeded. Each OS reported 496 passes
and one skip. Tag/version consistency, strict build checks, Trusted Publishing
and `tools/check_release.py --published` passed (README, both SHA-256 hashes,
clean PyPI install, `pip check`, CLI and module help). The
[PyPI release](https://pypi.org/project/strata-gateway/0.2.4/) API confirmed
both files are available and the description includes the logo, badges,
installation command and guide link. PyPI served a Client Challenge in Chrome,
so visual rendering remains unverified.

## 0.2.3 — 22 December 2026

Published [v0.2.3](https://github.com/geronimodennis/Strata-Gateway/releases/tag/v0.2.3)
at `dd981ce` to [PyPI](https://pypi.org/project/strata-gateway/0.2.3/).
[Actions run 51052913483](https://github.com/geronimodennis/Strata-Gateway/actions/runs/51052913483)
passed the Windows, macOS and Ubuntu suites, build, Trusted Publishing and
post-publish checks. `python -m twine check --strict dist/*` and
`python tools/check_release.py --published` verified metadata, README, both
distribution hashes, clean installation, `pip check` and both CLI help commands.
The published README, SVG and three badges rendered in Chromium. Remaining
Phase 7 acceptance items below retain their individual status.

**Independent review, 19 December 2026 — acceptance pending. Release-blocker pass, 20 December 2026:** P0.5 is **BLOCKED** (atomic worker admission binding identity to generation needs the native Strata engine — no native change authorized; the two-layer mitigation is unchanged and verified). P1.19's harness is **strengthened** (expected success statuses, complete nested validation via `full_tree()`, strict/replay modes, negative-scenario checks); the first live re-run exposed four harness defects (stream id-check TypeError, divergence-direction swap, model-detail extension comparison, cross-run tool-id equality) — all fixed with regressions; the **final live re-run on strata-ally passed 110 checks: 0 failed, 8 recorded, 102 passed — all 16 operations PASS**. P1.18 remains open (immutable artifact content + worker-revision binding). P1.5 navigation persistence is implemented and browser-verified (12-item acceptance); P1.5 stays VERIFY for Dennis's final acceptance and the remaining live paired comparisons. Full suite **342 passed, 0 failed, 0 skipped** (`-W error::DeprecationWarning`). The Ally report contains 82 passing checks and four observations. Its image test confirms disabled behavior. The retained reports/parity-2026-12-18.json contains 28 operations and 90 checks (70 passed, 14 failed, six recorded). The historical 158-check success below is unverified against the retained file. A model name shared across workers cannot establish routing. See P0.5, P1.18 and P1.19 in the [review tracker](review/REVIEW-TRACKER.md). Earlier results below are historical claims.


Working report for the release gates. Every row carries dated evidence: the
command or procedure, the observed result and what remains. Rows advance only
on recorded evidence; a skipped test stays open. Baseline `390228c`, tracker
`docs/review/REVIEW-TRACKER.md` is the source of truth for item status.

## Release checklist (plan Phase 7)

| Required capability | Status | Evidence |
|---|---|---|
| Automatic discovery | EVIDENCED (mock + live probes) | Registry discovery publishes routes from `/v1/models` + `/status` with staged publication (P0.2): `tests/test_registry.py` (22), `tests/test_reload.py`; live 18 Dec: both workers' `/v1/models` republished by the gateway catalog with stable public IDs, limits equal to the worker's own report (parity run `models_list`, both servers PASS). Before/after model-list change without manual ID edits: `test_public_ids_opaque_and_stable_across_restart`, `test_expected_model_swap_during_check_fails_closed` (discovery refresh republishes the new load). |
| Model routing | OPEN | Require receiver-side traces with duplicate model IDs and a worker admission guard. See P0.5 and P1.19. |
| Streaming and tools | PARTIAL — streaming EVIDENCED live; OpenCode tool round trip open (V4/P1.15) | Live parity 18 Dec: chat/messages/responses streams through the gateway match the native on event order (family-collapsed), terminal events and usage structure on both workers; `chat_tools` parity on both workers (see below). Exact event-order enforcement is deterministic in `tests/test_dialects.py` (no `[DONE]` in Messages/Responses; single `data: [DONE]` in chat). Remaining: a completed OpenCode tool conversation (V4) and the installed-client picker check (P1.15). |
| Consolidated dashboard | EVIDENCED (browser-verified 18 Dec) | P1.16 fix + 9 regression tests (`tests/test_dashboard.py`), in-app browser acceptance on disposable single/dual gateways: adaptive admin dashboard, drill-down, outage/recovery, sign-out, zero console errors (evidence log 2026-12-18). Live two-server view under V4. |
| Per-server speeds | OPEN | Phase 4 paired live comparison (≥30 paired trials, median/p95 TTFT and decode throughput, direct vs proxied) not yet run. P1.9 measurement fix verified in tests; live comparison pending. |
| Health detection | EVIDENCED (mock + live probes) | `tests/test_registry.py`/`test_proxy.py` (busy vs ready without generating, fail-closed states, recovery); live 18 Dec: `/health` on both workers answers under the model-change lock (P0.5), gateway admission distinguishes loaded/unloaded/busy. Timed-failure and authorization suites green. |
| Tailscale | OPEN | Phase 5 setup and remote-client/worker tests, including denied access (V3/V4). Loopback bind is the current default; the centralized ingress trust rule (P0.4/P1.7) already covers Serve/Funnel on loopback ingress. |
| No LiteLLM | EVIDENCED | `pip list --format=freeze` (18 Dec): no `litellm` package in `.venv`; runtime dependencies are stdlib + aiohttp 3.14.5 only. The parity harness additionally uses the pre-installed `openai`/`anthropic` SDKs for SDK-dialect checks (dev-side, not a gateway dependency). Clean-install run recorded for `docs/installation.md` (V3 evidence, 17 Dec). |

## Worker inventory (18 December 2026, live, read-only probes)

Per-worker observations recorded against the native route handlers
(`D:\Development\Strata` @ `51c71e19b53e`, `v0.2.32-19-g51c71e19b`).
Credentials and tailnet addresses stay in `gateway.json`; this table records
capabilities only.

| | strata-zf13 | strata-mf |
|---|---|---|
| Loaded model | `qwen4_iq3_xxs` (262144 ctx, 262136 out) | `qwen4_iq3_xxs` (262144 ctx, 262136 out) |
| Engine version | **0.1.79** | **0.1.80** |
| Owner-key auth | **required** (Bearer) | **open** (no key) |
| Dialects (`/v1/status`) | chat/completions, messages, responses | chat/completions, messages, responses |
| Vision | enabled + available (`/v1/models` reports `["text","image"]` input) | enabled + available (same report) |
| Image generation | **disabled** (`/v1/status` `image_generation.enabled: false`; `/v1/images/generations` → 404 `images_not_set_up`) | **disabled** (same) |
| Structured output | json_object + json_schema (prompt_and_validate, no constrained decoding) | same |
| Concurrency | serving 1 | serving 1 (queues under concurrent load → native 409/429 backpressure) |
| `/completion` (raw) | 404 `raw completion requires hy4-flash` — hy4-only route, not enabled on this fleet | same |
| Aliases (`V1_V1_ALIASES`) | `/v1/v1/messages`, `/v1/v1/messages/count_tokens` → same handlers (gateway mirrors both) | same |

Capability distinction (P1.17): the two workers differ in **auth channel**
(keyed vs open) and **engine version** (0.1.79 vs 0.1.80); both serve the same
vision model with image generation disabled. The catalog publishes exactly
this: verified fields from each worker's own report, `tool_calling`/
`reasoning` null unless declared, never inferred from names or context size.

strata-ally (registered 18 December; the owner's live-parity worker from
19 December, used exclusively per owner directive): `qwen4_iq3_xxs`
(262144 ctx / 262136 out), engine **0.1.80**, **open** auth, vision
enabled + available, image generation **disabled**, dialects
chat/completions + messages + responses, json_object + json_schema structured
output, serving concurrency 1. Same capability profile as strata-mf.

## P1.19 direct-versus-gateway acceptance (18–19 December 2026)

**Harness.** `tools/parity.py` — for every worker and operation, identical
synthetic requests go straight to the worker (native credentials) and through
an in-process gateway instance built from `gateway.json` (read-only; owner key;
public IDs; ephemeral port; production builders; no instance lock, no config
write, no interruption of loaded models). Compared: schema (key/type trees),
event order (family-collapsed sequences), terminal events, usage presence and
structure, error status/envelope/codes, options behaviour (`max_tokens` bound
honoured), and the receiving worker (the `model` field every generation must
report). Live runs are non-deterministic: content-block counts and
completed-vs-incomplete outcomes may differ between two runs and are recorded,
not required; exact event order is enforced deterministically by
`tests/test_dialects.py` against the mock.

**Harness strengthening (20 December 2026, per the independent review).** The
review found that a stubbed HTTP 500 produced only a passing status match and
that `key_tree` treated a missing second-element field and a deep missing
`arguments` field as equal. `tools/parity.py` now splits the bounded display
tree (`key_tree()`, report only) from the complete validation tree
(`full_tree()`, every required key at every depth). `conditional_check` gained
a strict/replay mode (identical upstream bytes ⇒ field presence must match
exactly). `compare_plain_json` and `compare_stream` gained `expect_status`
plus complete structure validation via `full_tree()` and strict mode;
`compare_stream` also checks required identifiers and terminal-event
structure. `error_checks` gained `expect_status`/`expect_code`/`expect_type`
for negative scenarios. Every run function (`run_model_detail`,
`run_models_list`, `run_count_tokens`, `run_chat`, `run_v1_v1_alias`,
`run_error_shapes`, `run_images`) now carries an explicit expected status and
full validation. Regression coverage in `tests/test_parity_tool.py` (11 tests).

**First live re-run (20 December 2026, strata-ally) — harness defects found
and fixed.** The first re-run of the strengthened harness (80 checks: 7 failed,
4 recorded, 69 passed) exposed four harness defects, all fixed with regressions:
(1) `checks += _stream_id_checks(...)` raised `TypeError("'Check' object is not
iterable")` on all three stream ops — now appended; (2) `_first_divergence` had
the missing/extra sets swapped relative to their labels — corrected;
(3) `run_model_detail` compared the raw bodies, failing on the documented
side-specific extensions (native `architecture` + `meta.llamaswap` vs gateway
`capabilities`) — both extensions are now stripped, the shared standard fields
are validated completely, and a new `capability_modalities_match` check
verifies the gateway's verified modalities mirror the native architecture;
(4) `tool_call_ids_match` demanded cross-run equality of ids the native mints
randomly per request — replaced by `tool_call_ids_format` (presence + native
`call_` format on both sides; exact equality only in strict replay mode); and
`error_envelope_structure_match` demanded identical key sets across documented
divergences (native `param` on model errors, gateway `code` on every structured
error) — replaced by `error_envelope_core_fields` (message/type strings
required on both sides) plus `error_envelope_extras_recorded` (recorded,
ok=None).

**Result — final live acceptance, strengthened harness (20 December 2026,
strata-ally exclusively per owner directive; no load change).**
`.venv\Scripts\python.exe tools\parity.py --server strata-ally --out parity-strata-ally-20dec.json`
→ **110 checks: 0 failed, 8 recorded, 102 passed — all 16 operations PASS.**
The 8 recorded checks are the documented divergences: chat unknown-model code
(native `model_not_found` vs gateway `unknown_model`, both 404), malformed JSON
(native no-code vs gateway `malformed_request`, both 400), images
`images_not_set_up` (identical codes on both sides), the recorded envelope
extras (native `param` / gateway `code`), and one conditional-field variance
(the direct run produced `reasoning_content`, the gateway run did not — the
native builders add it only when the model reasoned; the gateway forwards
bytes untouched). The report is preserved locally
(`parity-strata-ally-20dec.json`, gitignored).

**Command (two-worker run, 18 December).**
`.venv\Scripts\python.exe tools\parity.py --out reports\parity-2026-12-18.json`

**Result — final live acceptance (19 December 2026, strata-ally exclusively
per owner directive; no load change, no inference sent to other servers).**
`.venv\Scripts\python.exe tools\parity.py --server strata-ally --out parity-strata-ally.json`
→ **86 checks: 0 failed, 4 recorded, 82 passed — all 16 operations PASS.**
The 4 recorded checks are the documented error-code divergences listed below
(chat unknown-model, malformed JSON); the model_detail and images error codes
are identical on both sides. The report is preserved locally
(`parity-strata-ally.json`, gitignored — no credentials or private endpoints
in the committed record; sanitized summaries live here and in the tracker).

**Historical two-worker evidence (18 December 2026, pre-ally directive).**
The zf13+mf run (keyed auth + engine 0.1.79 vs open auth + 0.1.80 — workers
with different capabilities) completed **158 checks, 150 passed, 8 recorded,
0 failed**; native 429/409 backpressure passed through untouched. A same-day
re-run met a congested zf13 (a user job occupying its single serving slot —
deadline timeouts external to the gateway; every mf operation passed).

**Conditional-field policy (run variance, not a parity break).** The native
builders (`openai_collect`, `anthropic_collect`, the Responses route) add
`reasoning_content` / thinking blocks / reasoning items / `timings` /
`strata_*` only when the model produced them in that run, and the gateway
forwards bodies byte for byte — so presence may differ between two live runs
of the same request. The harness records such differences
(`conditional_fields`, ok=null) and keeps every other key strictly compared.
Evidence: the first ally chat_tools run failed schema_match on
`reasoning_content`; an immediate re-run of the identical request passed
5/5. Regression tests: `tests/test_parity_tool.py` (6). Full suite after the
change: **295 passed, 0 failed, 0 skipped** (67.4 s,
`-W error::DeprecationWarning`).

**Operations covered per worker.** `models_list`, `model_detail` (+404 shape),
`chat_plain`, `chat_stream`, `messages_plain`, `messages_stream`,
`responses_plain`, `responses_stream`, `count_tokens`, `chat_tools`,
`images_generations` (conditional — both workers report the capability
disabled, so both sides answer 404 `images_not_set_up`: the conditional path
is verified as unsupported-feature parity), `v1_v1_alias`, `error_shapes`
(unknown model, malformed JSON, missing model), `sdk` (OpenAI + Anthropic SDKs
against both sides), `concurrent_streams` (four simultaneous streams across
both workers; native backpressure 409/429 passes through untouched),
`midstream_disconnect` (client drops after the first event; follow-up succeeds).

**Recorded intentional divergences (not parity failures).**
- Unknown model on chat: native `model_not_found` vs gateway `unknown_model`
  (both 404 with an `error` envelope; the gateway code is its own).
- Malformed JSON: native error carries no code; gateway `malformed_request`
  (both 400).
- Missing model: the gateway requires the model field (400 `missing_model` —
  it never picks an arbitrary worker); the native defaults to the loaded
  model.
- `/completion` is not proxied: hy4-flash-only natively (404 on this fleet);
  the gateway answers its unknown-route 404.
- Responses terminal: a run may end `response.completed` or
  `response.incomplete` at the token cap; both are normal outcomes.

**Remaining (blocked, recorded).** Unloaded-model and model-swap live checks
touch the worker's load; the owner directive keeps the loaded model untouched
(no restart/unload/replace), so they stay open until an authorized window
allows a load change. Their semantics are covered by the mock suite:
`test_expected_model_*`, stale-identity and guard tests
(`tests/test_proxy.py`, `tests/test_registry.py`). The OpenCode client round
trip is P1.15/V4, not P1.19.
