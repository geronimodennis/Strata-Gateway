# Strata Gateway — installation guide

Verified on Windows 11 (build 26200) with Python 3.12, 2026-12-17. The gateway is a single
asynchronous Python process in front of one or more Strata servers: an OpenAI-compatible
endpoint for OpenCode plus a private admin dashboard and a public read-only listener. It
runs independently of inference — restarting or upgrading the gateway never touches loaded
models.

Dependencies: Python standard library + `aiohttp` only. No LiteLLM, no database, no Redis,
no GPU stack, no model weights inside the gateway.

## 1. Requirements

| Item | Requirement |
| --- | --- |
| OS | Windows 10/11 (target platform). Linux/macOS also work; the single-instance lock path differs (`/tmp/strata-gateway.lock`). |
| Python | 3.12 or newer |
| Network | Two free TCP ports (defaults: private `8080`, public `8085`). Loopback bind by default; use Tailscale Serve for remote access. |
| Strata servers | At least one reachable Strata server (`http(s)://host:port`). Optional: Tailscale for tailnet servers. |

## 2. Install

From a clone of this repository:

```powershell
git clone https://github.com/geronimodennis/Strata-Gateway.git
cd Strata-Gateway
python -m venv .venv
.venv\Scripts\activate
pip install .
```

`pip install .` installs the `strata-gateway` console script (equivalently:
`uv venv --python 3.12 .venv; uv pip install .`). Verify:

```powershell
strata-gateway --help
```

Running from source without installing also works:

```powershell
.venv\Scripts\python.exe -m gateway --help
```

### Dependencies

`pip install .` resolves and installs everything — there is no separate dependency step.
For reference, the complete set:

| Purpose | Package | Installed by |
| --- | --- | --- |
| Runtime (HTTP client/server) | `aiohttp>=3.14,<4` | `pip install .` |
| Runtime (transitive, automatic) | `aiohappyeyeballs`, `aiosignal`, `attrs`, `frozenlist`, `idna`, `multidict`, `propcache`, `yarl` (+ `typing-extensions` on Python < 3.13) | pulled in by aiohttp |
| Tests only | `pytest>=9,<10`, `pytest-asyncio>=1.5,<2` | `pip install --group dev .` |

All packages ship prebuilt wheels — no compiler is needed. Manual alternatives:

```powershell
# runtime only (e.g. running from source without installing the package)
pip install "aiohttp>=3.14,<4"

# development environment (tests + benchmarks; requires pip 25.1+)
pip install --group dev .
# or equivalently
pip install pytest pytest-asyncio
```

Not required and deliberately absent: LiteLLM (service, library or registry), any
database/Redis driver, psutil (the resource benchmark uses Win32 calls via `ctypes`),
numpy, and any GPU/inference stack.

## 3. Configure

Copy the sample and edit it — the real config is `gateway.json` and is git-ignored, so it is
never committed:

```powershell
Copy-Item gateway.json.example gateway.json
notepad gateway.json
```

Key fields:

| Field | Meaning |
| --- | --- |
| `listen` | Bind address. Default `127.0.0.1` (loopback). |
| `port` | Private listener: generation + admin + dashboard. Default `8080`. |
| `public_read_only_port` | Anonymous read-only listener. Default `8085`. |
| `api_key` | The one owner key (top level only). No environment or CLI override, no fallback. |
| `servers[].name` | Stable label used in public IDs (`name--model`). Unique. |
| `servers[].origin` | Strata server base URL (`http://` or `https://`). |
| `servers[].api_key_env` | Name of the environment variable holding that server's key. |
| `servers[].api_key` | Inline server key (alternative to `api_key_env`). |
| `servers[].expected_model` | Opt-in guard: reject admission if the backend's model changed. |

Secrets: prefer `api_key_env` so keys live outside the file. The gateway **fails closed** —
a missing or empty environment variable aborts startup with a message naming the variable:

```
gateway: servers[1].api_key_env names STRATA_REMOTE_KEY, which is unset or empty
```

Set such variables in the environment that launches the gateway (system/user environment, or
a service wrapper). Never put keys in URLs or browser logs.

## 4. Run

```powershell
strata-gateway --config gateway.json
# or
python -m gateway --config gateway.json
# more logging while diagnosing:
strata-gateway --config gateway.json --log-level DEBUG
```

**Single instance.** Exactly one server instance runs per machine, regardless of config path,
working directory or account. A native OS lock (`%ProgramData%\Strata-Gateway\gateway.lock`
on Windows, `/tmp/strata-gateway.lock` elsewhere) is taken before anything else starts. The
OS releases it when the owning process dies, so a crashed instance never blocks the next one.
Exit codes:

| Code | Meaning |
| --- | --- |
| `0` | Normal stop (Ctrl+C or termination). |
| `2` | Configuration error (message names the offending field). |
| `3` | Another instance is already running (the lock path is printed). |
| `4` | The lock itself could not be established (permissions/filesystem) — reported, never bypassed. |

