# Phase 1 — Backend contract (verified)

Verified 2026-12-16/17 against `docs/DETAILS.md`, live probes, source reading, and
sanitized fixtures in `fixtures/mf/` and `fixtures/ally/`. Companion record:
`docs/phase1-environment.md`.

## Upstream

- Repo `https://github.com/Niko1221/Strata`, cloned to `D:\Development\Strata`.
- Revision `51c71e19b53e8628e2c54809a497d2d75525a7c5` (main; `v0.2.32-19-g51c71e19b`).
- Layout: `terminal/` Python CLI + API server; `engine/` C++ inference (CUDA/HIP/Metal/SYCL),
  downloaded per GPU; `app/` desktop app.

## Process architecture (from source)

- CLI: `terminal/strata.py` → `strata_cli/cli.py`, argparse `sp.add_parser(...)` dispatch.
  The plan's `strata gateway` subcommand slots in there.
- Server: `terminal/serve/server.py` — **stdlib `socketserver` + threads**, not async.
  Handlers split across `serve/server_parts/{base,core,http_api,openai_api,anthropic_api}.py`.
- Engine boundary: one resident `strata --serve` subprocess; `Engine.generate(prompt_ids,
  max_new, sampling, cancel) -> iterator of token ids` over **stdin/stdout**. `MockEngine`
  makes every API path testable without a GPU.
- Web UI: `terminal/serve/web/` is a **static bundle** (`index.html`, `app.js`, and a
  standalone `monitor.html` + `monitor.js` + `experts.js`). The monitor is separable from
  the chat app — Phase 4 can serve a scoped copy against gateway data URLs.

## Timing source (Phase 1 item 3 — resolved)

The engine prints a DONE line per request; `StrataEngine._parse_done`
(`terminal/serve/server.py:1419`) parses it into the `/metrics` request records:

| Position | Field | Notes |
| --- | --- | --- |
| 1-5 | `generated`, `prompt_tokens`, `prompt_ms`, `decode_ms`, `finish` | always present |
| 6-8 (≥9) | `drafts_accepted`, `drafts_offered`, `reused` | engine 0.1.3+ |
| 9-10 (≥11) | `hits`, `lookups` | decode hit rate |
| 11-13 (≥14) | `ram_blobs`, `file_blobs`, `file_mb` | engine 0.1.31+ |
| 14 (≥15) | `prompt_read` | #471, engine 0.1.36+: tokens actually read (uncached) |
| 15 (≥16) | `offloaded` | #588, engine 0.1.39+ |
| rest | `chunk=`, `experts_streamed=` | key=value |

- **Phase boundary**: `prompt_ms` ends prompt evaluation, `decode_ms` covers generation.
  `first_engine_token_s` in request records is time-to-first-token.
- **Cached tokens**: `reused` (request records), `cache_n` / `prompt_tokens_details.cached_tokens`
  (response `timings`/`usage`).
- **Speculative drafts**: `drafts_offered` / `drafts_accepted` (records), `draft_n` /
  `draft_n_accepted` (response timings). Both engines here: 0.1.80, MTP drafting.
- **Accepted output**: `output_tokens` / `engine_generated` (records), `predicted_n` (timings).
- `serve/telemetry.py` samples hardware once per second (NVML / ADL2 / IOKit + psutil),
  keeping 60 readings for Monitor sparklines.

**Conclusion**: the plan's required measurements (monotonic-ish timestamps via `time`,
request `id`, `prompt_read`, `reused`/`hit_rate`, `output_tokens`, `prompt_ms`/`decode_ms`,
live `tok_s`/`prefill_tok_s_mean`) are all natively reported. No engine rebuild is needed
for the core dashboard; the gateway must tolerate version-gated missing fields (older
engines lack `prompt_read` etc.).

## HTTP contract (live-verified)

Default server address `http://127.0.0.1:8080` (our fleet uses `:8081`).

