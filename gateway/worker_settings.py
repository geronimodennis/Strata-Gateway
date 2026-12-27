"""Restricted native worker settings adapters (P1.5, M07/M08).

Two fixed, validated owner-only routes per worker — ``/admin/worker/settings``
and ``/admin/worker/config`` — are the only worker administration the gateway
proxies (DESIGN "Worker settings exception"). Everything else (arbitrary paths,
filesystems, engine restarts, lifecycle controls) stays on the workers.

Contract (STRATA-MONITOR-API.md):

- ``GET  /admin/worker/<scope>?server=NAME`` returns ``{server, scope, fields,
  revision, undo}``. ``scope`` is ``settings`` (shared client defaults, native
  ``GET /settings``) or ``config`` (persisted run-config keys, native
  ``GET /config``). The file label and sensitive values are stripped from the
  browser response; a missing run config surfaces as a structured 404 for that
  scope only, leaving the other scope and monitoring functional.
- ``POST`` requires JSON, ``X-Strata-Confirm: worker-settings``, the current
  ``revision``, ``confirm: true`` and either a ``changes`` object or
  ``rollback: true``. Browser sessions require a matching Origin (enforced by
  the caller). Stale revisions answer 409 and never auto-retry.
- Values are validated against the reviewed vocabulary and coerced from their
  form representation (a text field is always a string): numeric strings and
  the boolean tokens become the declared type, everything that does not parse
  into the declared type stays rejected with a per-key problem (422) and
  **nothing is written**. Only the keys the client actually changed are
  forwarded: untouched worker-side keys are never re-sent, and ``null`` (or an
  empty string) means an explicit clear — never an accidental wipe of
  unrelated persisted model configuration.
- Shared settings: the worker replaces the whole defaults object, so the
  gateway merges changed keys into the current defaults and submits the
  complete object; an explicit ``null`` removes a key (inherit the default) and
  explicit zero/false are preserved.
- Persisted settings: only the changed keys are submitted (``{"set": {...}}``);
  they apply at the next model start. The gateway never restarts or unloads a
  model as part of saving.
- One in-memory backup per (worker, scope), bounded to 128 entries, holding the
  previous values of the changed keys. ``rollback: true`` restores them only
  while the revision still matches and the worker has not been replaced (its
  origin is unchanged). A gateway restart clears the history.

The gateway authenticates the owner (the listener middleware) and creates a
separate server-side request using the configured worker key resolved from the
registry — the same revision that admission uses (P0.2). Redirects are disabled
and only the two fixed upstream paths are ever fetched.
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
from collections import OrderedDict

import aiohttp

from .bodylimits import (ADMIN_JSON_MAX_BYTES, BodyTimeout, BodyTooLarge,
                         read_bounded_json)

log = logging.getLogger("gateway.worker_settings")

#: Shared client defaults (native GET/POST /settings). The worker replaces the
#: whole defaults object, so the gateway merges changes into the current one.
SHARED_FIELDS = {
    "temperature": "number", "top_p": "number", "top_k": "integer",
    "seed": "integer", "max_tokens": "integer",
    "reasoning_budget_tokens": "integer",
    # Fallback vocabulary for workers whose optional native template evidence
    # is unavailable. When evidence exists, _shared_fields replaces this with
    # the loaded model's exact supported levels.
    "reasoning_effort": ["off", "low", "high", "xhigh"],
    "experimental_speed_projection": "bool",
}

#: Persisted run-config keys (runconfig.EDITABLE, 18 keys). Applied at the next
#: model start. Kind is "number", "integer", "bool", "names", or an enum list.
CONFIG_FIELDS = {
    "sampling.temperature": "number", "sampling.top_p": "number",
    "sampling.top_k": "integer", "sampling.min_p": "number",
    "reasoning_budget_tokens": "integer", "fit_max_tokens": "bool",
    "anthropic_thinking": ["model", "on_request"],
    "effort_position": ["start", "end"],
    "slot_cache_mib": "integer", "conversation_cache_gb": "number",
    "vram_reserve_mib": "integer", "mtp": "bool",
    "aliases": "names", "idle_unload_s": "number", "lazy_load": "bool",
    "engine_silence_s": "number", "api_monitor": "bool",
    "open_browser": "bool",
}

#: The reviewed field vocabulary. These names pass through the infrastructure
#: mask untouched — ``sampling.temperature`` is a setting name, not a
#: hostname; anything else dotted (a worker-reported key or an alias value)
#: is masked like infrastructure.
SETTINGS_VOCABULARY = frozenset(SHARED_FIELDS) | frozenset(CONFIG_FIELDS)

#: One in-memory backup per (worker, scope); oldest evicted past this bound.
BACKUP_LIMIT = 128


class Problem(Exception):
    """A structured, owner-visible settings failure (status + code + message)."""

    def __init__(self, status: int, code: str, message: str,
                 problems: list | None = None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.problems = problems or []

    def as_dict(self) -> dict:
        out = {"error": {"type": "worker_settings_error",
                         "code": self.code, "message": self.message}}
        if self.problems:
            out["error"]["problems"] = self.problems
        return out


#: Boolean tokens accepted from a form field (case-insensitive). Anything
#: else — including ``"yes"``/``"no"``, which read as prose in some locales —
#: stays rejected rather than being guessed at.
_BOOL_TRUE = frozenset({"true", "1"})
_BOOL_FALSE = frozenset({"false", "0"})


def _as_finite_float(text):
    """Parse a numeric string. Returns ``None`` when it is not a finite
    number (``""``, ``"hot"``, ``"nan"``, ``"inf"`` are all rejected)."""
    try:
        number = float(text)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _looks_integral(text: str) -> bool:
    """True for a plain integer literal (``"42"``, ``"-3"``) — used to hand
    back an ``int`` instead of ``42.0`` so a worker never sees a type change
    it did not ask for."""
    return text.strip().lstrip("+-").isdigit()


def check_value(kind, key, value):
    """Validate and coerce one submitted value. Returns ``(ok, coerced, msg)``.

    ``None`` always means "inherit the default" and is accepted for every kind.
    Explicit zero and False are preserved (never collapsed to None).

    A browser form field is always a **string**, so the scalar kinds also
    accept the string a text input produces — ``"0.7"``, ``"42"`` and the
    boolean tokens ``"true"``/``"false"``/``"1"``/``"0"`` — and coerce them to
    the declared type. Anything that does not parse into the declared type is
    still rejected with a per-key problem: coercion never guesses. An empty
    string is read as an explicit clear (the same meaning as ``None``); the
    dashboard omits untouched fields entirely, so it never relies on this.

    ``names`` keeps accepting a comma-separated string (the natural text form
    of a list) and enum fields keep accepting one of their declared words."""
    if value is None:
        return True, None, ""
    if isinstance(kind, list):                       # enum
        if isinstance(value, str) and value in kind:
            return True, value, ""
        return False, None, f"{key}: expected one of {', '.join(kind)}, got {value!r}"
    if kind == "bool":
        if isinstance(value, bool):
            return True, value, ""
        if isinstance(value, str):
            token = value.strip().casefold()
            if token in _BOOL_TRUE:
                return True, True, ""
            if token in _BOOL_FALSE:
                return True, False, ""
            if token == "":
                return True, None, ""
        return False, None, f"{key}: expected true or false, got {value!r}"
    if kind == "integer":
        if isinstance(value, int) and not isinstance(value, bool):
            return True, value, ""
        if isinstance(value, float) and value.is_integer():
            return True, int(value), ""
        if isinstance(value, str):
            if not value.strip():
                return True, None, ""
            number = _as_finite_float(value)
            if number is not None and number.is_integer():
                return True, int(number), ""
        return False, None, f"{key}: expected an integer, got {value!r}"
    if kind == "number":
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return True, value, ""
        if isinstance(value, str):
            if not value.strip():
                return True, None, ""
            number = _as_finite_float(value)
            if number is not None:
                # Keep a plain integer literal an int: "42" must not become
                # 42.0 and change the worker's stored type.
                return True, (int(number) if _looks_integral(value) else number), ""
        return False, None, f"{key}: expected a number, got {value!r}"
    if kind == "names":
        if isinstance(value, list) and all(isinstance(v, str) for v in value):
            return True, value, ""
        if isinstance(value, str):
            names = [part.strip() for part in value.split(",") if part.strip()]
            return True, names, ""
        return False, None, f"{key}: expected a list or comma-separated names, got {value!r}"
    return False, None, f"{key}: unsupported kind {kind!r}"


# -- worker-published metadata bounds ---------------------------------------
#: Bounds for the metadata the browser renders directly: ``choices`` are the
#: allowed words of a select, a native ``kind`` is a short coercion hint and a
#: published key is a run-config name. Anything outside these bounds is
#: dropped rather than forwarded, so a malformed or hostile worker payload
#: can never reach the browser as junk options or an oversized attribute.
CHOICES_MAX = 64              #: entries in one choices/kind list
CHOICE_LEN_MAX = 128          #: characters per choice word
KIND_LEN_MAX = 64             #: characters in one scalar kind word
KEY_LEN_MAX = 256             #: characters in one published key


def safe_choices(raw):
    """The allowed words of a select, or ``None`` when unusable.

    Only a bounded list of bounded, non-empty strings survives: a scalar, an
    empty list, a non-string member or an oversized entry drops the whole
    ``choices`` value. The dashboard then falls back to the reviewed enum —
    never to invented options.
    """
    if not isinstance(raw, list) or not raw or len(raw) > CHOICES_MAX:
        return None
    out = []
    for item in raw:
        if not isinstance(item, str) or not item or len(item) > CHOICE_LEN_MAX:
            return None
        out.append(item)
    return out


def safe_kind(raw):
    """A worker-published kind as the browser may coerce with: a bounded
    printable scalar word, or a bounded enum word list, otherwise ``""`` —
    an unknown kind renders as a safe text input and the server keeps
    validating the value."""
    if isinstance(raw, list):
        return safe_choices(raw) or ""
    if isinstance(raw, str) and raw and len(raw) <= KIND_LEN_MAX \
            and raw.isprintable():
        return raw
    return ""


class WorkerSettings:
    """Owner-only settings/config adapters resolved through the registry."""

    def __init__(self, registry, session: aiohttp.ClientSession):
        self._registry = registry
        self._session = session
        self._lock = asyncio.Lock()
        self._revision: dict[tuple[str, str], int] = {}
        self._backups: "OrderedDict[tuple[str, str], dict]" = OrderedDict()

    # -- routing ----------------------------------------------------------

    async def handle(self, request, scope: str):
        """Dispatch GET/POST for one scope. Raises :class:`Problem` on failure;
        the caller turns that into a structured JSON response.

        Server-side upstream isolation (owner directive, 20 December 2026):
        every relayed worker value passes through the server-aware
        sanitization before it reaches the browser — the worker's address,
        credential and routing details never appear in any response. An
        infrastructure reference that names this worker becomes its safe
        display name; anything unidentifiable becomes ``[redacted]``."""
        if scope not in ("settings", "config"):
            raise Problem(404, "unknown_scope", f"unknown settings scope {scope!r}")
        name = (request.query.get("server") or "").strip()
        if not name:
            raise Problem(400, "missing_server",
                          "the query must name a worker (?server=NAME)")
        # Accept the raw configured name (owner/CLI) or the safe display name
        # the dashboard carries; both resolve to exactly one worker.
        resolved = self._registry.resolve_server(name)
        server = (self._registry.server_config(resolved)
                  if resolved is not None else None)
        if server is None:
            raise Problem(404, "unknown_server",
                          f"no registered worker named {name!r}")
        generation = self._registry.generation()
        sanitizer = self._registry.error_sanitizer()
        if request.method == "GET":
            payload = await self._get(server, scope, generation)
            return sanitizer.obj(payload, server.name, SETTINGS_VOCABULARY)
        payload = await self._post(request, server, scope, generation)
        return sanitizer.obj(payload, server.name, SETTINGS_VOCABULARY)

    # -- GET --------------------------------------------------------------

    def _shared_fields(self, server) -> dict:
        """Return shared fields with the loaded model's native effort vocabulary.

        ``reasoning_effort`` is model-family specific.  Discovery derives the
        accepted words from the loaded worker model's own chat template and
        stores them on that route.  Do not offer a broader hard-coded list when
        native evidence is available: a value such as ``max`` can be a valid
        gateway-side word but still be rejected by the worker.
        """
        fields = dict(SHARED_FIELDS)
        supported = []
        try:
            info = self._registry.snapshot().server(server.name)
            if info is not None:
                for route in info.routes:
                    effort = route.effort
                    levels = effort.get("supported") if isinstance(effort, dict) else None
                    if isinstance(levels, list) and levels:
                        supported = [
                            word.strip() for word in levels
                            if isinstance(word, str) and word.strip()
                        ]
                        if supported:
                            break
        except (AttributeError, TypeError):
            # Discovery evidence is optional; retain the reviewed fallback when
            # a test registry or an older snapshot has no route evidence.
            supported = []
        if supported:
            fields["reasoning_effort"] = supported
        return fields

    async def _get(self, server, scope: str, generation: int) -> dict:
        payload = await self._fetch(server, "/settings" if scope == "settings"
                                    else "/config")
        fields = self._shape(scope, payload, self._shared_fields(server))
        revision = self._revision.get((server.name, scope), 0)
        return {
            # Safe display name (owner directive): a configured name that
            # carries infrastructure itself never becomes a client-facing
            # label; the payload carries the approved logical label or the
            # opaque worker label.
            "server": self._registry.safe_display_name(server.name),
            "scope": scope,
            "fields": fields,
            "revision": revision,
            "undo": self._undo_info(server.name, scope),
        }

    @staticmethod
    def _kind_field(kind):
        """Publish one field kind to the browser: a plain word (``number``,
        ``integer``, ``bool``, ``names``) or the list of allowed words for an
        enum. Never a Python repr — the dashboard coerces with exactly this."""
        return list(kind) if isinstance(kind, list) else str(kind)

    def _shape(self, scope: str, payload: dict,
               shared_fields: dict | None = None) -> dict:
        if not isinstance(payload, dict):
            payload = {}
        if scope == "settings":
            shared_fields = shared_fields or SHARED_FIELDS
            defaults = payload.get("defaults")
            defaults = dict(defaults) if isinstance(defaults, dict) else {}
            # The reviewed vocabulary is published even when the worker holds
            # no defaults at all: an empty defaults object must still render a
            # complete, editable form (every field tagged "inherited") instead
            # of an empty group whose save button has nothing to send.
            vocabulary = [{"key": key, "kind": self._kind_field(kind)}
                          for key, kind in shared_fields.items()]
            return {
                "shared": bool(payload.get("shared")),
                "defaults": defaults,
                "vocabulary": vocabulary,
            }
        # Persisted config: publish only what the worker reports (never invent
        # fields); the file label and sensitive values stay out of the response.
        # The reviewed vocabulary only TYPES keys the worker already publishes
        # — it never adds a field the worker does not serve. Every entry is
        # rebuilt from an explicit allowlist {key, value, help, kind, choices}
        # so any other native field (paths, labels, anything the worker chose
        # to include) can never reach the browser.
        raw_keys = payload.get("keys")
        keys = []
        if isinstance(raw_keys, list):
            for entry in raw_keys:
                if isinstance(entry, str):
                    if entry and len(entry) <= KEY_LEN_MAX:
                        keys.append({"key": entry, "kind": ""})
                    continue
                if not isinstance(entry, dict):
                    continue
                key = entry.get("key")
                if not isinstance(key, str) or not key \
                        or len(key) > KEY_LEN_MAX:
                    continue
                # ``value`` passes through as parsed JSON: it is the current
                # editable value the owner needs, and the server-aware
                # sanitizer in handle() masks anything infrastructure-bearing
                # before the payload leaves the gateway.
                value = entry.get("value")
                help_text = entry.get("help")
                if not isinstance(help_text, str):
                    help_text = ""
                reviewed = CONFIG_FIELDS.get(key)
                if reviewed is not None:
                    # The gateway validates against its reviewed kind, so the
                    # browser must coerce with the SAME kind the value will be
                    # validated by (the worker's own label may differ).
                    kind = self._kind_field(reviewed)
                    # A reviewed ENUM's options ARE the reviewed list — the
                    # browser renders exactly what a save may send. For a
                    # reviewed scalar, the worker's own safe choices win
                    # (never invent options when native metadata exists).
                    choices = (None if isinstance(reviewed, list)
                               else safe_choices(entry.get("choices")))
                else:
                    # Unreviewed: the worker's own bounded metadata, else a
                    # safe text input with worker-side validation.
                    kind = safe_kind(entry.get("kind"))
                    choices = safe_choices(entry.get("choices"))
                item = {"key": key, "value": value, "help": help_text,
                        "kind": kind}
                if choices is not None:
                    item["choices"] = choices
                keys.append(item)
        return {
            "keys": keys,
            "note": payload.get("note") if isinstance(payload.get("note"), str) else "",
        }

    # -- POST -------------------------------------------------------------

    async def _post(self, request, server, scope: str, generation: int) -> dict:
        if request.headers.get("X-Strata-Confirm") != "worker-settings":
            raise Problem(400, "confirm_header_required",
                          "send X-Strata-Confirm: worker-settings to confirm a write")
        # Bounded body read (DoS hardening, security review 24 December 2026):
        # the settings payload is a small option object; it is refused against
        # a hard bound before buffering and parsed under a read deadline.
        try:
            body = await read_bounded_json(request, ADMIN_JSON_MAX_BYTES)
        except BodyTooLarge as exc:
            raise Problem(413, "body_too_large", str(exc))
        except BodyTimeout as exc:
            raise Problem(408, "body_read_timeout", str(exc))
        except (json.JSONDecodeError, ValueError):
            raise Problem(400, "invalid_json", "the request body must be JSON")
        if not isinstance(body, dict):
            raise Problem(400, "invalid_body", "the request body must be a JSON object")
        if body.get("confirm") is not True:
            raise Problem(400, "confirm_required",
                          "set confirm: true to apply the change")
        revision = body.get("revision")
        if not isinstance(revision, int) or isinstance(revision, bool):
            raise Problem(400, "revision_required",
                          "send the current revision from GET")
        async with self._lock:
            current = self._revision.get((server.name, scope), 0)
            if revision != current:
                raise Problem(409, "stale_revision",
                              f"the revision is {current}, not {revision}; "
                              "reload and review before retrying")
            if body.get("rollback"):
                return await self._rollback(server, scope, generation, current)
            changes = body.get("changes")
            if not isinstance(changes, dict):
                raise Problem(400, "changes_required",
                              "send a changes object, or rollback: true")
            return await self._save(server, scope, generation, changes, current)

    async def _save(self, server, scope: str, generation: int,
                    changes: dict, revision: int) -> dict:
        fields = self._shared_fields(server) if scope == "settings" else CONFIG_FIELDS
        validated: dict = {}
        problems: list = []
        for key, value in changes.items():
            if scope == "config" and key not in CONFIG_FIELDS:
                # The worker reported this key (it is not one of the 18 reviewed
                # ones); publish it through without a gateway-side type check.
                validated[key] = value
                continue
            kind = fields.get(key)
            if kind is None:
                problems.append({"key": key, "message": f"unknown field {key!r}"})
                continue
            ok, coerced, message = check_value(kind, key, value)
            if ok:
                validated[key] = coerced
            else:
                problems.append({"key": key, "message": message})
        if problems:
            raise Problem(422, "invalid_values",
                          "some values were rejected", problems=problems)
        if not validated:
            raise Problem(400, "no_changes", "the changes object is empty")

        # Back up the previous values of the changed keys before writing, so
        # rollback can restore exactly those keys.
        previous = await self._previous_values(server, scope, validated)
        self._remember_backup(server.name, scope, previous, revision, server.origin)

        if scope == "settings":
            # The worker replaces the whole defaults object: merge into the
            # current one. A null value removes the key (inherit the default);
            # explicit zero/false are preserved.
            current_payload = await self._fetch(server, "/settings")
            defaults = dict(current_payload.get("defaults")
                            if isinstance(current_payload.get("defaults"), dict)
                            else {})
            for key, value in validated.items():
                if value is None:
                    defaults.pop(key, None)
                else:
                    defaults[key] = value
            upstream_body = {"defaults": defaults}
        else:
            upstream_body = {"set": validated}

        response = await self._post_upstream(server, "/settings" if scope == "settings"
                                             else "/config", upstream_body)
        self._revision[(server.name, scope)] = revision + 1
        return {
            "server": self._registry.safe_display_name(server.name),
            "scope": scope, "revision": revision + 1,
            "changed": sorted(validated.keys()),
            "result": response,
        }

    async def _rollback(self, server, scope: str, generation: int,
                        revision: int) -> dict:
        backup = self._backups.get((server.name, scope))
        if backup is None:
            raise Problem(404, "no_backup",
                          "no earlier save to roll back to for this worker and scope")
        if backup.get("origin") != server.origin:
            raise Problem(409, "worker_replaced",
                          "the worker was replaced since the last save; the "
                          "earlier values belong to a different endpoint")
        previous = backup.get("values") or {}
        if not previous:
            raise Problem(404, "no_backup", "the earlier save recorded no changes")
        return await self._save(server, scope, generation, previous, revision)

    async def _previous_values(self, server, scope: str, validated: dict) -> dict:
        """Read the current values of the keys about to change (best effort)."""
        out: dict = {}
        try:
            if scope == "settings":
                payload = await self._fetch(server, "/settings")
                defaults = payload.get("defaults") or {}
                for key in validated:
                    if key in defaults:
                        out[key] = defaults[key]
            else:
                payload = await self._fetch(server, "/config")
                for entry in payload.get("keys") or []:
                    if isinstance(entry, dict) and entry.get("key") in validated:
                        out[entry["key"]] = entry.get("value")
        except Problem:
            pass                       # a best-effort backup; the save proceeds
        return out

    def _remember_backup(self, name: str, scope: str, values: dict,
                         revision: int, origin: str) -> None:
        key = (name, scope)
        self._backups[key] = {"values": values, "revision": revision,
                              "origin": origin}
        self._backups.move_to_end(key)
        while len(self._backups) > BACKUP_LIMIT:
            self._backups.popitem(last=False)

    def _undo_info(self, name: str, scope: str) -> dict | None:
        backup = self._backups.get((name, scope))
        if backup is None:
            return None
        return {"revision": backup.get("revision"),
                "values": dict(backup.get("values") or {})}

    # -- upstream ---------------------------------------------------------

    async def _fetch(self, server, path: str) -> dict:
        """One fixed-path GET with the worker's own credential, no redirects."""
        headers = {}
        if server.api_key:
            headers["Authorization"] = f"Bearer {server.api_key}"
        timeout = aiohttp.ClientTimeout(total=10.0)
        try:
            async with self._session.get(server.origin + path, headers=headers,
                                         timeout=timeout, allow_redirects=False) as resp:
                if resp.status == 404:
                    raise Problem(404, "unavailable",
                                  f"the worker does not serve {path} "
                                  "(no run config, or an older server)")
                if resp.status != 200:
                    raise Problem(502, "upstream_error",
                                  f"the worker answered {resp.status} for {path}")
                payload = await resp.json(content_type=None)
        except Problem:
            raise
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
            # Server-side isolation: the raw exception carries the upstream
            # address; the client gets the sanitized message and the raw form
            # stays in the server-side log.
            log.debug("settings fetch %s for %s failed: %r", path, server.origin, exc)
            raise Problem(504, "unreachable",
                          f"the worker did not answer {path}")
        return payload if isinstance(payload, dict) else {}

    async def _post_upstream(self, server, path: str, body: dict) -> dict:
        """One fixed-path POST with the worker's own credential, no redirects.

        An uncertain write (timeout) is never retried automatically: the caller
        reloads and verifies before deciding (M08)."""
        headers = {"Content-Type": "application/json"}
        if server.api_key:
            headers["Authorization"] = f"Bearer {server.api_key}"
        timeout = aiohttp.ClientTimeout(total=10.0)
        try:
            async with self._session.post(server.origin + path, headers=headers,
                                          json=body, timeout=timeout,
                                          allow_redirects=False) as resp:
                if resp.status == 404:
                    raise Problem(404, "unavailable",
                                  f"the worker does not serve POST {path}")
                payload = await resp.json(content_type=None)
                if resp.status != 200:
                    message = ""
                    if isinstance(payload, dict):
                        error = payload.get("error")
                        message = (error.get("message") if isinstance(error, dict)
                                   else str(error or ""))
                    # Server-side isolation: the worker's own error text may
                    # name the endpoint; sanitize server-side — a reference
                    # that names this worker becomes its safe display name.
                    message = self._registry.sanitize_error(message, server.name)
                    raise Problem(502, "upstream_error",
                                  f"the worker rejected the change "
                                  f"({resp.status}): {message}".strip())
        except Problem:
            raise
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
            log.debug("settings write %s for %s uncertain: %r", path, server.origin, exc)
            raise Problem(504, "uncertain_write",
                          "the write may not have applied; reload and "
                          "verify before retrying")
        return payload if isinstance(payload, dict) else {}
