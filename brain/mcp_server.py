"""Minimal local MCP server for the Sako Brain — stdlib only, stdio transport.

No `mcp` SDK is installed in this environment (no pip available), so this
implements the small newline-delimited JSON-RPC 2.0 subset of the Model
Context Protocol needed for `tools/list` and `tools/call` by hand. If the
official `mcp` Python package becomes available later, this can be swapped
for `mcp.server.fastmcp.FastMCP` with the same tool functions — see README.

Run with:  python3 -m brain.mcp_server
Never expose this over a network socket — stdio only, local use only.

Write-policy note: every write tool here (`remember`, `update_memory`,
`write_handoff`, `create_decision`, `create_project`, `update_project_status`,
`update_project_path`, `close_project`, `update_project_section`, `create_memory_note`,
`file_inbox_note`, `create_timeline_event`) is a thin wrapper over the same business-logic
function the CLI calls — no tool
duplicates logic the CLI doesn't also have. None bypasses
what a human typing the equivalent `brain` command would be subject to —
as of v0.10.1 this is literally true, not just aspirational: the
secret-pattern scan and the confirm_restricted gate both live in
writepolicy.py (shared with the CLI, which mcp_bridge.py shells out to
for every one of its own write tools), not duplicated here. Each
free-text-carrying tool runs the same secret-pattern scan `brain doctor`
uses (refusing outright on a match, the same as `brain git snapshot`/`brain
backup run` do); writing `sensitivity: restricted` content requires an
explicit `confirm_restricted: true` argument (the CLI's equivalent:
`--confirm-restricted`), so a restricted write can never happen as an
unnoticed side effect of a tool call. `queue_memory` exposes the
Level 2 pending-memory queue (see `memoryqueue.py`) for MCP-only clients —
the "durable-seeming but not explicitly confirmed" case — as a
non-authoritative staging step rather than an immediate write;
`list_queued_memory`, `accept_queued_memory` and `reject_queued_memory`
let the entry's owner review it from the same client.
"""
from __future__ import annotations

import dataclasses
import json
import sys
from datetime import datetime
from pathlib import Path

from . import audit, capture, context as context_mod, discover as discover_mod, memoryops, memoryqueue, projectops, projectsync
from . import decision as decision_mod
from . import handoff as handoff_mod
from . import listing
from . import search as search_mod
from . import state as state_mod
from . import timeline as timeline_mod
from . import textedit
from . import update as update_mod
from . import rolepolicy
from . import validate as validate_mod
from . import visibility
from . import writepolicy
from . import paths as paths_mod
from . import __version__
from .paths import Config, default_config
from .registry import find_visible_project, load_visible_registry

PROTOCOL_VERSION = "2024-11-05"
SERVER_NAME = paths_mod.APP_DIRNAME
SERVER_VERSION = __version__   # never duplicated — see brain/__init__.py

# Set once per process from the `initialize` request's clientInfo, if the
# client sends one — stdio is one connection per spawned process, so a
# module-level value is safe here (no cross-client leakage).
_CURRENT_CLIENT = "unknown"

# Result dict keys safe to log as a one-line "detail" — all are ids/paths,
# never free-text content (title/text/append_text/candidate_fact are never
# logged, on purpose).
_SAFE_DETAIL_KEYS = ("id", "created_path", "updated_path", "queued_id", "path")


# Shared write policy (secret-pattern scanning, restricted-confirmation)
# now lives in writepolicy.py — used by this server AND by the CLI write
# path the MCP bridge shells out to, so both transports enforce the same
# rule instead of one having it and the other silently not. Kept as a
# module-level alias so any code still catching McpWriteRefused by name
# keeps working.
McpWriteRefused = writepolicy.WritePolicyError


def _audit_write_refusal(config: Config, tool: str, arguments: dict, exc: Exception) -> None:
    """This server applies writepolicy/rolepolicy in-process, so its refusals
    never reach cli.main()'s `write.refused` audit. Same event and detail
    shape as there — the tool name and a reason code, never the refused text."""
    detail = f"command=mcp {tool} reason={getattr(exc, 'reason', type(exc).__name__)}"
    target = arguments.get("id")
    if isinstance(target, str) and target:
        detail += f" id={target}"
    audit.log_event(config, event="write.refused", principal_id=config.acting_principal,
                    **audit.caller_provenance(config), detail=detail)


