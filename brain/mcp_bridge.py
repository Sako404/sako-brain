"""MCP server that reaches Brain *exclusively* through the already-installed
`brain` CLI executable, as a subprocess — never a direct filesystem/library
call, and never a second implementation of `brain`'s own business logic.

Why this exists, distinct from `mcp_server.py`: that server calls Brain's
Python functions in-process against a locally resolved vault (`BRAIN_ROOT` /
an upward filesystem walk / a per-user config file) — correct when Brain
*is* local, but this desktop's real vault is the TrueNAS server-canonical
one, reached only through the `brain` client wrapper's own transparent SSH
proxy (its client-config file, alongside the vault's own per-user config —
see `paths.user_config_path()`). That proxy logic lives entirely
in the wrapper script, not in this Python package ("BRAIN_ROOT is
deployment knowledge, not library knowledge" — paths.py's own words) — so
`mcp_server.py`, run directly, cannot reach the canonical vault from here at
all, and must never be pointed at BRAIN_ROOT on this machine (it would
silently serve the demoted, non-canonical Nextcloud copy instead).

This bridge is the other side of that same trick: it shells out to the
`brain` executable exactly as a human typing the command would, so it
inherits whatever `brain` itself is configured to do — transparent proxy to
the server here, direct local access if this ever ran on the server itself,
identical identity/permission enforcement either way. Zero new credentials,
zero new server-side surface, zero business logic of its own: every tool
call is a subprocess invocation of `brain <subcommand> ... --json`, and
every tool's *existence and schema* comes from `brain capabilities` (the
same TOOLS dict `mcp_server.py` itself serves) — never a second, hand-kept
list that could drift from what `brain` actually does.

As of v0.10.0, coverage is the full v0.10.0 "CORE COMPLETE" set: every read
and write a normal Claude/Codex session needs day to day (search, context,
state, list/get project, project context, timeline read/search, remember/
note/update, decisions, projects — create/update-status/close/section-
update, handoffs, timeline events). Since v0.22.0 that includes the
pending-memory queue (`queue_memory`, `list_queued_memory`,
`accept_queued_memory`, `reject_queued_memory` over `brain memory`): it was
deliberately absent while the queue had no ownership of its own and the
dispatcher refused `brain memory` outright. `get_project_path` no longer
exists as an MCP tool at all (removed from `mcp_server.TOOLS` in v0.10.0) —
it was a pure subset of `get_project` (registry.path), never used by any
real caller, so it was deprecated rather than bridged.
`project_context` is the one tool NOT a 1:1 CLI translation — see
`_execute_project_context`'s own docstring for why (the server can't see a
desktop project's git state, so filesystem_facts is always null here).
Invariant: `tools/list` must never advertise a tool `tools/call` cannot
actually execute — so it reports Brain's real tool set (from `brain
capabilities`, never a second hand-kept list) filtered down to exactly the
names this bridge has a translator for (see TRANSLATORS below); a name
`brain capabilities` adds tomorrow is invisible here until a translator
exists for it, rather than being advertised and then failing. `tools/call`
on an untranslated name (reachable only by a client that cached an older,
unfiltered tools/list) returns a clear, honest error rather than guessing —
it never silently does the wrong thing.

Run with: python3 -m brain.mcp_bridge
Never expose this over a network socket — stdio only, local use only.
"""
from __future__ import annotations

import contextlib
import contextvars
import json
import os
import shutil
import sys
from pathlib import Path

from . import paths as paths_mod
from . import remote as remote_mod

PROTOCOL_VERSION = "2024-11-05"
SERVER_NAME = f"{paths_mod.APP_DIRNAME}-mcp-bridge"
# Independent of the brain package's own version — this is a thin,
# separately-evolving transport adapter, not part of that package's
# release cycle.
BRIDGE_VERSION = "0.1.0"