Ctrl+C stops the gateway cleanly; Strata servers keep their loaded models.

## 5. Access

Two listeners, same in-memory model directory and metrics:

| Listener | Default | Who | What |
| --- | --- | --- | --- |
| Private | `127.0.0.1:8080` | Owner key (Bearer) | `POST /v1/chat/completions`, `GET /v1/models`, `GET /health`, dashboard `GET /admin`, `GET /admin/servers`, `GET /admin/metrics`, `GET /admin/config` |
| Public | `127.0.0.1:8085` | Anonymous | `GET /health`, `GET /v1/models`, `GET /public/overview` — read-only; never generation, never unlock; payloads exclude keys, addresses, raw errors, prompts and versions |

The owner key unlocks the private listener for both inference and admin access; a missing or
wrong key gets `401` before any backend call. The public listener has no admin or generation
routes at all — privileged requests get `404`, even with a valid key.

OpenCode: point an `@ai-sdk/openai-compatible` provider at the private listener, e.g.
base URL `http://127.0.0.1:8080/v1` with the owner key as the API key.

For remote access, put the private listener behind Tailscale Serve (keep it off Funnel) and
the public listener behind a dedicated HTTPS ingress; keep loopback as the default bind.
(Phase 5 of the plan — mapping setup and host checks.)

## 6. Operate

**Config hot reload.** Edit `gateway.json` and save: the gateway watches the file natively,
debounces bursts by 500 ms, validates the whole file, and swaps the live config atomically.
The owner key, server set, monitoring interval, probe timeout and alias changes apply live;
the old owner key is invalidated immediately. Listener fields (`listen`, `port`,
`public_read_only_port`) are flagged **Restart required** and are never half-applied.

On an invalid edit nothing changes: the last known good config stays active, and the problems
appear in the terminal and on the private dashboard (`GET /admin/config`) with JSON path, line
and column — never on the public listener. The gateway never writes the config file back.

**Key rotation.** Edit `api_key` in `gateway.json`; it applies live. Stop/edit/restart remains
the conservative procedure. Old keys and sessions fail immediately after the swap.

**Updates.** `git pull`, then reinstall into the same virtualenv:

```powershell
.venv\Scripts\activate
pip install .
```

Restart the gateway (Ctrl+C, then start again). Loaded Strata models are untouched.

## 7. Verify an installation

```powershell
# both listeners answer
curl http://127.0.0.1:8080/health
curl http://127.0.0.1:8085/health
# public model list is reachable and secret-free
curl http://127.0.0.1:8085/v1/models
# admin needs the owner key
curl http://127.0.0.1:8080/admin/servers                  # 401 without key
curl -H "Authorization: Bearer <owner-key>" http://127.0.0.1:8080/admin/servers
# single instance: a second start exits 3 while the first runs
strata-gateway --config gateway.json ; echo $LASTEXITCODE
```

Full test suite (developers):

```powershell
.venv\Scripts\python.exe -m pytest -q        # 119 tests, ~20 s
.venv\Scripts\python.exe tools\bench_reload.py --cycles 1000   # reload stress/resource benchmark
```

## 8. Troubleshooting

| Symptom | Cause / fix |
| --- | --- |
| Exit `3`, "another instance is already running" | A gateway is already running on this machine (any config path). Find it in Task Manager (`python`, `strata-gateway`) or stop it. The lock file's existence alone is never the test — only a live lock attempt is. |
| Exit `4` with a permissions message | The lock directory cannot be created/opened (e.g. no write access to `%ProgramData%`). Grant the account write access, or run once elevated so the directory is created, then retry. Never falls back silently. |
| Startup names an `api_key_env` variable | Fail-closed secret check: set that environment variable in the launching environment. |
| `OSError` address in use on 8080/8085 | Another listener owns the port; change `port` / `public_read_only_port` in `gateway.json`. |
| Public listener refuses generation or unlock | By design — the public listener is read-only. Use the private listener with the owner key. |
| `401` from `/v1/chat/completions` | Missing or wrong owner key; the key is the top-level `api_key` only (no env/CLI override). |
| Models missing from `/v1/models` | Check `GET /admin/servers` for per-server state (`unreachable`, `unauthorized`, `incompatible`, `unloaded`) and `last_error`. Backends that ignore the requested model name are fine — the gateway resolves public IDs (`server--model`) itself. |
| Reload did not take effect | Check whether the changed fields are listener fields (Restart required) or whether the file was rejected (problems on the terminal and `GET /admin/config`; last known good stays active). |

## 9. Uninstall

1. Stop the gateway (Ctrl+C, or terminate the process — the OS releases the lock).
2. Optionally delete `%ProgramData%\Strata-Gateway\gateway.lock` (Windows) or
   `/tmp/strata-gateway.lock` (POSIX); it is recreated on the next start.
3. Delete the virtualenv and the repository directory.
4. Strata servers are unaffected throughout.