def _log_call(config: Config, tool: str, success: bool, result=None, error: str = "") -> None:
    """One redaction-safe line per tool call: timestamp, client, tool name,
    success/failure, and only an id/path-shaped detail if one is available
    in the result — never a query string, note title, or body text, and
    never full restricted content."""
    try:
        config.logs_dir.mkdir(parents=True, exist_ok=True)
        log_path = config.logs_dir / f"mcp-{datetime.now():%Y-%m}.log"
        status = "OK" if success else "FAILED"
        line = f"{datetime.now().isoformat(timespec='seconds')}  client={_CURRENT_CLIENT}  tool={tool}  {status}"
        if success and isinstance(result, dict):
            for key in _SAFE_DETAIL_KEYS:
                if key in result and result[key]:
                    line += f"  {key}={result[key]}"
                    break
        elif not success and error:
            # Error messages here are our own refusal text (e.g. "possible
            # API key found" / "confirm_restricted required") — never the
            # caller's input — so safe to log as-is.
            line += f"  reason={error[:200]}"
        with open(log_path, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
        paths_mod.ensure_private_file(log_path)
    except OSError:
        pass  # logging must never crash the server


def _read_note_text(config: Config, note_id: str) -> str:
    return visibility.read_visible_note_text(config, config.acting_principal, note_id)


_scan_for_secrets = writepolicy.scan_write_text
_require_restricted_confirmation = writepolicy.require_restricted_confirmation


# ---- tool implementations -------------------------------------------------

def tool_search_memory(config: Config, query: str, limit: int = 20) -> dict:
    """RANKED FULL-TEXT SEARCH over note text, truncated at `limit`. NOT a
    metadata filter and NOT a complete listing.

    A query like "status: proposed" is matched as the WORDS "status" and
    "proposed" against title/body/tags — so it returns records whose status
    is `decided` (their body text quotes the word, e.g. in a template
    heading or a superseded-history line) and omits `proposed` ones that
    never spell it out. Use `list_notes` for any question of the form "all
    X with status Y", "every open decision", "what is still pending" — it
    filters on frontmatter and reports its own completeness. Results here
    are ranked by relevance, so they are also NOT a stable or exhaustive
    enumeration of anything.
    """
    results = search_mod.search(config, query, limit=limit)
    return {"results": [r.__dict__ for r in results]}


def tool_list_notes(config: Config, type: str | None = None, status: str | None = None,
                     project: str | None = None, tag: str | None = None,
                     limit: int = listing.DEFAULT_LIMIT, offset: int = 0) -> dict:
    """COMPLETE listing by METADATA — the correct tool for "every decision
    with status proposed", "all notes for project X", or any other question
    that needs an exhaustive answer rather than the best text matches.

    Both discovery and filtering read canonical Markdown directly, never the
    search index, so a note written a second ago is listed now and a note
    deleted a second ago is not, with no reindex in between. Filters
    (`type`, `status`, `project`, `tag`) come from each note's live
    frontmatter, never its text, so the result does not depend on what the
    body happens to say. Ordering is deterministic: updated descending, then
    id ascending.

    Three completeness fields, and they mean different things:
    `source_complete` is false when a visible file could not be read as a note
    (`unreadable`) or lacks metadata (`unstructured_skipped`) — those are missing from
    the listing whatever the filters say. It is also false when traversal
    fails or a file's visibility cannot be established; these unknowns add
    no paths or counts. A known ACL denial does not affect the result.
    `page_complete` is false whenever
    `entries` is a window rather than the whole match set: any `offset > 0`,
    any `limit` that cut the result, the FINAL page, and an offset past the
    last match all count as windows. `complete` is both together, and is
    the only field that means "entries is the full answer" — never report a
    count as complete without it. `next_offset` continues the listing, or is
    null when nothing follows this page.

    `total_visible` counts only matches this caller may see. `status` is
    validated against the vault's own vocabulary, so a typo is refused
    instead of returning an empty list that reads like "none exist".
    """
    try:
        result = listing.list_notes(config, type=type, status=status, project=project,
                                     tag=tag, limit=limit, offset=offset)
    except listing.ListingError as exc:
        return {"error": str(exc)}
    return listing.result_to_dict(result)


def tool_get_context(config: Config, query: str, limit: int = 10,
                      include_projects: bool = True, include_timeline: bool = True,
                      include_restricted: bool = False, type: str | None = None,
                      tag: str | None = None) -> dict:
    """Higher-level context retrieval: search + rank + concise structured
    results (id/title/snippet/provenance/current-vs-historical), never full
    note bodies. Restricted notes excluded unless include_restricted=true."""
    result = context_mod.get_context(
        config, query, limit=limit, include_projects=include_projects,
        include_timeline=include_timeline, include_restricted=include_restricted,
        type=type or None, tag=tag or None,
    )
    return result.to_dict()


def tool_read_memory(config: Config, id: str) -> dict:
    """One full record by its exact id, resolved from Markdown (never the
    search index, so a note written a second ago is readable now).

    "Not found" is returned identically whether the id does not exist, its
    frontmatter does not parse, or the record simply is not visible to the
    calling principal — deliberately indistinguishable, so a caller cannot
    enumerate other people's records. Never report "no such record" when
    "not visible to this principal" is the honest statement.
    """
    return {"id": id, "content": _read_note_text(config, id)}


def tool_remember(config: Config, type: str, title: str, text: str = "",
                   tags: list | None = None, people: list | None = None,
                   projects: list | None = None, sensitivity: str = "normal",
                   confidence: str = "fact", source: str = "", source_date: str = "",
                   confirm_restricted: bool = False, audience: list | None = None) -> dict:
    """Raw capture into the inbox, for triage later — the deliberately
    unstructured write path. Use `create_memory_note` instead when the note
    already has an obvious final home, and the dedicated
    `create_decision`/`create_project`/`create_timeline_event` tools for
    those types. Secret-shaped content is refused outright, and
    `sensitivity="restricted"` requires `confirm_restricted=true`."""
    _require_restricted_confirmation(config, config.acting_principal, sensitivity, confirm_restricted)
    rolepolicy.require_audience_allowed(config, config.acting_principal, audience)
    _scan_for_secrets(title, text, config=config)
    path = capture.capture(
        config, type_=type, title=title, text=text, tags=tags, people=people,
        projects=projects, sensitivity=sensitivity, confidence=confidence, source=source,
        source_date=source_date, audience=audience,
    )
    return {"created_path": str(path.relative_to(config.brain_root))}


def tool_update_memory(config: Config, id: str, set_fields: dict | None = None,
                        append_text: str | None = None, confirm_restricted: bool = False) -> dict:
    """Set frontmatter fields and/or append to the body of one existing
    record. Never rewrites or deletes existing body content — history is
    appended to, never edited in place.

    Only the record's `owner_principal` may modify it; being in its
    `audience` grants read access only. An id claimed by more than one file
    is refused rather than resolved by preference, so a duplicate cannot
    quietly split a record's history across two files.

    On a project record, `status` and `path` cannot be changed here — use
    update_project_status / update_project_path, which keep the registry in
    sync.
    """
    set_fields = set_fields or {}
    if set_fields.get("sensitivity") == "restricted":
        _require_restricted_confirmation(config, config.acting_principal, "restricted", confirm_restricted)
    if "audience" in set_fields:
        rolepolicy.require_audience_allowed(config, config.acting_principal, set_fields["audience"])
    _scan_for_secrets(append_text or "", *(str(v) for v in set_fields.values()), config=config)
    path = update_mod.update_memory(config, id, set_fields=set_fields, append_text=append_text)
    return {"updated_path": str(path.relative_to(config.brain_root))}


def tool_replace_text(config: Config, id: str, old_text: str, new_text: str,
                       if_match: str | None = None, dry_run: bool = False,
                       expected_count: int = 1, confirm_restricted: bool = False) -> dict:
    """Thin wrapper over textedit.replace_text() — the exact function
    `brain edit` calls. No new logic: exact match (once by default),
    mandatory if_match for a real write, history refused, links judged on
    what the edit adds. A technical correction of history is not offered
    here: it is a host-local administrative operation (`brain edit
    --technical-correction` in a shell on the vault's own machine)."""
    result = textedit.replace_text(
        config, id, old_text, new_text, if_match=if_match, dry_run=dry_run,
        expected_count=expected_count, confirm_restricted=confirm_restricted,
    )
    return textedit.result_payload(config, result, dry_run=dry_run)


def tool_queue_memory(config: Config, candidate_fact: str, entities: list | None = None,
                       source: str = "", source_date: str = "", proposed_destination: str = "",
                       proposed_type: str = "fact", sensitivity: str = "normal",
                       confidence: str = "assumption", reason: str = "",
                       confirm_restricted: bool = False, audience: list | None = None) -> dict:
    """Queue a plausible but unconfirmed durable fact for the owner's review instead of writing a record (Level 2).

    The entry belongs to the calling principal and is private unless
    `audience` says otherwise. Nothing is written into the Brain until the
    owner accepts it (accept_queued_memory). Secret-shaped content is
    refused; `sensitivity="restricted"` requires `confirm_restricted=true`."""
    _require_restricted_confirmation(config, config.acting_principal, sensitivity, confirm_restricted)
    rolepolicy.require_audience_allowed(config, config.acting_principal, audience)
    _scan_for_secrets(candidate_fact, reason, config=config)
    entry = memoryqueue.add(
        config, candidate_fact=candidate_fact, entities=entities, source=source,
        source_date=source_date, proposed_destination=proposed_destination,
        proposed_type=proposed_type, sensitivity=sensitivity, confidence=confidence, reason=reason,
        audience=audience,
    )
    return {"queued_id": entry.id, "status": entry.status}


def _queue_listing(entries: list, include_restricted: bool) -> dict:
    shown = [e for e in entries if include_restricted or e.sensitivity != "restricted"]
    return {"entries": [dataclasses.asdict(e) for e in shown],
            "restricted_omitted": len(entries) - len(shown)}


def tool_list_queued_memory(config: Config, include_resolved: bool = False,
                             include_restricted: bool = False) -> dict:
    """Pending-memory entries the caller may see: their own, plus any shared with them through audience.

    Pending only unless include_resolved=true. Restricted entries are
    counted in restricted_omitted, not listed, unless include_restricted=true."""
    entries = (memoryqueue.list_all(config) if include_resolved
               else memoryqueue.list_pending(config))
    return _queue_listing(entries, include_restricted)


def tool_accept_queued_memory(config: Config, id: str, title: str | None = None,
                               confirm_restricted: bool = False) -> dict:
    """Accept one of your own pending-memory entries: write it into the Brain as a note in the inbox.

    Only the entry's owner may accept it; being in its audience is not
    enough. The note gets the entry's type, sensitivity, provenance and
    audience. Accepting a restricted entry requires confirm_restricted=true.
    Ask the user before accepting — the queue exists so a person decides."""
    _scan_for_secrets(title or "", config=config)
    entry = memoryqueue.accept(config, id, title=title, confirm_restricted=confirm_restricted)
    return dataclasses.asdict(entry)


def tool_reject_queued_memory(config: Config, id: str, note: str = "") -> dict:
    """Reject one of your own pending-memory entries; it stays in the queue as rejected, for history.

    Only the entry's owner may reject it."""
    _scan_for_secrets(note, config=config)
    entry = memoryqueue.reject(config, id, note=note)
    return dataclasses.asdict(entry)


def tool_list_projects(config: Config) -> dict:
    """Every registered project this caller may see, with its id, name,
    status and working-directory path. The registry is authoritative for
    which projects exist; a project's own record and its latest handoff
    carry the detail."""
    return {"projects": [e.__dict__ for e in load_visible_registry(config, config.acting_principal)]}


def tool_get_project(config: Config, id: str) -> dict:
    """One registered project's registry entry plus its `current_state`: the
    record's `Current state` section and the date it was last written. That
    section is where the project stands; the rest of the record is history.
    An empty or old `current_state.updated` means it may not reflect the
    latest work — read the latest handoff too, and for code state check the
    actual repository. `path_exists` is null where this host cannot see the
    working directory (the canonical server): unknown, not missing."""
    e = find_visible_project(config, config.acting_principal, id)
    if not e:
        raise KeyError(f"no registered project with id or alias '{id}'")
    return {"registry": e.__dict__, "path_exists": projectops.project_path_exists(config, e.path),
            "current_state": projectops.read_current_state(config, e.id)}


def tool_search_timeline(config: Config, query: str = "", limit: int = 50) -> dict:
    """Dated timeline events, newest first, optionally narrowed by a
    full-text `query` over their text. Like `search_memory` this is text
    matching with a limit, not a metadata filter — use `list_notes` when the
    question needs a complete enumeration."""
    entries = timeline_mod.list_timeline(config)
    if query:
        q = query.lower()
        entries = [e for e in entries if q in e.title.lower() or q in e.id.lower()]
    return {"entries": [e.__dict__ for e in entries[:limit]]}


def tool_project_context(config: Config, id: str) -> dict:
    """Everything needed to resume one project in a single call:
    `current_state` (the record's `Current state` section and its date —
    where the project stands; the rest of the record is history), its record,
    its latest handoff, and (only when Brain runs on the same machine as the
    project) live git/filesystem facts. `filesystem_facts` is null whenever
    the project directory is not visible from where Brain itself runs —
    null means "not checked from here", never "nothing there"."""
    e = find_visible_project(config, config.acting_principal, id)
    if not e:
        raise KeyError(f"no registered project with id or alias '{id}'")
    facts = projectsync.gather(e.path)
    record_text = ""
    try:
        record_text = _read_note_text(config, e.id)
    except FileNotFoundError:
        pass
    return {"registry": e.__dict__, "current_state": projectops.read_current_state(config, e.id),
            "record": record_text, "filesystem_facts": facts.__dict__}


def tool_write_handoff(config: Config, project_id: str, attempted: str = "", changed: str = "",
                        working_state: str = "", unresolved: str = "", next_action: str = "",
                        files_changed: list | None = None, decisions: list | None = None,
                        source: str | None = None, audience: list | None = None) -> dict:
    """Thin wrapper over handoff.write() — the exact function the CLI's
    `brain handoff write` already calls, including its existing refusal on
    an all-blank payload. No new logic. `source` defaults to the connected
    MCP client's own reported name (`_CURRENT_CLIENT`, set from
    `initialize`'s clientInfo) rather than a hardcoded value — this is the
    one call site that previously hardcoded "claude-session" regardless of
    which client (or human) actually wrote the handoff."""
    rolepolicy.require_audience_allowed(config, config.acting_principal, audience)
    _scan_for_secrets(attempted, changed, working_state, unresolved, next_action,
                       *(files_changed or []), *(decisions or []), config=config)
    sections = handoff_mod.HandoffSections(
        attempted=attempted, changed=changed, working_state=working_state,
        unresolved=unresolved, next_action=next_action,
        files_changed=files_changed or [], decisions=decisions or [],
    )
    path = handoff_mod.write(config, project_id, sections, source=source or _CURRENT_CLIENT,
                              audience=audience)
    return {"updated_path": str(path.relative_to(config.brain_root))}


def tool_create_decision(config: Config, title: str, context: str = "", options: str = "",
                          decision: str = "", reasoning: str = "", consequences: str = "",
                          status: str = "proposed", people: list | None = None,
                          projects: list | None = None, tags: list | None = None,
                          sensitivity: str = "normal", source: str = "", source_date: str = "",
                          supersedes: str | None = None, confirm_restricted: bool = False,
                          audience: list | None = None) -> dict:
    """Thin wrapper over decision.create_decision() — the exact function
    `brain decision create` already calls. No new logic."""
    _require_restricted_confirmation(config, config.acting_principal, sensitivity, confirm_restricted)
    rolepolicy.require_audience_allowed(config, config.acting_principal, audience)
    _scan_for_secrets(title, context, options, decision, reasoning, consequences, config=config)
    path = decision_mod.create_decision(
        config, title=title, context=context, options=options, decision=decision,
        reasoning=reasoning, consequences=consequences, status=status, people=people,
        projects=projects, tags=tags, sensitivity=sensitivity, source=source,
        source_date=source_date, supersedes=supersedes, audience=audience,
    )
    return {"created_path": str(path.relative_to(config.brain_root)),
            "id": decision_mod.created_id(path)}


def tool_create_project(config: Config, id: str, name: str, path: str, status: str = "active",
                         category: str | None = None, aliases: list | None = None,
                         audience: list | None = None) -> dict:
    """Thin wrapper over projectops.create_project(). No new logic. Never
    copies project source files — `path` is a reference only."""
    rolepolicy.require_audience_allowed(config, config.acting_principal, audience)
    _scan_for_secrets(name, category or "", config=config)
    dest = projectops.create_project(
        config, id=id, name=name, path=path, status=status, category=category, aliases=aliases,
        audience=audience,
    )
    return {"created_path": str(dest.relative_to(config.brain_root))}


def _status_change_payload(config: Config, result) -> dict:
    """One shape for both status-change tools, so `index_updated` and the
    handoff relocation cannot be reported by one and omitted by the other."""
    return {
        "id": result.id, "old_status": result.old_status, "new_status": result.new_status,
        "moved": result.moved, "registry_updated": result.registry_updated,
        "index_updated": result.index_updated,
        "handoff_moved": (str(result.handoff_new_path.relative_to(config.brain_root))
                           if result.handoff_new_path else None),
        "updated_path": str(result.new_path.relative_to(config.brain_root)),
    }


def tool_update_project_status(config: Config, id: str, status: str) -> dict:
    """Move a project record between status folders and sync its registry
    entry and its handoff document, in one call — the one thing plain
    `update_memory` cannot do.

    All-or-nothing: if any step fails, every step is rolled back and an
    error is raised; it never reports success on a partially applied change.
    Safe to re-run — it computes what to change from the actual state on
    disk, so repeating it after a failure converges, and repeating it on an
    already-correct project is a no-op. `index_updated: false` means the
    record and registry are correct but the search-index cache is behind and
    `brain index` should be run."""
    result = projectops.set_project_status(config, id, status)
    return _status_change_payload(config, result)


def tool_update_project_path(config: Config, id: str, path: str) -> dict:
    """Change a project's working-directory path in its record AND its
    registry entry, together — `update_memory` with `path` would change
    only the record. The path is a reference only and is not checked for
    existence (the server usually cannot see it); it must be absolute and
    must not point into the vault. Safe to re-run: `changed: false` means
    both already named this path."""
    _scan_for_secrets(path, config=config)
    r = projectops.set_project_path(config, id, path)
    return {
        "id": r.id, "old_path": r.old_path, "new_path": r.new_path, "changed": r.changed,
        "registry_updated": r.registry_updated, "index_updated": r.index_updated,
        "updated_path": str(r.record_path.relative_to(config.brain_root)),
    }


def tool_close_project(config: Config, id: str, summary: str = "") -> dict:
    """Thin wrapper over projectops.close_project(). No new logic."""
    _scan_for_secrets(summary, config=config)
    result = projectops.close_project(config, id, summary=summary)
    return _status_change_payload(config, result)


def tool_update_project_section(config: Config, id: str, section: str, mode: str, content: str,
                                 if_match: str | None = None) -> dict:
    """Thin wrapper over projectops.update_section() — the exact function
    `brain project section-update` already calls. No new logic. `section`
    is validated against a fixed allowlist server-side; never an arbitrary
    path or line range. Link targets are judged on what the edit adds, inside
    update_section, not here: a replace re-sends the section's existing text,
    and a bad link already there must not block the edit."""
    writepolicy.scan_for_secrets(content)
    path = projectops.update_section(config, id, section, mode, content, if_match=if_match)
    writepolicy.warn_unresolved_wikilinks(config, config.acting_principal, content)
    return {"updated_path": str(path.relative_to(config.brain_root))}


def tool_create_memory_note(config: Config, type: str, title: str, text: str = "",
                             tags: list | None = None, people: list | None = None,
                             projects: list | None = None, sensitivity: str = "normal",
                             confidence: str = "fact", source: str = "", source_date: str = "",
                             area: str | None = None, doc_path: str = "",
                             confirm_restricted: bool = False, audience: list | None = None) -> dict:
    """Thin wrapper over memoryops.create_memory() — the exact function
    `brain note create` already calls. No new logic. Never accepts a
    client-supplied path: the destination is derived from `type` (plus a
    validated `area` for facts), never taken as-is."""
    _require_restricted_confirmation(config, config.acting_principal, sensitivity, confirm_restricted)
    rolepolicy.require_audience_allowed(config, config.acting_principal, audience)
    _scan_for_secrets(title, text, config=config)
    path = memoryops.create_memory(
        config, type_=type, title=title, text=text, tags=tags, people=people,
        projects=projects, sensitivity=sensitivity, confidence=confidence,
        source=source, source_date=source_date, area=area, doc_path=doc_path,
        audience=audience,
    )
    return {"created_path": str(path.relative_to(config.brain_root))}


def tool_file_inbox_note(config: Config, id: str, area: str | None = None) -> dict:
    """Thin wrapper over memoryops.file_note() — the exact function
    `brain note file` already calls. No new logic. Moves one note out of
    the inbox to where its type belongs (event: timeline; person/knowledge/
    document: fixed bucket; fact: needs `area`). Never accepts a path,
    never touches content, refuses anything outside the inbox, and only the
    note's owner may move it."""
    src, dest = memoryops.file_note(config, id, area=area)
    return {"moved_from": str(src.relative_to(config.brain_root)),
            "filed_path": str(dest.relative_to(config.brain_root))}


def tool_create_timeline_event(config: Config, title: str, valid_from: str,
                                what_happened: str = "", why_it_matters: str = "",
                                people: list | None = None, projects: list | None = None,
                                tags: list | None = None, sensitivity: str = "normal",
                                confidence: str = "fact", source: str = "", source_date: str = "",
                                confirm_restricted: bool = False, audience: list | None = None,
                                supersedes: str | None = None) -> dict:
    """Thin wrapper over timeline.create_event(). No new logic."""
    _require_restricted_confirmation(config, config.acting_principal, sensitivity, confirm_restricted)
    rolepolicy.require_audience_allowed(config, config.acting_principal, audience)
    _scan_for_secrets(title, what_happened, why_it_matters, config=config)
    path = timeline_mod.create_event(
        config, title=title, valid_from=valid_from, what_happened=what_happened,
        why_it_matters=why_it_matters, people=people, projects=projects, tags=tags,
        sensitivity=sensitivity, confidence=confidence, source=source, source_date=source_date,
        audience=audience, supersedes=supersedes or None,
    )
    return {"created_path": str(path.relative_to(config.brain_root))}


def tool_get_operational_state(config: Config, include_restricted: bool = False,
                                timeline_window_days: int = 14) -> dict:
    """Deterministic, read-only operational-state snapshot: projects,
    decisions, memory queue, handoffs, backlog documents (tag `backlog`,
    each with a status VERIFIED / NEEDS_RECONCILIATION / UNKNOWN, the
    records changed since its last reconciliation, and the older `stale`
    flag — read them by id before saying what is open), doctor, timeline,
    systemd timers, and a
    reference to the last saved integrity manifest. No AI, no
    network calls, never writes anything. Restricted content excluded
    unless include_restricted=true."""
    result = state_mod.get_operational_state(
        config, include_restricted=include_restricted,
        timeline_window_days=timeline_window_days,
    )
    return dataclasses.asdict(result)


def tool_reconcile_backlog(config: Config, id: str, reviewed: list | None = None,
                           dry_run: bool = False, inputs_digest: str | None = None) -> dict:
    """Backlog reconciliation (same as `brain backlog reconcile`). First
    call with dry_run=true: it returns the status and the records changed
    since the last reconciliation. Read each, bring the backlog document up
    to date, then call again with reviewed= exactly that list. Refused,
    with nothing written, when reviewed is missing or differs from the
    current changes, or inputs_digest (from the dry run) shows anything
    changed since, so a backlog is never marked VERIFIED without the
    comparison."""
    from . import backlog

    if dry_run:
        return backlog.pending(config, id)
    if reviewed is None:
        raise backlog.BacklogError("reviewed is required: pass the ids from a dry_run, "
                                   "after reading them; nothing was modified")
    result = backlog.reconcile(config, id, reviewed=[str(r) for r in reviewed],
                               expected_digest=None if inputs_digest is None else str(inputs_digest))
    result["path"] = str(Path(result["path"]).relative_to(config.brain_root))
    return result


TOOLS = {
    "search_memory": (tool_search_memory, {
        "type": "object",
        "properties": {"query": {"type": "string"}, "limit": {"type": "integer"}},
        "required": ["query"],
    }),
    "list_notes": (tool_list_notes, {
        "type": "object",
        "properties": {
            "type": {"type": "string", "description": "note type, e.g. decision | project | document | knowledge"},
            "status": {"type": "string", "description": "frontmatter status, e.g. proposed | decided | superseded (validated against this vault's vocabulary)"},
            "project": {"type": "string", "description": "only notes whose `projects:` list contains this project id"},
            "tag": {"type": "string", "description": "only notes whose `tags:` list contains this tag"},
            "limit": {"type": "integer", "description": f"max entries per page (default {listing.DEFAULT_LIMIT}, max {listing.MAX_LIMIT}); the result always reports the full visible count regardless, and any limit that cuts the result sets page_complete=false"},
            "offset": {"type": "integer", "description": "skip this many entries — pass `next_offset` from a previous page. Any offset above 0 makes the result a page, so page_complete and complete are false even on the last page"},
        },
    }),
    "read_memory": (tool_read_memory, {
        "type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"],
    }),
    "get_context": (tool_get_context, {
        "type": "object",
        "properties": {
            "query": {"type": "string"},
            "limit": {"type": "integer"},
            "include_projects": {"type": "boolean"},
            "include_timeline": {"type": "boolean"},
            "include_restricted": {"type": "boolean", "description": "Default false — set true only when restricted content is directly relevant and intended"},
            "type": {"type": "string", "description": "only notes of this type, as in list_notes (e.g. knowledge | decision); projects/timeline are kept only for type project/event"},
            "tag": {"type": "string", "description": "only notes whose `tags:` list contains this tag, as in list_notes; leaves projects/timeline empty"},
        },
        "required": ["query"],
    }),
    "remember": (tool_remember, {
        "type": "object",
        "properties": {
            "type": {"type": "string"}, "title": {"type": "string"}, "text": {"type": "string"},
            "tags": {"type": "array", "items": {"type": "string"}},
            "people": {"type": "array", "items": {"type": "string"}},
            "projects": {"type": "array", "items": {"type": "string"}},
            "sensitivity": {"type": "string"}, "confidence": {"type": "string"}, "source": {"type": "string"},
            "source_date": {"type": "string"},
            "confirm_restricted": {"type": "boolean", "description": "Required (true) when sensitivity='restricted'"},
            "audience": {"type": "array", "items": {"type": "string"},
                         "description": "Explicit sharing (Stage 2), e.g. ['group:household'] or ['principal:ania'] -- omit for private (default: owner only)"},
        },
        "required": ["type", "title"],
    }),
    "update_memory": (tool_update_memory, {
        "type": "object",
        "properties": {
            "id": {"type": "string"},
            "set_fields": {"type": "object"},
            "append_text": {"type": "string"},
            "confirm_restricted": {"type": "boolean", "description": "Required (true) when set_fields.sensitivity='restricted'"},
        },
        "required": ["id"],
    }),
    "replace_text": (tool_replace_text, {
        "type": "object",
        "properties": {
            "id": {"type": "string"},
            "old_text": {"type": "string", "description": "Exact body text to replace; must occur expected_count times (default once). History (handoffs, timeline events, Archive sections) is refused"},
            "new_text": {"type": "string"},
            "if_match": {"type": "string", "description": "sha256 of the note as last read — required unless dry_run; a dry run returns it"},
            "dry_run": {"type": "boolean", "description": "Return the diff and current sha256; write nothing"},
            "expected_count": {"type": "integer"},
            "confirm_restricted": {"type": "boolean", "description": "Required to edit a record whose sensitivity is restricted"},
        },
        "required": ["id", "old_text", "new_text"],
    }),
    "queue_memory": (tool_queue_memory, {
        "type": "object",
        "properties": {
            "candidate_fact": {"type": "string"},
            "entities": {"type": "array", "items": {"type": "string"}},
            "source": {"type": "string"}, "source_date": {"type": "string"},
            "proposed_destination": {"type": "string"}, "proposed_type": {"type": "string"},
            "sensitivity": {"type": "string"}, "confidence": {"type": "string"}, "reason": {"type": "string"},
            "confirm_restricted": {"type": "boolean", "description": "Required (true) when sensitivity='restricted'"},
            "audience": {"type": "array", "items": {"type": "string"},
                         "description": "Explicit sharing (Stage 2), e.g. ['group:household'] -- omit for private (default: owner only). Carried over to the note if accepted"},
        },
        "required": ["candidate_fact"],
    }),
    "list_queued_memory": (tool_list_queued_memory, {
        "type": "object",
        "properties": {
            "include_resolved": {"type": "boolean", "description": "Also list accepted and rejected entries (default false)"},
            "include_restricted": {"type": "boolean", "description": "Default false — set true only when restricted content is directly relevant and intended"},
        },
    }),
    "accept_queued_memory": (tool_accept_queued_memory, {
        "type": "object",
        "properties": {
            "id": {"type": "string", "description": "Entry id, e.g. mem-1a2b3c4d"},
            "title": {"type": "string", "description": "Note title; default: the first 80 characters of the fact"},
            "confirm_restricted": {"type": "boolean", "description": "Required (true) when the entry is restricted"},
        },
        "required": ["id"],
    }),
    "reject_queued_memory": (tool_reject_queued_memory, {
        "type": "object",
        "properties": {
            "id": {"type": "string", "description": "Entry id, e.g. mem-1a2b3c4d"},
            "note": {"type": "string", "description": "Why it was rejected"},
        },
        "required": ["id"],
    }),
    "list_projects": (tool_list_projects, {"type": "object", "properties": {}}),
    "get_project": (tool_get_project, {
        "type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"],
    }),
    "search_timeline": (tool_search_timeline, {
        "type": "object", "properties": {"query": {"type": "string"}, "limit": {"type": "integer"}},
    }),
    "project_context": (tool_project_context, {
        "type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"],
    }),
    "write_handoff": (tool_write_handoff, {
        "type": "object",
        "properties": {
            "project_id": {"type": "string"},
            "attempted": {"type": "string"}, "changed": {"type": "string"},
            "working_state": {"type": "string"}, "unresolved": {"type": "string"},
            "next_action": {"type": "string"},
            "files_changed": {"type": "array", "items": {"type": "string"}},
            "decisions": {"type": "array", "items": {"type": "string"}},
            "source": {"type": "string", "description": "Overrides the auto-detected connected-client name for provenance; usually left unset"},
            "audience": {"type": "array", "items": {"type": "string"},
                         "description": "Explicit sharing (Stage 2), e.g. ['group:household'] or ['principal:ania'] -- omit for private (default: owner only)"},
        },
        "required": ["project_id"],
    }),
    "create_decision": (tool_create_decision, {
        "type": "object",
        "properties": {
            "title": {"type": "string"}, "context": {"type": "string"}, "options": {"type": "string"},
            "decision": {"type": "string"}, "reasoning": {"type": "string"}, "consequences": {"type": "string"},
            "status": {"type": "string", "description": "proposed | decided | superseded"},
            "people": {"type": "array", "items": {"type": "string"}},
            "projects": {"type": "array", "items": {"type": "string"}},
            "tags": {"type": "array", "items": {"type": "string"}},
            "sensitivity": {"type": "string"}, "source": {"type": "string"}, "source_date": {"type": "string"},
            "supersedes": {"type": "string", "description": "id of an older decision this replaces"},
            "confirm_restricted": {"type": "boolean", "description": "Required (true) when sensitivity='restricted'"},
            "audience": {"type": "array", "items": {"type": "string"},
                         "description": "Explicit sharing (Stage 2), e.g. ['group:household'] or ['principal:ania'] -- omit for private (default: owner only)"},
        },
        "required": ["title"],
    }),
    "create_project": (tool_create_project, {
        "type": "object",
        "properties": {
            "id": {"type": "string"}, "name": {"type": "string"},
            "path": {"type": "string", "description": "The project's real working directory — reference only, never copied"},
            "status": {"type": "string"}, "category": {"type": "string"},
            "aliases": {"type": "array", "items": {"type": "string"}},
            "audience": {"type": "array", "items": {"type": "string"},
                         "description": "Explicit sharing (Stage 2), e.g. ['group:household'] or ['principal:ania'] -- omit for private (default: owner only)"},
        },
        "required": ["id", "name", "path"],
    }),
    "update_project_status": (tool_update_project_status, {
        "type": "object",
        "properties": {"id": {"type": "string"}, "status": {"type": "string"}},
        "required": ["id", "status"],
    }),
    "update_project_path": (tool_update_project_path, {
        "type": "object",
        "properties": {
            "id": {"type": "string"},
            "path": {"type": "string", "description": "New absolute working-directory path — reference only, never read or copied"},
        },
        "required": ["id", "path"],
    }),
    "close_project": (tool_close_project, {
        "type": "object",
        "properties": {"id": {"type": "string"}, "summary": {"type": "string"}},
        "required": ["id"],
    }),
    "update_project_section": (tool_update_project_section, {
        "type": "object",
        "properties": {
            "id": {"type": "string"},
            "section": {"type": "string",
                        "description": f"one of: {', '.join(projectops.PROJECT_SECTION_ALLOWLIST)}"},
            "mode": {"type": "string", "description": "replace | append"},
            "content": {"type": "string"},
            "if_match": {"type": "string",
                         "description": "sha256 of the section's content as last read — optional optimistic-concurrency guard"},
        },
        "required": ["id", "section", "mode", "content"],
    }),
    "create_memory_note": (tool_create_memory_note, {
        "type": "object",
        "properties": {
            "type": {"type": "string", "description": "person | knowledge | document | fact | idea"},
            "title": {"type": "string"}, "text": {"type": "string"},
            "tags": {"type": "array", "items": {"type": "string"}},
            "people": {"type": "array", "items": {"type": "string"}},
            "projects": {"type": "array", "items": {"type": "string"}},
            "sensitivity": {"type": "string"}, "confidence": {"type": "string"},
            "source": {"type": "string"}, "source_date": {"type": "string"},
            "area": {"type": "string", "description": "Required for type='fact': an existing 20_AREAS/ subdirectory name"},
            "doc_path": {"type": "string", "description": "type='document' only: filesystem location of the actual document"},
            "confirm_restricted": {"type": "boolean", "description": "Required (true) when sensitivity='restricted'"},
            "audience": {"type": "array", "items": {"type": "string"},
                         "description": "Explicit sharing (Stage 2), e.g. ['group:household'] or ['principal:ania'] -- omit for private (default: owner only)"},
        },
        "required": ["type", "title"],
    }),
    "file_inbox_note": (tool_file_inbox_note, {
        "type": "object",
        "properties": {
            "id": {"type": "string", "description": "id of a note currently in the inbox"},
            "area": {"type": "string", "description": "Required for type='fact': an existing 20_AREAS/ subdirectory name"},
        },
        "required": ["id"],
    }),
    "create_timeline_event": (tool_create_timeline_event, {
        "type": "object",
        "properties": {
            "title": {"type": "string"},
            "valid_from": {"type": "string", "description": "The event's own date (YYYY-MM-DD) — sorts the timeline"},
            "what_happened": {"type": "string"}, "why_it_matters": {"type": "string"},
            "people": {"type": "array", "items": {"type": "string"}},
            "projects": {"type": "array", "items": {"type": "string"}},
            "tags": {"type": "array", "items": {"type": "string"}},
            "sensitivity": {"type": "string"}, "confidence": {"type": "string"},
            "source": {"type": "string"}, "source_date": {"type": "string"},
            "confirm_restricted": {"type": "boolean", "description": "Required (true) when sensitivity='restricted'"},
            "audience": {"type": "array", "items": {"type": "string"},
                         "description": "Explicit sharing (Stage 2), e.g. ['group:household'] or ['principal:ania'] -- omit for private (default: owner only)"},
            "supersedes": {"type": "string",
                           "description": "Id of an older event whose state this one replaces (a problem logged earlier and now fixed) -- marks it superseded so state readers stop reporting it as current"},
        },
        "required": ["title", "valid_from"],
    }),
    "reconcile_backlog": (tool_reconcile_backlog, {
        "type": "object",
        "properties": {
            "id": {"type": "string", "description": "backlog document id (type document, status current, tag backlog)"},
            "dry_run": {"type": "boolean", "description": "only report status and the records changed since the last reconciliation; writes nothing"},
            "reviewed": {"type": "array", "items": {"type": "string"},
                         "description": "the `changes` from a dry_run, after reading each and updating the document; [] when there were none"},
            "inputs_digest": {"type": "string", "description": "the `inputs_digest` from that dry_run; required with reviewed"},
        },
        "required": ["id"],
    }),
    "get_operational_state": (tool_get_operational_state, {
        "type": "object",
        "properties": {
            "include_restricted": {"type": "boolean", "description": "Default false — set true only when restricted content is directly relevant and intended"},
            "timeline_window_days": {"type": "integer"},
        },
    }),
}