# Env vars that could make the underlying `brain` invocation resolve a
# *local* vault instead of proxying to the canonical server — stripped from
# every subprocess call so this bridge can never reach the demoted,
# non-canonical Nextcloud copy no matter what the parent process's
# environment happens to carry. SAKO_BRAIN_CLIENT_CONFIG is deliberately
# NOT in this list: that is how `brain` finds its proxy configuration in
# the first place, and must be respected, not stripped.
_LOCAL_OVERRIDE_ENV_VARS = ("BRAIN_ROOT", "BRAIN_LOCAL", "BRAIN_STATE_DIR", "BRAIN_VAULT")

_SUBPROCESS_TIMEOUT_SECONDS = 30.0

# Stage 2 (multi-user visibility, gateway delegation): the acting principal
# for the request CURRENTLY being handled, set by the remote gateway (see
# acting_as() below) from an already-validated OAuth token's own
# principal_id — never set by any other caller of this bridge (the desktop/
# Claude Code/Codex integrations never call acting_as() at all, so this
# stays None for them, and _clean_env() below never adds the delegation env
# var in that case).
#
# A plain module-level variable (like _CURRENT_CLIENT below) would NOT be
# safe here: the remote gateway serves concurrent requests from DIFFERENT
# OAuth principals on separate worker threads (waitress, not a single-
# threaded dev server — see remote_gateway/cli.py), and this value decides
# whose content a request's subprocess calls can see. contextvars.ContextVar
# isolates it correctly per thread/task, the same primitive Python's own
# stdlib (e.g. asyncio) uses for exactly this "implicit per-request state
# without threading a parameter through every call" problem.
_acting_principal_var: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "brain_mcp_bridge_acting_principal", default=None)

# Stage 2 remote-MCP per-client audit provenance: the validated OAuth
# token's own client_id/client_name (app.py's `info.client_id` and a
# server-side oauth_clients lookup — NEVER anything from the MCP request
# body), carried the same way acting_principal already is: a ContextVar
# set only by acting_as(), read only by _clean_env(), for the same
# concurrency reason given above. Distinct from _CURRENT_CLIENT below —
# that one is untrusted (an MCP `initialize` clientInfo.name, used only
# for logging/source defaults); this is the authenticated client identity
# and ends up in the Brain-core audit log's own client_id/client_name
# fields (see audit.caller_provenance()).
_acting_client_id_var: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "brain_mcp_bridge_acting_client_id", default=None)
_acting_client_name_var: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "brain_mcp_bridge_acting_client_name", default=None)


@contextlib.contextmanager
def acting_as(principal_id: str | None, client_id: str | None = None, client_name: str | None = None):
    """Scopes every _run_brain() call made within this `with` block (however
    deeply nested inside handle_request's tool dispatch) to assert
    `principal_id` as the acting principal to the server-side dispatcher,
    via BRAIN_GATEWAY_ACTING_PRINCIPAL — and, when given, the validated
    OAuth `client_id`/`client_name` alongside it, via
    BRAIN_GATEWAY_ACTING_CLIENT_ID/_NAME. The dispatcher independently
    re-validates all of these and refuses them outright from any SSH
    key not installed with --delegation — this only
    controls what gets ASKED for, never what's granted. `client_id` is
    never an authorization input on this end either, only provenance for
    the eventual audit entry. Restores the previous values on exit (never
    leaks across requests even if nested)."""
    token = _acting_principal_var.set(principal_id)
    client_token = _acting_client_id_var.set(client_id)
    name_token = _acting_client_name_var.set(client_name)
    try:
        yield
    finally:
        _acting_principal_var.reset(token)
        _acting_client_id_var.reset(client_token)
        _acting_client_name_var.reset(name_token)

# Set once per process from the `initialize` request's clientInfo, mirroring
# mcp_server.py's own _CURRENT_CLIENT — used for logging and as the default
# handoff `source` (see decision-2026-09-28-... and the handoff-provenance
# fix this bridge relies on: a handoff written through this bridge should
# say which real client wrote it, never a hardcoded value).
_CURRENT_CLIENT = "unknown"


