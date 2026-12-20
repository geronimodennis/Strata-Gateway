# Strata Monitor and About API map

Source reviewed 19 December 2026 at Strata revision 51c71e19b. Inspect terminal/serve/server.py (8050–8079, 8266–8273, 8309, 8366, 8388 and _config_get), terminal/serve/web/app.js (poll, renderAbout, model settings, shared defaults) and terminal/serve/runconfig.py (EDITABLE and view).

Native paths below are relative to a configured Strata worker. The gateway's /admin/config describes the gateway itself. Publish only approved fields to authenticated admins. The owner authorized worker settings management on 19 December. This supersedes the earlier read-only worker settings proposal.

## Using the dashboard

After restarting the gateway with the updated code, sign in and choose **Details** on a worker. Switch between **Monitor**, **About** and **Settings**. Show retained requests expands the shared sample on the next polling cycle. An empty sensor history produces no chart. The temperature bar uses a 100 °C scale, and the experts bar measures the expert cache against total GPU memory. RAM turns red above 92%. The generating bar measures the configured output budget consumed, not estimated time remaining.

**Shared defaults** affect future requests across clients on that worker. Available fields are temperature, top_p, top_k, seed, max_tokens, reasoning_budget_tokens, reasoning_effort and experimental_speed_projection. The worker validates model-specific options. **Model configuration** changes persist on the worker and apply at the next model start. The gateway never restarts a model automatically. Enabling api_monitor can retain prompt and answer content on the worker. Treat it as a privacy-sensitive option.

Review and save shows the selected worker and changed fields for confirmation. Reset fields to defaults stages a change until confirmed. Undo last save restores the previous values for the changed keys only when the revision still matches. The gateway holds one backup per worker and scope in memory, bounded to 128 entries. A gateway restart clears this history. Native Strata additionally backs up changed run files. If a write times out, reload and verify before retrying. Editing directly on the worker during a save can race the gateway because native writes have no conditional revision parameter.

Gateway endpoints are GET and POST /admin/worker/settings?server=NAME and /admin/worker/config?server=NAME. They exist on the combined and legacy private listener only. The gateway authenticates the owner and creates a separate server-side request using the configured worker key. GET returns fields, revision and optional undo values. POST requires JSON, X-Strata-Confirm set to worker-settings, the current revision, confirm set to true and a changes object or rollback set to true. Browser sessions require a matching Origin. No generic worker URL forwarding is available.

## Monitor

GET /metrics with Accept application/json supplies a shared snapshot. Native app.js schedules the next poll after one second. Use one non-overlapping poll per monitored worker, independent of viewer count. Report sample age and partial failure. GET /metrics?requests=all expands the default last 12 rows to the retained window. Use a bounded shared history or replace one regular poll with the expanded sample. Never fetch full history on every viewer tick.

| Widget | Snapshot fields and handling |
|---|---|
| State and progress | live.state, phase, queued, prompt_read, prompt_total, generated, max_tokens and elapsed_s. Display explicit missing values. |
| Speed | live.tok_s and live.prefill_tok_s_mean, plus history series. Keep native speed separate from gateway rolling rates. |
| Session averages | totals.since, requests, prompt_tokens, reused, output_tokens, prompt_ms and decode_ms. Divide fresh prompt tokens by active prompt seconds and output tokens by active decode seconds. Native decode average requires output_tokens greater than max(1, requests). Guard zero denominators. |
| Hardware | hardware.gpu_util, gpu_mem_used, gpu_mem_total, gpu_temp, gpu_power, cpu, ram_used, ram_total, disk_read_mb and disk_write_mb. Use hardware_static for device names, cores and threads. Use history for trends. Missing PCIe data is unavailable. |
| Context and experts | engine.max_context, live.reused, prompt_read and generated. Verify phase semantics against the native gauge before summing. engine.expert_slots and expert_cache_mib provide expert count and memory. |
| Recent requests | requests[].time, finish, prompt_tokens, reused, output_tokens, prompt_ms, decode_tok_s and duration_s. Prefill = 1000 × (prompt_tokens − reused) / prompt_ms for positive fresh tokens and time. Use requests_kept for retention. |
| Cache | conversation_cache.last_reused, last_prompt, reused_tokens, prompt_tokens, requests_reused and requests. Keep window and lifetime counters separate. |

## About