| Route | Verified behavior |
| --- | --- |
| `GET /health` | `{status, max_context, model, family, images, api_key, image_generation, loaded, service}` |
| `GET /v1/models`, `/models` | OpenAI list, **only the loaded model**; entry: `id, object, created, owned_by, status.value, max_model_len, context_length, max_context_length, limit{context,output}, meta{n_ctx, llamaswap.max_output_tokens}, architecture{input_modalities,output_modalities}` |
| `GET /v1/models/{id}` | single entry or 404 |
| `GET /props` | `default_generation_settings, total_slots, model_alias, chat_template` |
| `GET /status` | `{busy, queued, phase, prompt_tokens, generated, max_tokens, reasoning_recoveries, thinking_budget, tool, tail, elapsed_s}` |
| `GET /slots` | `[{id, n_ctx, is_processing, n_prompt_tokens}]` |
| `GET /metrics` | `{engine{...version...}, live{...}, requests[...]}` — everything the Monitor tab shows; Prometheus via `Accept: text/plain` |
| `POST /v1/chat/completions` | OpenAI chat, stream + non-stream, tools; **ignores the request `model` name** (one server = one model) |
| `POST /v1/messages`, `/v1/responses` | Anthropic + Responses APIs (gateway rejects per plan) |
| admin | `POST /load`, `POST /unload`, `POST /slots/0?action=save\|restore`, `/mcp`, `/api-monitor`, `/api/requests` |

Auth: `"api_key"` in config or `STRATA_API_KEY`; Bearer header; multiple keys allowed
(`"api_keys"` per-key limits). Without a key, Host checks apply (DNS rebinding guard);
with a key, the key decides. `X-Accel-Buffering: no` on streamed answers.

### Streaming shape (fixture-verified)

- Comment keep-alives (`: keep-alive`) while queued/reading long prompts.
- `data:` chunks: `chat.completion.chunk` with `delta.role`, `delta.content`,
  `delta.reasoning_content` (thinking), and `delta.tool_calls[]` — first chunk carries
  `index, id, type, function.name, arguments:""`, later chunks append `function.arguments`
  fragments.
- Final chunk: `delta:{}`, `finish_reason` (`stop` | `tool_calls` | `length`), `usage`
  (incl. `prompt_tokens_details.cached_tokens`, `completion_tokens_details.reasoning_tokens`)
  and `timings{cache_n, prompt_n, prompt_ms, prompt_per_second, predicted_n, predicted_ms,
  predicted_per_second, draft_n, draft_n_accepted}`.
- Terminal marker: a single `data: [DONE]`.

## Live fleet (verified 2026-12-16/17)

| Endpoint | Role | Findings |
| --- | --- | --- |
| `http://100.106.3.72:8081` (`mf`, minisformv3) | tailnet Strata server | `qwen4_iq3_xxs`, ctx 262144, no api_key, engine **0.1.80**, images yes |
| `http://100.65.143.117:8081` (`ally`, rogallyden) | tailnet Strata server | `qwen4_iq3_xxs`, ctx 262144, no api_key, engine **0.1.80**, images yes |
| `https://ai.dgenticdrive.com` | public HTTPS, API key required | **separate instance** (different `created`, `api_key: true`), same model `qwen4_iq3_xxs` |

- OpenCode (`~/.config/opencode/opencode.json`, read-only reference) uses
  `@ai-sdk/openai-compatible` against `https://ai.dgenticdrive.com/v1` → the gateway's
  `POST /v1/chat/completions` is the required route (Phase 1 verification ✓).
- API keys live in `~/.config/opencode/secrets/*.txt`; never committed, never in URLs.
- Both tailnet servers were busy during capture (long prompts, 100K+ tokens) — the fixtures
  therefore also exercise the queued-request path (keep-alives before first chunk).

## Gateway implications

- Terminal's server is stdlib/threaded, so the gateway is a **standalone async Python
  process** (aiohttp) reusing Strata's *conventions* (routes, auth semantics, metric names,
  monitor UI bundle), not its server code. It runs independently of inference.
- Model identity translation is mandatory: backends ignore the requested `model`, so the
  gateway resolves the public ID (an opaque `m_` token over a dedicated local secret — the
  readable `server--model` scheme was replaced under P0.6) and forwards the backend's
  original ID.
- Mock servers: `gateway/mock_server.py` (factory; N independent instances; `/__control`
  API) mirrors the verified contract including the ignored-model behavior.

## Open items (Phase 1 remainder)

- Terminal build version per machine — not exposed over HTTP; run `strata --version` on
  `mf`/`ally` (needs shell access on those nodes) or read the installed version file.
- Remote hardware inventory (CPU/RAM/GPU/driver) for both tailnet nodes.
- Unloaded-model and disconnected-client captures against a real server (mock coverage
  exists; real-server repeats pending).
- Tailscale Serve/Funnel mapping audit (Phase 5 prerequisite).