class BridgeError(RuntimeError):
    """A tool call this bridge could not satisfy — always surfaced to the
    MCP client as a clear message, never swallowed."""


def _brain_executable() -> str:
    override = os.environ.get("BRAIN_MCP_BRIDGE_EXECUTABLE")
    if override:
        return override
    found = shutil.which("brain")
    if found:
        return found
    # MCP clients are often launched with a minimal PATH that does not
    # include a user's ~/.local/bin — fall back to the known desktop
    # install location rather than failing outright.
    fallback = Path.home() / ".local" / "bin" / "brain"
    return str(fallback) if fallback.exists() else "brain"


def _clean_env() -> dict:
    env = dict(os.environ)
    for key in _LOCAL_OVERRIDE_ENV_VARS:
        env.pop(key, None)
    acting_principal = _acting_principal_var.get()
    if acting_principal:
        env[remote_mod.GATEWAY_ACTING_PRINCIPAL_ENV] = acting_principal
    else:
        # Never inherit a stray value from the parent process's own
        # environment — only acting_as() (the remote gateway) may set this,
        # and only for the one request it scopes.
        env.pop(remote_mod.GATEWAY_ACTING_PRINCIPAL_ENV, None)

    acting_client_id = _acting_client_id_var.get()
    if acting_client_id:
        env[remote_mod.GATEWAY_ACTING_CLIENT_ID_ENV] = acting_client_id
    else:
        env.pop(remote_mod.GATEWAY_ACTING_CLIENT_ID_ENV, None)

    acting_client_name = _acting_client_name_var.get()
    if acting_client_name:
        env[remote_mod.GATEWAY_ACTING_CLIENT_NAME_ENV] = acting_client_name
    else:
        env.pop(remote_mod.GATEWAY_ACTING_CLIENT_NAME_ENV, None)
    return env


def _run_brain(argv: list[str], *, stdin_data: str | None = None):
    import subprocess

    try:
        proc = subprocess.run(
            [_brain_executable(), *argv],
            input=stdin_data,
            capture_output=True,
            text=True,
            env=_clean_env(),
            timeout=_SUBPROCESS_TIMEOUT_SECONDS,
        )
        if proc.returncode == 0:
            _collect_stderr_warnings(proc.stderr)
        return proc
    except subprocess.TimeoutExpired as exc:
        raise BridgeError(
            f"brain {' '.join(argv)} timed out after {_SUBPROCESS_TIMEOUT_SECONDS}s "
            "(the canonical Brain may be unreachable — this is a caller-visible "
            "failure, never a silent hang or a guess at the answer)"
        ) from exc
    except FileNotFoundError as exc:
        raise BridgeError(
            f"could not find the `brain` executable ({_brain_executable()!r}) — "
            "set BRAIN_MCP_BRIDGE_EXECUTABLE if it is not on PATH"
        ) from exc


def _tools_list_payload() -> list[dict]:
    proc = _run_brain(["capabilities"])
    if proc.returncode != 0:
        raise BridgeError(
            f"could not reach canonical Brain for capabilities: {(proc.stderr or proc.stdout).strip()}"
        )
    try:
        caps = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise BridgeError(f"brain capabilities produced non-JSON output: {exc}") from exc
    # Invariant: never advertise a tool this bridge cannot execute — filter
    # Brain's real tool set down to exactly the names TRANSLATORS covers.
    return [
        {"name": t["name"], "description": t["description"], "inputSchema": t["input_schema"]}
        for t in caps["interfaces"]["mcp"]["tools"]
        if t["name"] in TRANSLATORS
    ]


# ---- per-tool translation: MCP arguments -> (brain argv, optional stdin JSON) ----
# Each function's only job is building the exact command line a human typing
# `brain ...` would use for the same request — no validation, no business
# logic, nothing brain's own CLI does not already do for itself.

def _t_search_memory(a: dict):
    return ["search", a["query"], "--limit", str(a.get("limit", 20)), "--json"], None