- Reuse engine.model, version, max_context, kv, kv_resident, expert_slots, expert_cache_mib, spec, drafting, mtp_max, lookup and images. Native MTP draft count is max(0, numeric mtp_max or numeric spec minus one), meaning a reported mtp_max of 3 displays two draft tokens. Check that MTP is active. Use hardware_static plus hardware for the host card.
- Native connection URLs come from browser location.origin. Show the external gateway base URL with any deployed prefix, append /v1 for OpenAI, and give the gateway's routable ID. Never copy private worker URLs into public views.
- GET /config returns a file label, keys[] and note. Each entry has key, value, kind, help and optional choices. Null means inherited default. A missing run config returns 404. These are persisted settings for next model start, not proof of current runtime values. Omit the file label and sensitive values from browser responses.
- GET /settings returns shared and defaults for shared client settings. Keep these separate from persisted run options and browser-local theme/language. Fetch settings on demand and cache by worker revision. Do not expose keys, arbitrary defaults or raw settings.
- GET /v1/telemetry is a normalized alternative accepting a telemetry key or ordinary worker key when configured. It does not imply telemetry-only access to /metrics or /config. GET /status can include generated text. Never relay raw status. GET /props can include the chat template. Avoid unnecessary polling.

## Context gauge and rate rules

Follow contextParts in terminal/serve/web/app.js. Set capacity from engine.max_context and P from live.prompt_tokens. Keep phase progress separate from context occupancy.

| Phase | Cached | Newly read | Answer |
|---|---|---|---|
| Reading | min(live.reused, P) | clamp(live.prompt_read − cached, 0, P − cached) | 0 |
| Generating | min(live.reused, P) | P − cached | max(0, live.generated) |
| Idle | Last prompt plus output if available and engine generation has not changed | 0 | 0 |

Used = cached + newly read + answer. Free = max(0, capacity − used). Round the displayed percentage to the nearest integer and cap at 100. With unknown capacity show unavailable. Warn from 85% and indicate overflow separately, scaling only the drawn arcs. Reading progress uses prompt_read / prompt_total. Generation budget progress uses generated / max_tokens. Omit percentages for missing denominators. Never add cached tokens to a prompt count that already includes them.

Example test with capacity 1,000, P = 600 and 400 reused. During reading at prompt_read = 450, show 400 cached, 50 newly read and 45% occupied. At 250 generated, show 400 cached, 200 newly read, 250 answer, 150 free and 85% occupied. Reset after a generation change. During generation use live.tok_s. Label idle fallback averages as historical.

## Persisted setting inventory

The reviewed runconfig.EDITABLE declares these 18 keys. Use the deployed response to detect available keys. Never automatically publish new fields.

| Group | Keys |
|---|---|
| Sampling | sampling.temperature, sampling.top_p, sampling.top_k, sampling.min_p |
| Reasoning and limits | reasoning_budget_tokens, fit_max_tokens, anthropic_thinking, effort_position |
| Memory and speculation | slot_cache_mib, conversation_cache_gb, vram_reserve_mib, mtp |
| Lifecycle and behavior | aliases, idle_unload_s, lazy_load, engine_silence_s, api_monitor, open_browser |

Preserve explicit false and zero. Display inherited defaults separately from unreadable, unsupported or missing settings. Submit changed keys only for persistent settings. For shared settings preserve other known keys, as the worker replaces the complete defaults object.

## Implementation and acceptance under P1.5

1. In gateway/metrics.py normalize approved fields from both fixtures. Store bounded history by worker revision. Reject late data from previous selections or replaced workers. Keep request text, tool arguments, raw paths and secrets out of snapshots.
2. In gateway/app.py extend the existing authenticated metrics view. Keep worker settings in separate owner-only routes resolved through the registry. Allow only fixed upstream paths, use the selected worker credential and disable redirects. A settings failure must leave monitoring and inference functional. Never reuse the gateway configuration endpoint for worker configuration.
3. In gateway/dashboard.py retain the fleet overview and worker selector. Present Monitor and About as distinct views. Match the native hierarchy with a phase strip, speed and hardware cards, context gauge, request table, cache summary and grouped About sections. Preserve selection, expanded rows, scroll and focus. Show stale age and recovery per panel. Avoid simultaneous overlapping polls.
4. Test both listener modes, anonymous isolation, per-worker credential separation, HTTP 401/404/500, timeouts, unavailable hardware, empty history, counter resets, warm cache, model switches, logout and multiple viewers. Verify that worker traffic stays independent of viewer count. Exercise the rendered controls in a real browser at desktop and mobile widths.
5. Record evidence in [REVIEW-TRACKER.md](../review/REVIEW-TRACKER.md). Compare readings for the same worker and sampling interval. Label native current values, rolling rates and completed request averages separately. Keep untested conditions open.

## Verification boundary

Both saved fixtures under fixtures/ally and fixtures/mf contain the Monitor groups inside metrics_after.json under json. The live response uses the groups directly. The review environment could not connect to strata-ally on 19 December. Confirm HTTP status, available fields, native calculations and disabled sensors on the deployed build before closing P1.5. Use read-only requests and redact diagnostics.