def _tools_list_payload():
    return [
        {"name": name, "description": fn.__doc__ or name, "inputSchema": schema}
        for name, (fn, schema) in TOOLS.items()
    ]


def handle_request(config: Config, req: dict) -> dict | None:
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
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            })
        if method == "notifications/initialized":
            return None
        if method == "tools/list":
            return ok({"tools": _tools_list_payload()})
        if method == "tools/call":
            params = req.get("params", {})
            name = params.get("name")
            arguments = params.get("arguments", {}) or {}
            if name not in TOOLS:
                _log_call(config, str(name), success=False, error=f"unknown tool '{name}'")
                return err(-32602, f"unknown tool '{name}'")
            fn, _schema = TOOLS[name]
            token = writepolicy.collect_warnings()
            try:
                result = fn(config, **arguments)
            except Exception as exc:  # noqa: BLE001 — log then re-raise to the outer handler
                _log_call(config, name, success=False, error=str(exc))
                if isinstance(exc, (writepolicy.WritePolicyError, rolepolicy.RolePolicyError)):
                    _audit_write_refusal(config, name, arguments, exc)
                raise
            finally:
                warnings = writepolicy.collected_warnings(token)
            if warnings and isinstance(result, dict):
                result = {**result, "warnings": [*result.get("warnings", []), *warnings]}
            _log_call(config, name, success=True, result=result)
            return ok({"content": [{"type": "text", "text": json.dumps(result, indent=2, default=str)}]})
        if method == "ping":
            return ok({})
        return err(-32601, f"method not found: {method}")
    except Exception as exc:  # noqa: BLE001 — surface to the MCP client, don't crash the server
        return err(-32000, str(exc))


def serve(config: Config | None = None) -> None:
    config = config or default_config()
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            continue
        response = handle_request(config, req)
        if response is not None:
            sys.stdout.write(json.dumps(response) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    serve()