def _t_list_notes(a: dict):
    """Only the filters actually supplied are passed through — `brain list`
    validates `--status` against the vault's own vocabulary, and sending an
    empty string would be a value, not an absence."""
    argv = ["list", "--json"]
    for flag in ("type", "status", "project", "tag"):
        value = a.get(flag)
        if value:
            argv += [f"--{flag}", str(value)]
    if a.get("limit") is not None:
        argv += ["--limit", str(a["limit"])]
    if a.get("offset") is not None:
        argv += ["--offset", str(a["offset"])]
    return argv, None


def _t_get_context(a: dict):
    argv = ["context", a["query"], "--json", "--limit", str(a.get("limit", 10))]
    if a.get("include_restricted"):
        argv.append("--restricted")
    for flag in ("type", "tag"):  # only when supplied, as for list_notes
        if a.get(flag):
            argv += [f"--{flag}", str(a[flag])]
    return argv, None


def _t_read_memory(a: dict):
    return ["get", a["id"]], None


def _t_list_projects(a: dict):
    return ["projects"], None


def _t_get_operational_state(a: dict):
    argv = ["state", "--json"]
    if a.get("include_restricted"):
        argv.append("--include-restricted")
    if "timeline_window_days" in a:
        argv += ["--timeline-days", str(a["timeline_window_days"])]
    return argv, None


def _t_reconcile_backlog(a: dict):
    argv = ["backlog", "reconcile", a["id"], "--json"]
    if a.get("dry_run"):
        return argv + ["--dry-run"], None
    if a.get("reviewed") is None:
        raise ValueError("reviewed is required: pass the ids from a dry_run, after reading them")
    # `--reviewed=` form: an empty list must still reach the guard.
    argv += [f"--inputs-digest={a.get('inputs_digest') or ''}"]
    return argv + [f"--reviewed={','.join(str(r) for r in a['reviewed'])}"], None


def _list_flags(a: dict, key: str) -> list[str]:
    values = a.get(key) or []
    return [f"--{key}", *values] if values else []


def _t_remember(a: dict):
    argv = ["remember", "--type", a["type"], "--title", a["title"], "--json"]
    if a.get("text"):
        argv += ["--text", a["text"]]
    argv += _list_flags(a, "tags") + _list_flags(a, "people") + _list_flags(a, "projects")
    if a.get("sensitivity"):
        argv += ["--sensitivity", a["sensitivity"]]
    argv += _confirm_restricted_flag(a)
    if a.get("confidence"):
        argv += ["--confidence", a["confidence"]]
    # Default provenance to the connected client, same discipline as
    # write_handoff below — never left to silently say nothing about who
    # asked for this. An explicit `source` argument always wins.
    argv += ["--source", a.get("source") or f"mcp-bridge:{_CURRENT_CLIENT}"]
    argv += _list_flags(a, "audience")
    return argv, None


def _t_create_memory_note(a: dict):
    argv = ["note", "create", "--type", a["type"], "--title", a["title"], "--json"]
    if a.get("text"):
        argv += ["--text", a["text"]]
    if a.get("area"):
        argv += ["--area", a["area"]]
    if a.get("doc_path"):
        argv += ["--doc-path", a["doc_path"]]
    argv += _list_flags(a, "tags") + _list_flags(a, "people") + _list_flags(a, "projects")
    if a.get("sensitivity"):
        argv += ["--sensitivity", a["sensitivity"]]
    argv += _confirm_restricted_flag(a)
    if a.get("confidence"):
        argv += ["--confidence", a["confidence"]]
    argv += ["--source", a.get("source") or f"mcp-bridge:{_CURRENT_CLIENT}"]
    if a.get("source_date"):
        argv += ["--source-date", a["source_date"]]
    argv += _list_flags(a, "audience")
    return argv, None


def _t_file_inbox_note(a: dict):
    argv = ["note", "file", a["id"], "--json"]
    if a.get("area"):
        argv += ["--area", a["area"]]
    return argv, None


