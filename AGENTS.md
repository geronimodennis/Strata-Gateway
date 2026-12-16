# AGENTS.md

## Repo state

- This repo contains only `Strata-Gateway-Plan.md` — the implementation and release plan for the Strata Gateway. No code, manifests, CI, or tests exist yet. Do not hunt for build/test commands that aren't there.
- Git: remote `origin` → `https://github.com/geronimodennis/Strata-Gateway.git` (public), branch `main`. Commit signing is disabled **repo-locally** (`commit.gpgsign=false`) because the global gitconfig requests GPG signing but no GPG keychain is installed; keep it off or expect commit failures.
- `gh` CLI is authenticated as `geronimodennis` (HTTPS). If `gh auth status` fails, run `gh auth login --web --git-protocol https` and let the owner complete login in the browser.
- `.gitignore` excludes `gateway.json` — the real config must never be committed (per the plan).
- Work is driven by the plan document (owner directive: "please start working on this plan"). All phase checkboxes are currently unchecked; start at **Phase 1 — Establish the backend contract**.
- Convention: check off plan checkboxes as items complete, and record evidence for each phase **Gate** plus the Phase 7 release table before advancing phases. A skipped test stays open.

## Plan status and external context

- The plan is a **proposed extension**: command names (`strata gateway --config gateway.json`), `gateway.json` keys, and API routes are design targets, not verified. Confirm them against the real Strata checkout before choosing module paths.
- Strata Terminal's source is **not** in this workspace. Upstream: <https://github.com/Niko1221/Strata> (server API described in its `docs/DETAILS.md`). Phase 1 requires recording the Git revision, Terminal build, engine version, and hardware of every target machine before contract work.
- Strata servers may ignore the requested model name; verify routing at the receiving server — a successful answer alone does not prove which model generated it.

## Hard constraints from the plan (do not violate)

- Gateway is **one asynchronous Python process** with bundled HTML/CSS/JS. No LiteLLM (service, library, or external registry), no database/Redis, no model weights or GPU allocation inside the gateway.
- Config is the local `gateway.json`; the owner key is the top-level `api_key` only — no environment/CLI override, no fallback key, no dashboard key management, no remote config writes. Key rotation = stop, edit file, restart.
- Two listeners: private `:8080` (admin + generation) and public read-only `:8085`. The public listener never accepts unlock or generation requests; public payloads exclude keys, addresses, raw errors, prompts, and versions.
- Reuse Strata's HTTP/auth/dashboard components where practical; the gateway runs independently of inference so restarts leave loaded models intact.
- Target platform is Windows (incl. a custom Radeon 780M HIP build); access control spans Tailscale Serve/Funnel with loopback as the default bind.