def _t_update_project_status(a: dict):
    return ["project", "update", a["id"], "--status", a["status"], "--json"], None


def _t_update_project_path(a: dict):
    return ["project", "update", a["id"], "--path", a["path"], "--json"], None


def _t_write_handoff(a: dict):
    payload = {
        "attempted": a.get("attempted", ""), "changed": a.get("changed", ""),
        "working_state": a.get("working_state", ""), "unresolved": a.get("unresolved", ""),
        "next_action": a.get("next_action", ""),
        "files_changed": a.get("files_changed", []), "decisions": a.get("decisions", []),
        # The whole point: a handoff written through this bridge names the
        # real connected client, not a hardcoded value (the exact gap
        # fix/handoff-provenance-source closed on the `brain` side).
        "source": a.get("source") or _CURRENT_CLIENT,
        "audience": a.get("audience"),
    }
    return ["handoff", "write", "--project", a["project_id"]], json.dumps(payload)


def _t_get_project(a: dict):
    return ["project", "show", a["id"], "--json"], None


def _t_search_timeline(a: dict):
    argv = ["timeline", "--json", "--limit", str(a.get("limit", 50))]
    if a.get("query"):
        argv += ["--query", a["query"]]
    return argv, None


def _confirm_restricted_flag(a: dict) -> list[str]:
    """Pure forwarding, never a decision: the bridge never sets
    confirm_restricted on a caller's behalf — it only relays whatever the
    MCP tool call's own confirm_restricted argument already said, as
    --confirm-restricted, the CLI's equivalent. If the caller didn't pass
    it, this passes nothing, and the shared write-policy layer (the CLI
    itself calls it, same as mcp_server.py) refuses the write — the
    bridge cannot bypass that refusal by omission or otherwise, because
    it has no other way to reach Brain than this same CLI command."""
    return ["--confirm-restricted"] if a.get("confirm_restricted") else []


def _set_flags(a: dict, key: str = "set_fields") -> list[str]:
    fields = a.get(key) or {}
    out = []
    for k, v in fields.items():
        # Only a string is safe as --set KEY=VALUE; anything else (a list
        # for people/tags/projects, a bool, a number) would be written as
        # its Python repr string. --set-json carries the real value.
        if isinstance(v, str):
            out += ["--set", f"{k}={v}"]
        else:
            out += ["--set-json", f"{k}={json.dumps(v, ensure_ascii=False)}"]
    return out


def _t_update_memory(a: dict):
    argv = ["update", a["id"], "--json"]
    # audience must never go through the generic --set key=value (which
    # would write Python's str(list) as a literal string, not a real YAML
    # list) — routed through the dedicated --audience flag instead, same
    # as every creation tool already does.
    set_fields = dict(a.get("set_fields") or {})
    audience = set_fields.pop("audience", None)
    argv += _set_flags({"set_fields": set_fields})
    if audience is not None:
        argv += ["--audience", *audience]
    if a.get("append_text"):
        argv += ["--append-text", a["append_text"]]
    argv += _confirm_restricted_flag(a)
    return argv, None


def _t_replace_text(a: dict):
    # `--old=` form: argparse would read a value such as "-x" as an option.
    argv = ["edit", a["id"], f"--old={a['old_text']}", f"--new={a['new_text']}", "--json"]
    if a.get("if_match"):
        argv += ["--if-match", a["if_match"]]
    if a.get("dry_run"):
        argv += ["--dry-run"]
    if a.get("expected_count") is not None:
        argv += ["--expect-count", str(int(a["expected_count"]))]
    argv += _confirm_restricted_flag(a)
    # No technical_correction: correcting history is a host-local
    # administrative operation (commandpolicy refuses it over SSH).
    return argv, None


def _t_create_decision(a: dict):
    argv = ["decision", "create", "--title", a["title"], "--json"]
    for key, flag in (
        ("context", "--context"), ("options", "--options"), ("decision", "--decision"),
        ("reasoning", "--reasoning"), ("consequences", "--consequences"),
        ("status", "--status"), ("sensitivity", "--sensitivity"), ("source", "--source"),
        ("supersedes", "--supersedes"),
    ):
        if a.get(key):
            argv += [flag, a[key]]
    argv += _confirm_restricted_flag(a)
    argv += _list_flags(a, "people") + _list_flags(a, "projects") + _list_flags(a, "tags")
    argv += _list_flags(a, "audience")
    return argv, None


def _t_create_project(a: dict):
    argv = ["project", "create", "--id", a["id"], "--name", a["name"], "--path", a["path"], "--json"]
    if a.get("status"):
        argv += ["--status", a["status"]]
    if a.get("category"):
        argv += ["--category", a["category"]]
    argv += _list_flags(a, "aliases")
    argv += _list_flags(a, "audience")
    return argv, None


def _t_close_project(a: dict):
    argv = ["project", "close", a["id"], "--json"]
    if a.get("summary"):
        argv += ["--summary", a["summary"]]
    return argv, None


def _t_update_project_section(a: dict):
    argv = ["project", "section-update", a["id"], "--section", a["section"],
            "--mode", a["mode"], "--content", a["content"], "--json"]
    if a.get("if_match"):
        argv += ["--if-match", a["if_match"]]
    return argv, None


def _t_create_timeline_event(a: dict):
    argv = ["timeline", "add", "--title", a["title"], "--date", a["valid_from"], "--json"]
    if a.get("what_happened"):
        argv += ["--what-happened", a["what_happened"]]
    if a.get("why_it_matters"):
        argv += ["--why-it-matters", a["why_it_matters"]]
    if a.get("sensitivity"):
        argv += ["--sensitivity", a["sensitivity"]]
    argv += _confirm_restricted_flag(a)
    if a.get("source"):
        argv += ["--source", a["source"]]
    if a.get("supersedes"):
        argv += ["--supersedes", a["supersedes"]]
    argv += _list_flags(a, "people") + _list_flags(a, "projects") + _list_flags(a, "tags")
    argv += _list_flags(a, "audience")
    return argv, None


def _t_queue_memory(a: dict):
    argv = ["memory", "add", "--fact", a["candidate_fact"], "--json"]
    argv += _list_flags(a, "entities")
    for key, flag in (("source_date", "--source-date"), ("proposed_destination", "--destination"),
                      ("proposed_type", "--type"), ("sensitivity", "--sensitivity"),
                      ("confidence", "--confidence"), ("reason", "--reason")):
        if a.get(key):
            argv += [flag, a[key]]
    # Same provenance default as remember: an explicit `source` always wins.
    argv += ["--source", a.get("source") or f"mcp-bridge:{_CURRENT_CLIENT}"]
    argv += _confirm_restricted_flag(a)
    argv += _list_flags(a, "audience")
    return argv, None


def _t_list_queued_memory(a: dict):
    argv = ["memory", "review" if a.get("include_resolved") else "pending", "--json"]
    if a.get("include_restricted"):
        argv.append("--include-restricted")
    return argv, None


def _t_accept_queued_memory(a: dict):
    argv = ["memory", "accept", a["id"], "--json"]
    if a.get("title"):
        argv += ["--title", a["title"]]
    argv += _confirm_restricted_flag(a)
    return argv, None


def _t_reject_queued_memory(a: dict):
    argv = ["memory", "reject", a["id"], "--json"]
    if a.get("note"):
        argv += ["--note", a["note"]]
    return argv, None


TRANSLATORS = {
    "search_memory": _t_search_memory,
    "list_notes": _t_list_notes,
    "get_context": _t_get_context,
    "read_memory": _t_read_memory,
    "list_projects": _t_list_projects,
    "get_operational_state": _t_get_operational_state,
    "reconcile_backlog": _t_reconcile_backlog,
    "remember": _t_remember,
    "create_memory_note": _t_create_memory_note,
    "file_inbox_note": _t_file_inbox_note,
    "update_project_status": _t_update_project_status,
    "update_project_path": _t_update_project_path,
    "write_handoff": _t_write_handoff,
    "get_project": _t_get_project,
    "search_timeline": _t_search_timeline,
    "update_memory": _t_update_memory,
    "replace_text": _t_replace_text,
    "create_decision": _t_create_decision,
    "create_project": _t_create_project,
    "close_project": _t_close_project,
    "update_project_section": _t_update_project_section,
    "create_timeline_event": _t_create_timeline_event,
    "queue_memory": _t_queue_memory,
    "list_queued_memory": _t_list_queued_memory,
    "accept_queued_memory": _t_accept_queued_memory,
    "reject_queued_memory": _t_reject_queued_memory,
    # project_context is deliberately NOT a 1:1 CLI translation — see
    # _execute_project_context below and its own docstring for why.
    "project_context": None,
}


def _execute_project_context(arguments: dict) -> dict:
    """project_context over the bridge is NOT the same operation as
    mcp_server.py's in-process version. That version's `filesystem_facts`
    (git log/status et al, via projectsync.gather) inspects the project's
    *working directory on disk* — meaningful when brain runs in-process on
    the same machine as the project, meaningless (and unreachable) when
    brain runs on the canonical server: the server has no visibility into
    a desktop project's git state at all. Rather than guess or silently
    return stale/wrong facts, the bridge composes the two calls that ARE
    meaningful server-side (the registry entry, and the note body) and
    returns filesystem_facts: null, explicit about why. A caller that
    wants git/filesystem state for a project it already has checked out
    locally can just run git itself — it's already on that machine."""
    project_id = arguments["id"]
    proc = _run_brain(["project", "show", project_id, "--json"])
    if proc.returncode != 0:
        raise BridgeError((proc.stderr or proc.stdout or f"brain exited {proc.returncode}").strip())
    try:
        show_result = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise BridgeError(f"brain produced non-JSON output for 'project show': {exc}") from exc

    # project_id may have been an alias — `project show` resolves aliases
    # (registry.find_project), but `get` does an exact note-id match only.
    # Use the resolved canonical id for the second call, or an alias would
    # 404 even though the project itself was found just above. Found live
    # during v0.10.1 Codex acceptance testing.
    canonical_id = (show_result.get("registry") or {}).get("id") or project_id
    proc2 = _run_brain(["get", canonical_id])
    if proc2.returncode != 0:
        raise BridgeError((proc2.stderr or proc2.stdout or f"brain exited {proc2.returncode}").strip())

    return {
        "registry": show_result.get("registry"),
        "current_state": show_result.get("current_state"),
        "record": proc2.stdout,
        "filesystem_facts": None,
    }


# Warnings the `brain` subprocesses of the current tool call printed on
# stderr (writepolicy.warn). Context-local, so concurrent gateway requests
# never see each other's.
_CALL_WARNINGS: contextvars.ContextVar[list[str] | None] = contextvars.ContextVar(
    "bridge_call_warnings", default=None)


def _collect_stderr_warnings(stderr: str | None) -> None:
    bucket = _CALL_WARNINGS.get()
    if bucket is None or not stderr:
        return
    from .writepolicy import WARNING_PREFIX
    bucket.extend(line[len(WARNING_PREFIX):] for line in stderr.splitlines()
                  if line.startswith(WARNING_PREFIX))


def _execute_tool(name: str, arguments: dict) -> dict:
    """Run one tool and return its result, with any write warnings the CLI
    reported added as `warnings` — the same key the in-process server uses."""
    token = _CALL_WARNINGS.set([])
    try:
        result = _execute_tool_core(name, arguments)
        warnings = list(_CALL_WARNINGS.get() or [])
    finally:
        _CALL_WARNINGS.reset(token)
    if warnings and isinstance(result, dict):
        result = {**result, "warnings": [*result.get("warnings", []), *warnings]}
    return result


def _execute_tool_core(name: str, arguments: dict) -> dict:
    if name not in TRANSLATORS:
        raise BridgeError(
            f"tool '{name}' is not yet supported by the MCP bridge (subprocess/CLI "
            "transport) — it exists (see tools/list) but has no CLI translation here "
            "yet. Use the in-process mcp_server.py, or `brain` directly, for now."
        )
    if name == "project_context":
        return _execute_project_context(arguments)
    argv, stdin_data = TRANSLATORS[name](arguments)
    proc = _run_brain(argv, stdin_data=stdin_data)
    if proc.returncode != 0:
        raise BridgeError((proc.stderr or proc.stdout or f"brain exited {proc.returncode}").strip())

    if name == "read_memory":
        return {"id": arguments["id"], "content": proc.stdout}
    if name == "write_handoff":
        # `brain handoff write` has no --json (nothing else needs it) —
        # its one line of success output is a fixed, code-owned format:
        # "Handoff written: <path>\n". Parsed here rather than adding a
        # flag for a single caller, same discipline as list_projects below.
        prefix = "Handoff written: "
        line = proc.stdout.strip()
        if not line.startswith(prefix):
            raise BridgeError(f"unexpected output from `brain handoff write`: {line!r}")
        return {"updated_path": line[len(prefix):]}
    if name == "list_projects":
        # `brain projects` has no --json (not needed for anything else this
        # bridge does) — parsed here rather than adding one more CLI flag
        # for a single caller. Format: "{id}  [{status}]  {name}\n    {path}".
        projects = []
        lines = proc.stdout.splitlines()
        for i in range(0, len(lines) - 1, 2):
            head, path_line = lines[i], lines[i + 1]
            if "[" not in head or "]" not in head:
                continue
            id_part, rest = head.split("  [", 1)
            status, _, name_part = rest.partition("]  ")
            projects.append({
                "id": id_part.strip(), "status": status.strip(),
                "name": name_part.strip(), "path": path_line.strip(),
            })
        return {"projects": projects}

    text = proc.stdout.strip()
    if not text:
        return {}
    try:
        result = json.loads(text)
    except json.JSONDecodeError as exc:
        raise BridgeError(f"brain produced non-JSON output for '{name}': {exc}") from exc

    if name == "update_project_status":
        status_change = result.get("status_change") or {}
        return {"id": result["id"], **status_change}
    if name == "update_project_path":
        path_change = result.get("path_change") or {}
        return {"id": result["id"], **path_change}
    return result


def handle_request(req: dict) -> dict | None:
    method = req.get("method")
    req_id = req.get("id")
    is_notification = req_id is None and "id" not in req

    def ok(result):
        return None if is_notification else {"jsonrpc": "2.0", "id": req_id, "result": result}

    def err(code, message):
        return None if is_notification else {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}

    global _CURRENT_CLIENT

    try:
        if method == "initialize":
            client_info = (req.get("params") or {}).get("clientInfo") or {}
            _CURRENT_CLIENT = client_info.get("name", "unknown")
            return ok({
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": SERVER_NAME, "version": BRIDGE_VERSION},
            })
        if method == "notifications/initialized":
            return None
        if method == "tools/list":
            return ok({"tools": _tools_list_payload()})
        if method == "tools/call":
            params = req.get("params", {})
            name = params.get("name")
            arguments = params.get("arguments", {}) or {}
            try:
                result = _execute_tool(name, arguments)
            except BridgeError as exc:
                return err(-32000, str(exc))
            return ok({"content": [{"type": "text", "text": json.dumps(result, indent=2, ensure_ascii=False, default=str)}]})
        if method == "ping":
            return ok({})
        return err(-32601, f"method not found: {method}")
    except Exception as exc:  # noqa: BLE001 — surface to the MCP client, never crash the bridge
        return err(-32000, str(exc))


def serve() -> None:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            continue
        response = handle_request(req)
        if response is not None:
            sys.stdout.write(json.dumps(response) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    serve()
