"""`brain` — CLI for the Sako Brain personal knowledge system."""
from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import json
import sys
from pathlib import Path

from . import assistant, audit, backup, capture, context as context_mod, decision as decision_mod, discover, gitops, handoff, identity, indexer, integrity, listing, memoryops, memoryqueue, migrate_stage2, projectops, projectsync, rolepolicy, search, state as state_mod, systemdstatus, timeline, update as update_mod, validate, visibility, writepolicy
from . import paths
from . import textedit
from . import __version__
from . import init as init_mod
from .gateway_client import BrainGatewayError
from .frontmatter import FrontmatterError, parse_file
from . import paths as paths_mod
from .paths import Config, default_config
from .registry import find_project, find_visible_project, load_registry, load_visible_registry
from . import remote, integrations_cli
from .remote_gateway import cli as remote_gateway_cli


def cmd_index(config: Config, args) -> int:
    stats = indexer.rebuild(config)
    print(f"Indexed {stats['indexed']} notes.")
    if stats["errors"]:
        print(f"{len(stats['errors'])} problem(s) while indexing:")
        for e in stats["errors"]:
            print(f"  - {e}")
    return 0


def cmd_search(config: Config, args) -> int:
    results = search.search(config, args.query, limit=args.limit)
    if getattr(args, "json", False):
        print(json.dumps({"results": [r.__dict__ for r in results]}, indent=2, ensure_ascii=False))
        return 0
    if not results:
        print("No matches.")
        return 0
    for r in results:
        print(f"{r.id}  [{r.type}/{r.status}]  {r.title}")
        print(f"    {r.path}")
        if r.snippet:
            print(f"    {r.snippet}")
    return 0



def cmd_list(config: Config, args) -> int:
    """Complete metadata listing — the deliberate counterpart to `cmd_search`.

    `brain search` ranks note TEXT and stops at a limit; it can never answer
    "list every proposed decision" correctly, because the word "proposed"
    appears in the body of nearly every decision record's own template. The
    human-readable output below always prints a completeness line, including
    when the answer IS complete, so a reader never has to infer completeness
    from the absence of a warning.
    """
    try:
        result = listing.list_notes(
            config, type=args.type, status=args.status, project=args.project,
            tag=args.tag, limit=args.limit, offset=args.offset,
        )
    except listing.ListingError as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2

    if getattr(args, "json", False):
        print(json.dumps(listing.result_to_dict(result), indent=2, ensure_ascii=False))
        return 0

    for e in result.entries:
        print(f"{e.id}  [{e.type}/{e.status}]  updated {e.updated or '(none)'}")
        print(f"    {e.title}")

    shown = f"{result.returned} of {result.total_visible} visible"
    if result.complete:
        print(f"\n{shown} — complete. Sorted by {result.sort}. Scope: {result.scope}.")
    else:
        print(f"\n{shown} — NOT THE FULL LIST. Sorted by {result.sort}. "
              f"Scope: {result.scope}.")
    # Each reason is printed on its own, because they are independent and a
    # caller fixes them differently: paginate, or repair the vault.
    if not result.page_complete:
        detail = (f"this is a page starting at offset {result.offset}, not the whole result"
                  if result.offset else "the limit cut the result")
        # One call can return at most MAX_LIMIT entries; past that, suggesting
        # `--limit <total>` would be silently clamped into another partial page.
        if result.total_visible <= listing.MAX_LIMIT:
            whole = f"--offset 0 --limit {max(result.total_visible, 1)} for the whole list"
        else:
            whole = (f"page through with --limit {listing.MAX_LIMIT} from --offset 0 "
                     f"for the whole list")
        hint = (f"re-run with --offset {result.next_offset} to continue, or {whole}"
                if result.next_offset is not None
                else f"re-run with {whole}")
        print(f"  page: {detail} — {hint}.", file=sys.stderr)
    if not result.source_complete:
        print(f"  source: completeness could not be verified; {result.unreadable} unreadable and "
              f"{result.unstructured_skipped} unstructured file(s) visible to you could "
              f"not be classified by metadata. Unknown-visibility and traversal "
              f"failures are not counted. Ask an administrator to run `brain doctor` "
              f"and verify source access before trusting a count.",
              file=sys.stderr)
    return 0


def cmd_context(config: Config, args) -> int:
    """Search + rank + concise structured context for one question.

    Returns provenance-carrying summaries (id/title/snippet, current vs
    historical), never full note bodies — a caller that needs one specific
    note's text asks for it with `brain get`. This is the shape an AI agent
    wants, and `--json` is how any agent in any language consumes it through
    a plain shell call.
    """
    if not config.db_path.exists():
        print("Search index not built yet. Run 'brain index' first.", file=sys.stderr)
        return 1

    try:
        result = context_mod.get_context(
            config, args.query, limit=args.limit,
            include_restricted=args.restricted, type=args.type, tag=args.tag,
        )
    except listing.ListingError as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(result.to_dict(), indent=2, ensure_ascii=False))
        return 0

    payload = result.to_dict()
    if not payload["notes"] and not payload["projects"] and not payload["timeline"]:
        print("No context found.")
        return 0
    for note in payload["notes"]:
        marker = "" if note.get("is_current", True) else "  [historical/superseded]"
        updated = note.get("updated") or ""
        suffix = f"  (updated {updated})" if updated else ""
        print(f"{note.get('id', '')}  {note.get('title', '')}{marker}{suffix}")
        if note.get("snippet"):
            print(f"    {note['snippet']}")
    for project in payload["projects"]:
        print(f"[project] {project.get('id', '')}  {project.get('status', '')}")
    for event in payload["timeline"]:
        print(f"[timeline] {event.get('date', '')}  {event.get('title', '')}")
    if payload["restricted_omitted"]:
        print(f"({payload['restricted_omitted']} restricted note(s) omitted — pass --restricted to include)")
    return 0


def cmd_get(config: Config, args) -> int:
    # Resolves by walking Markdown directly (visibility.read_visible_note_text,
    # built on update_mod.find_note_path), the same index-independent lookup
    # mcp_server.py's read_memory tool already uses — never the SQLite
    # index, which is a cache that can lag a write until the next `brain
    # index`. A note written this second must be gettable this second, not
    # only after a reindex. Stage 2: authorizes against config.acting_principal
    # before returning anything — a note that exists but isn't visible to
    # the caller prints the identical "not found" message, never a
    # different one that would leak its existence.
    try:
        text = visibility.read_visible_note_text(config, config.acting_principal, args.id)
    except FileNotFoundError:
        print(f"No note with id '{args.id}' found under {config.brain_root}.", file=sys.stderr)
        return 1
    # A duplicated id used to mean this command silently printed whichever
    # copy sorted first, with no hint that a second one existed and might
    # hold newer history.
    # Reads stay permissive on purpose — but never silent. Only
    # copies this caller may actually see are named, so the warning cannot
    # become a way to learn that someone else holds a record under this id.
    visible_copies = visibility.visible_note_paths(config, config.acting_principal, args.id)
    if len(visible_copies) > 1:
        print(f"WARNING: id '{args.id}' is claimed by {len(visible_copies)} files; "
              f"printed {visible_copies[0]}. The others may hold different content: "
              + ", ".join(str(p) for p in visible_copies[1:])
              + ". Run `brain doctor` (duplicate_ids) and reconcile before relying on this.",
              file=sys.stderr)
    print(text)
    return 0


def cmd_remember(config: Config, args) -> int:
    writepolicy.require_restricted_confirmation(config, config.acting_principal, args.sensitivity,
                                                 getattr(args, "confirm_restricted", False))
    rolepolicy.require_audience_allowed(config, config.acting_principal, getattr(args, "audience", None))
    writepolicy.scan_write_text(args.title, args.text or "", config=config)
    try:
        dest = capture.capture(
            config, type_=args.type, title=args.title, text=args.text or "",
            tags=args.tags, people=args.people, projects=args.projects,
            sensitivity=args.sensitivity, confidence=args.confidence, source=args.source or "",
            audience=getattr(args, "audience", None),
        )
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    if getattr(args, "json", False):
        print(json.dumps({"created_path": str(dest.relative_to(config.brain_root))}, indent=2, ensure_ascii=False))
        return 0
    print(f"Captured to {dest.relative_to(config.brain_root)}")
    print("Review 00_INBOX for triage.")
    return 0


def _parse_set_fields(pairs: list[str], json_pairs: list[str] | None = None) -> dict:
    """`--set KEY=VALUE` always stores VALUE as a string. `--set-json
    KEY=JSON` stores the decoded value, which is how a list (people, tags,
    projects...) or a non-string scalar reaches frontmatter as real YAML
    rather than Python's str(list) — the MCP bridge sends every non-string
    set_fields value this way."""
    fields = {}
    for pair in pairs:
        if "=" not in pair:
            raise ValueError(f"--set expects key=value, got '{pair}'")
        key, _, value = pair.partition("=")
        fields[key] = value
    for pair in json_pairs or []:
        if "=" not in pair:
            raise ValueError(f"--set-json expects key=json, got '{pair}'")
        key, _, raw = pair.partition("=")
        try:
            fields[key] = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError(f"--set-json value for '{key}' is not valid JSON: {exc}") from None
    return fields


def cmd_update(config: Config, args) -> int:
    """CLI surface over update_mod.update_memory() — the exact function the
    MCP update_memory tool already calls. v0.10.1: setting sensitivity to
    restricted (via --set sensitivity=restricted) requires
    --confirm-restricted, exactly like the MCP tool requires
    confirm_restricted=true — "a human typed this" is no longer treated as
    implicit confirmation, since this same command is also how the MCP
    bridge performs a write on an automated caller's behalf."""
    try:
        set_fields = _parse_set_fields(args.set or [], getattr(args, "set_json", None) or [])
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    if getattr(args, "audience", None) is not None:
        set_fields["audience"] = args.audience
    if set_fields.get("sensitivity") == "restricted":
        writepolicy.require_restricted_confirmation(config, config.acting_principal, "restricted",
                                                     getattr(args, "confirm_restricted", False))
    if "audience" in set_fields:
        rolepolicy.require_audience_allowed(config, config.acting_principal, set_fields["audience"])
    title = getattr(args, "title", None)
    writepolicy.scan_write_text(args.append_text or "", title or "",
                                *(str(v) for v in set_fields.values()), config=config)
    try:
        path = update_mod.update_memory(
            config, args.id, set_fields=set_fields or None, append_text=args.append_text, title=title,
        )
    except FileNotFoundError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    except update_mod.UpdateError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    if getattr(args, "json", False):
        print(json.dumps({"updated_path": str(path.relative_to(config.brain_root))},
                          indent=2, ensure_ascii=False))
        return 0
    print(f"Updated {path.relative_to(config.brain_root)}")
    return 0


def cmd_edit(config: Config, args) -> int:
    """CLI surface over textedit.replace_text() — the exact function the MCP
    replace_text tool calls. A dry run prints the diff and the note's current
    sha256, which a real edit must then pass back as --if-match."""
    try:
        result = textedit.replace_text(
            config, args.id, args.old, args.new, if_match=args.if_match, dry_run=args.dry_run,
            expected_count=args.expect_count, technical_correction=args.technical_correction,
            confirm_restricted=args.confirm_restricted,
        )
    except FileNotFoundError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    payload = textedit.result_payload(config, result, dry_run=args.dry_run)
    if getattr(args, "json", False):
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return 0
    print(result.diff, end="" if result.diff.endswith("\n") else "\n")
    for warning in result.warnings:
        print(f"Warning: {warning}", file=sys.stderr)
    if result.applied:
        print(f"Edited {payload['path']}  {result.before_sha256} -> {result.after_sha256}")
        if not result.index_updated:
            print("WARNING: the note is correct, but the search index could not be updated "
                  "— run `brain index`.", file=sys.stderr)
        print(f"To reverse: brain edit {result.note_id} --old <new text> --new <old text> "
              f"--if-match {result.after_sha256} (refused if it would restore an invalid link)")
    else:
        print(f"Dry run, nothing written. Current sha256 (use as --if-match): {result.before_sha256}")
    return 0


def cmd_projects(config: Config, args) -> int:
    entries = load_visible_registry(config, config.acting_principal)
    if not entries:
        print(f"No projects registered yet. See {config.registry_path.relative_to(config.brain_root)}, "
              "or run 'brain project discover'.")
        return 0
    for e in entries:
        print(f"{e.id}  [{e.status}]  {e.name}")
        print(f"    {e.path}")
    return 0


def cmd_project_show(config: Config, project_id: str, as_json: bool = False) -> int:
    e = find_visible_project(config, config.acting_principal, project_id)
    if not e:
        if as_json:
            print(json.dumps({"error": f"no registered project with id or alias '{project_id}'"}), file=sys.stderr)
        else:
            print(f"No registered project with id or alias '{project_id}'.", file=sys.stderr)
        return 1
    path_exists = projectops.project_path_exists(config, e.path)
    state = projectops.read_current_state(config, e.id)
    if as_json:
        print(json.dumps({"registry": e.__dict__, "path_exists": path_exists, "current_state": state},
                          indent=2, ensure_ascii=False, default=str))
        return 0
    print(f"id: {e.id}\nname: {e.name}\nstatus: {e.status}\npath: {e.path}\ncategory: {e.category}")
    if path_exists is None:
        print("path exists: not checked on this host (the path lives on the client; "
              "`brain integration doctor` checks it there)")
    else:
        print(f"path exists: {path_exists}")
    if state is not None:
        print(f"\nCurrent state (updated {state['updated'] or 'never'}):")
        print(state["text"] or "(empty)")
    return 0


def cmd_project_discover(config: Config, args) -> int:
    if not config.projects_roots:
        print("No projects root configured — set `projects_root:` (a path, or a "
              "list of paths) in the vault's 90_SYSTEM/config.yaml.", file=sys.stderr)
        return 1
    candidates = discover.discover(config)
    roots = ", ".join(str(r) for r in config.projects_roots)
    if not candidates:
        print("No candidate projects found (or all already registered).")
        return 0
    print(f"Found {len(candidates)} candidate(s) under {roots} (proposal only — nothing registered):\n")
    for c in candidates:
        flags = []
        if c.has_git:
            flags.append("git")
        if c.has_readme:
            flags.append("readme")
        if c.has_package_manifest:
            flags.append("manifest")
        status = "already registered" if c.already_registered else "NOT registered"
        print(f"- {c.name}  [{', '.join(flags) or 'no signals'}]  ({status})")
        print(f"    {c.path}")
    return 0


def cmd_project_sync(config: Config, project_id: str) -> int:
    e = find_visible_project(config, config.acting_principal, project_id)
    if not e:
        print(f"No registered project with id or alias '{project_id}'.", file=sys.stderr)
        return 1
    facts = projectsync.gather(e.path)
    print(json.dumps(facts.__dict__, indent=2))
    return 0


def cmd_project_create(config: Config, args) -> int:
    rolepolicy.require_audience_allowed(config, config.acting_principal, getattr(args, "audience", None))
    writepolicy.scan_write_text(args.name, args.category or "", config=config)
    try:
        dest = projectops.create_project(
            config, id=args.id, name=args.name, path=args.path, status=args.status,
            category=args.category, aliases=args.aliases,
            audience=getattr(args, "audience", None),
        )
    except projectops.ProjectWriteError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    if getattr(args, "json", False):
        print(json.dumps({"created_path": str(dest.relative_to(config.brain_root))},
                          indent=2, ensure_ascii=False))
        return 0
    print(f"Registry entry added: {args.id}")
    print(f"Created {dest.relative_to(config.brain_root)}")
    return 0


def cmd_project_update(config: Config, args) -> int:
    """Composes the new status-transition primitive (folder move + registry
    sync) with the existing update_mod.update_memory() for everything else —
    the same field/body edit `brain update` already does for any note."""
    try:
        set_fields = _parse_set_fields(args.set or [])
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    if "status" in set_fields:
        print("Error: use --status to change status (keeps the record, the "
              "status folder, and the registry entry in sync — --set status="
              "... would only touch frontmatter).", file=sys.stderr)
        return 2
    if "path" in set_fields:
        print("Error: use --path to change the project path (keeps the record "
              "and the registry entry in sync — --set path=... would only touch "
              "frontmatter).", file=sys.stderr)
        return 2

    # Resolve once — args.id may be an alias; set_project_status resolves
    # internally, but update_mod.update_memory below does an exact id match,
    # so both branches must act on the same canonical id.
    entry = find_project(config, args.id)
    if entry is not None:
        args.id = entry.id

    if set_fields.get("sensitivity") == "restricted":
        writepolicy.require_restricted_confirmation(config, config.acting_principal, "restricted",
                                                     getattr(args, "confirm_restricted", False))
    if "audience" in set_fields:
        rolepolicy.require_audience_allowed(config, config.acting_principal, set_fields["audience"])
    new_path = getattr(args, "path", None)
    new_name = getattr(args, "name", None)
    add_aliases = getattr(args, "add_alias", None) or []
    remove_aliases = getattr(args, "remove_alias", None) or []
    writepolicy.scan_write_text(args.append_text or "", new_path or "", new_name or "", *add_aliases,
                                 *(str(v) for v in set_fields.values()), config=config)

    lines = []
    status_change = None
    path_change = None
    name_change = None
    updated_path = None
    if args.status:
        try:
            r = projectops.set_project_status(config, args.id, args.status)
        except projectops.ProjectWriteError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1
        status_change = {
            "old_status": r.old_status, "new_status": r.new_status,
            "moved": r.moved, "registry_updated": r.registry_updated,
            "index_updated": r.index_updated,
            "handoff_moved": (str(r.handoff_new_path.relative_to(config.brain_root))
                               if r.handoff_new_path else None),
            "updated_path": str(r.new_path.relative_to(config.brain_root)),
        }
        lines.append(f"Status: {r.old_status} -> {r.new_status}")
        if r.moved:
            lines.append(f"Moved: {r.old_path.relative_to(config.brain_root)} "
                          f"-> {r.new_path.relative_to(config.brain_root)}")
        if r.handoff_new_path is not None:
            lines.append(f"Handoff moved with it: "
                          f"{r.handoff_old_path.relative_to(config.brain_root)} "
                          f"-> {r.handoff_new_path.relative_to(config.brain_root)}")
        lines.append(f"Registry updated: {r.registry_updated}")
        if not r.index_updated:
            # The vault is correct; only the cache is behind. Say so rather
            # than letting a later search quietly disagree with the record.
            lines.append("WARNING: the record and registry are correct, but the search "
                          "index could not be updated — run `brain index`.")

    if new_path is not None:
        try:
            r = projectops.set_project_path(config, args.id, new_path)
        except projectops.ProjectWriteError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1
        path_change = {
            "old_path": r.old_path, "new_path": r.new_path, "changed": r.changed,
            "registry_updated": r.registry_updated, "index_updated": r.index_updated,
            "updated_path": str(r.record_path.relative_to(config.brain_root)),
        }
        if r.changed:
            lines.append(f"Path: {r.old_path or '(none)'} -> {r.new_path}")
            lines.append(f"Registry updated: {r.registry_updated}")
        else:
            lines.append(f"Path: already {r.new_path} — nothing to change")
        if not r.index_updated:
            lines.append("WARNING: the record and registry are correct, but the search "
                          "index could not be updated — run `brain index`.")

    if new_name is not None or add_aliases or remove_aliases:
        try:
            r = projectops.set_project_name(config, args.id, new_name, add_aliases, remove_aliases)
        except projectops.ProjectWriteError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1
        name_change = {
            "old_name": r.old_name, "new_name": r.new_name, "added_aliases": r.added_aliases,
            "removed_aliases": r.removed_aliases, "changed": r.changed, "index_updated": r.index_updated,
            "updated_path": str(r.record_path.relative_to(config.brain_root)),
        }
        if not r.changed:
            lines.append("Name and aliases: already set — nothing to change")
        else:
            if r.old_name != r.new_name:
                lines.append(f"Name: {r.old_name} -> {r.new_name}")
            if r.added_aliases:
                lines.append(f"Aliases added: {', '.join(r.added_aliases)}")
            if r.removed_aliases:
                lines.append(f"Aliases removed: {', '.join(r.removed_aliases)}")
            lines.append("Registry updated: True")
        if not r.index_updated:
            lines.append("WARNING: the record and registry are correct, but the search "
                          "index could not be updated — run `brain index`.")

    if set_fields or args.append_text:
        try:
            path = update_mod.update_memory(
                config, args.id, set_fields=set_fields or None, append_text=args.append_text,
            )
        except (FileNotFoundError, update_mod.UpdateError) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1
        updated_path = str(path.relative_to(config.brain_root))
        lines.append(f"Updated: {path.relative_to(config.brain_root)}")
        if "category" in set_fields and entry is not None:
            # category is a registry field too (`brain state` reads it there,
            # e.g. to keep `test` records out of production counts): without
            # this the record and the registry silently disagree.
            projectops.set_registry_fields(config, args.id, category=str(set_fields["category"]),
                                           updated=dt.date.today().isoformat())
            lines.append("Registry category updated")

    if not lines:
        print("Nothing to do — pass --status, --path, --name, --add-alias, --remove-alias, --set, "
              "and/or --append-text.", file=sys.stderr)
        return 2
    if getattr(args, "json", False):
        print(json.dumps({
            "id": args.id, "status_change": status_change, "path_change": path_change,
            "name_change": name_change, "updated_path": updated_path,
        }, indent=2, ensure_ascii=False))
        return 0
    print("\n".join(lines))
    return 0


def cmd_project_close(config: Config, args) -> int:
    writepolicy.scan_write_text(args.summary or "", config=config)
    try:
        r = projectops.close_project(config, args.id, summary=args.summary or "")
    except projectops.ProjectWriteError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    if getattr(args, "json", False):
        print(json.dumps({
            "id": r.id, "old_status": r.old_status, "new_status": r.new_status,
            "moved": r.moved, "registry_updated": r.registry_updated,
            "index_updated": r.index_updated,
            "handoff_moved": (str(r.handoff_new_path.relative_to(config.brain_root))
                               if r.handoff_new_path else None),
            "updated_path": str(r.new_path.relative_to(config.brain_root)),
        }, indent=2, ensure_ascii=False))
        return 0
    print(f"Closed {args.id}: {r.old_status} -> {r.new_status}")
    if r.moved:
        print(f"Moved to {r.new_path.relative_to(config.brain_root)}")
    if r.handoff_new_path is not None:
        print(f"Handoff moved with it: {r.handoff_old_path.relative_to(config.brain_root)} "
              f"-> {r.handoff_new_path.relative_to(config.brain_root)}")
    print(f"Registry updated: {r.registry_updated}")
    if not r.index_updated:
        print("WARNING: the record and registry are correct, but the search "
              "index could not be updated — run `brain index`.")
    return 0


def cmd_project_section_update(config: Config, args) -> int:
    writepolicy.scan_for_secrets(args.content)
    try:
        path = projectops.update_section(
            config, args.id, args.section, args.mode, args.content, if_match=args.if_match,
        )
    except projectops.SectionEditError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    writepolicy.warn_unresolved_wikilinks(config, config.acting_principal, args.content)
    if getattr(args, "json", False):
        print(json.dumps({"updated_path": str(path.relative_to(config.brain_root))},
                          indent=2, ensure_ascii=False))
        return 0
    print(f"Updated section '{args.section}' in {path.relative_to(config.brain_root)}")
    return 0


def cmd_decision_create(config: Config, args) -> int:
    writepolicy.require_restricted_confirmation(config, config.acting_principal, args.sensitivity,
                                                 getattr(args, "confirm_restricted", False))
    rolepolicy.require_audience_allowed(config, config.acting_principal, getattr(args, "audience", None))
    writepolicy.scan_write_text(args.title, args.context or "", args.options or "",
                                  args.decision or "", args.reasoning or "", args.consequences or "", config=config)
    try:
        dest = decision_mod.create_decision(
            config, title=args.title, context=args.context or "", options=args.options or "",
            decision=args.decision or "", reasoning=args.reasoning or "",
            consequences=args.consequences or "", status=args.status,
            people=args.people, projects=args.projects, tags=args.tags,
            sensitivity=args.sensitivity, source=args.source or "",
            supersedes=args.supersedes or None,
            audience=getattr(args, "audience", None),
        )
    except decision_mod.DecisionError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    if getattr(args, "json", False):
        # `id` added 2026-12-13 (a caller read a missing id as None and wrote
        # [[None]]); `created_path` is unchanged for existing callers.
        print(json.dumps({"created_path": str(dest.relative_to(config.brain_root)),
                          "id": decision_mod.created_id(dest)},
                          indent=2, ensure_ascii=False))
        return 0
    print(f"Created {dest.relative_to(config.brain_root)}")
    if args.supersedes:
        print(f"Marked {args.supersedes} as superseded, linked forward.")
    return 0


# ---- principal/group administration (SAKO Brain multi-user, Stage 1) -----
#
# Deliberately NOT reachable via a server's SSH forced-command dispatcher
# under any mode — no SSH identity, including the ones Claude Code/Codex/
# the remote gateway use, can invoke these remotely. They only run where
# `brain` has direct, local filesystem access to the canonical vault,
# which for a server deployment means a local shell on the machine that
# holds it. That is this phase's whole admin-only boundary (hardening
# requirement 1) — not a flag or a role check in this code, a structural
# fact about what can reach it at all.

def cmd_principal_create(config: Config, args) -> int:
    writepolicy.scan_write_text(args.display_name, config=config)
    try:
        p = identity.create_principal(config, display_name=args.display_name,
                                       kind=args.kind, role=args.role or "",
                                       status=getattr(args, "status", "active"))
    except identity.IdentityError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    if getattr(args, "json", False):
        print(json.dumps(dataclasses.asdict(p), indent=2, ensure_ascii=False))
        return 0
    print(f"Created {p.id}  (kind={p.kind}  role={p.role or '(none)'}  status={p.status})")
    return 0


def cmd_principal_list(config: Config, args) -> int:
    principals = identity.list_principals(config)
    if getattr(args, "json", False):
        print(json.dumps([dataclasses.asdict(p) for p in principals], indent=2, ensure_ascii=False))
        return 0
    if not principals:
        print("No principals registered yet.")
        return 0
    for p in principals:
        print(f"{p.id}  [{p.status}]  kind={p.kind}  role={p.role or '(none)'}  {p.display_name}")
    return 0


def cmd_principal_set_status(config: Config, args) -> int:
    try:
        p = identity.set_principal_status(config, args.id, args.status)
    except identity.IdentityError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    print(f"{p.id} status -> {p.status}")
    return 0


def cmd_principal_set_role(config: Config, args) -> int:
    writepolicy.scan_write_text(args.role, config=config)
    try:
        p = identity.set_principal_role(config, args.id, args.role)
    except identity.IdentityError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    print(f"{p.id} role -> {p.role}")
    return 0


def cmd_principal_delete(config: Config, args) -> int:
    try:
        identity.delete_principal(config, args.id)
    except identity.IdentityError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    print(f"Deleted {args.id}.")
    return 0


def cmd_principal_break_glass(config: Config, args) -> int:
    if not args.confirm_break_glass:
        print("Error: --confirm-break-glass is required — this unconditionally restores one "
              "principal to status=active with the given role, bypassing every other check. "
              "Use only to recover from being locked out by a bad role/status change.",
              file=sys.stderr)
        return 2
    p = identity.break_glass_restore_admin(config, args.id, args.role)
    print(f"BREAK GLASS: {p.id} forced to status=active, role={p.role}. This was audited.")
    return 0


def cmd_migrate_stage2_owner_principal(config: Config, args) -> int:
    report = migrate_stage2.migrate_owner_principal(config, dry_run=not args.apply)

    if getattr(args, "json", False):
        print(json.dumps({
            "dry_run": not args.apply,
            "total_notes": report.total_notes,
            "already_migrated": report.already_migrated,
            "migrated": report.migrated,
            "migrated_paths": [str(p.relative_to(config.brain_root)) for p in report.migrated_paths],
            "parse_errors": [{"path": str(p.relative_to(config.brain_root)), "error": e}
                              for p, e in report.parse_errors],
        }, indent=2, ensure_ascii=False))
        return 1 if report.parse_errors else 0

    verb = "Would migrate" if not args.apply else "Migrated"
    print(f"{verb} {report.migrated} of {report.total_notes} notes "
          f"({report.already_migrated} already had owner_principal).")
    if report.parse_errors:
        print(f"\n{len(report.parse_errors)} note(s) could not be parsed (skipped, not migrated):")
        for p, e in report.parse_errors:
            print(f"  - {p.relative_to(config.brain_root)}: {e}")
    if not args.apply and report.migrated:
        print("\nThis was a dry run — no files were changed. Pass --apply to actually write.")
    return 1 if report.parse_errors else 0


def cmd_group_create(config: Config, args) -> int:
    writepolicy.scan_write_text(args.display_name, config=config)
    try:
        g = identity.create_group(config, display_name=args.display_name)
    except identity.IdentityError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    if getattr(args, "json", False):
        print(json.dumps(dataclasses.asdict(g), indent=2, ensure_ascii=False))
        return 0
    print(f"Created {g.id}")
    return 0


def cmd_group_list(config: Config, args) -> int:
    groups = identity.list_groups(config)
    if getattr(args, "json", False):
        print(json.dumps([dataclasses.asdict(g) for g in groups], indent=2, ensure_ascii=False))
        return 0
    if not groups:
        print("No groups registered yet.")
        return 0
    for g in groups:
        print(f"{g.id}  members={g.members}  {g.display_name}")
    return 0


def cmd_group_add_member(config: Config, args) -> int:
    try:
        g = identity.add_group_member(config, args.id, args.principal)
    except identity.IdentityError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    print(f"{g.id} members: {g.members}")
    return 0


def cmd_group_remove_member(config: Config, args) -> int:
    try:
        g = identity.remove_group_member(config, args.id, args.principal)
    except identity.IdentityError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    print(f"{g.id} members: {g.members}")
    return 0


def cmd_role_policy_set(config: Config, args) -> int:
    try:
        p = rolepolicy.set_role_policy(
            config, role=args.role, can_write_restricted=args.can_write_restricted,
            audience_allowlist=args.audience_allowlist,
        )
    except rolepolicy.RolePolicyError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    if getattr(args, "json", False):
        print(json.dumps(dataclasses.asdict(p), indent=2, ensure_ascii=False))
        return 0
    print(f"Role policy for '{args.role}': can_write_restricted={p.can_write_restricted} "
          f"audience_allowlist={p.audience_allowlist}")
    return 0


def cmd_role_policy_show(config: Config, args) -> int:
    p = rolepolicy.get_role_policy(config, args.role)
    if getattr(args, "json", False):
        print(json.dumps(dataclasses.asdict(p), indent=2, ensure_ascii=False))
        return 0
    print(f"Role policy for '{args.role}': can_write_restricted={p.can_write_restricted} "
          f"audience_allowlist={p.audience_allowlist}")
    return 0


def cmd_role_policy_list(config: Config, args) -> int:
    policies = rolepolicy.list_role_policies(config)
    if getattr(args, "json", False):
        print(json.dumps([{"role": role, **dataclasses.asdict(p)} for role, p in policies],
                          indent=2, ensure_ascii=False))
        return 0
    if not policies:
        print("No role policies set yet (every role is fully permissive by default).")
        return 0
    for role, p in policies:
        print(f"{role}  can_write_restricted={p.can_write_restricted}  "
              f"audience_allowlist={p.audience_allowlist}")
    return 0


def cmd_role_policy_delete(config: Config, args) -> int:
    try:
        rolepolicy.delete_role_policy(config, args.role)
    except rolepolicy.RolePolicyError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    print(f"Deleted role policy for '{args.role}' (reverts to the fully-permissive default)")
    return 0


def cmd_timeline(config: Config, args) -> int:
    entries = timeline.list_timeline(config)
    query = getattr(args, "query", None)
    if query:
        q = query.lower()
        entries = [e for e in entries if q in e.title.lower() or q in e.id.lower()]
    entries = entries[: args.limit]
    if getattr(args, "json", False):
        print(json.dumps({"entries": [e.__dict__ for e in entries]},
                          indent=2, ensure_ascii=False, default=str))
        return 0
    if not entries:
        print("No timeline entries yet.")
        return 0
    for entry in entries:
        marker = f"  [superseded by {entry.superseded_by or '?'}]" if entry.status == "superseded" else ""
        print(f"{entry.date}  {entry.id}  {entry.title}{marker}")
    return 0


def cmd_timeline_add(config: Config, args) -> int:
    writepolicy.require_restricted_confirmation(config, config.acting_principal, args.sensitivity,
                                                 getattr(args, "confirm_restricted", False))
    rolepolicy.require_audience_allowed(config, config.acting_principal, getattr(args, "audience", None))
    writepolicy.scan_write_text(args.title, args.what_happened or "", args.why_it_matters or "", config=config)
    try:
        path = timeline.create_event(
            config, title=args.title, valid_from=args.date,
            what_happened=args.what_happened or "", why_it_matters=args.why_it_matters or "",
            people=args.people, projects=args.projects, tags=args.tags,
            sensitivity=args.sensitivity, source=args.source or "",
            audience=getattr(args, "audience", None),
            supersedes=getattr(args, "supersedes", None) or None,
        )
    except timeline.TimelineWriteError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    if getattr(args, "json", False):
        print(json.dumps({"created_path": str(path.relative_to(config.brain_root))},
                          indent=2, ensure_ascii=False))
        return 0
    print(f"Created {path.relative_to(config.brain_root)}")
    return 0


def cmd_note_create(config: Config, args) -> int:
    writepolicy.require_restricted_confirmation(config, config.acting_principal, args.sensitivity,
                                                 getattr(args, "confirm_restricted", False))
    rolepolicy.require_audience_allowed(config, config.acting_principal, getattr(args, "audience", None))
    writepolicy.scan_write_text(args.title, args.text or "", config=config)
    try:
        path = memoryops.create_memory(
            config, type_=args.type, title=args.title, text=args.text or "",
            tags=args.tags, people=args.people, projects=args.projects,
            sensitivity=args.sensitivity, confidence=args.confidence,
            source=args.source or "", source_date=args.source_date or "",
            area=args.area, doc_path=args.doc_path or "",
            audience=getattr(args, "audience", None),
        )
    except memoryops.MemoryWriteError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    if getattr(args, "json", False):
        print(json.dumps({"created_path": str(path.relative_to(config.brain_root))}, indent=2, ensure_ascii=False))
        return 0
    print(f"Created {path.relative_to(config.brain_root)}")
    return 0


def cmd_note_file(config: Config, args) -> int:
    try:
        src, dest = memoryops.file_note(config, args.id, area=args.area)
    except (memoryops.MemoryWriteError, update_mod.UpdateError, FileNotFoundError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    rel_src, rel_dest = src.relative_to(config.brain_root), dest.relative_to(config.brain_root)
    if getattr(args, "json", False):
        print(json.dumps({"moved_from": str(rel_src), "filed_path": str(rel_dest)},
                         indent=2, ensure_ascii=False))
        return 0
    print(f"Filed {rel_src} -> {rel_dest}")
    return 0


def cmd_status(config: Config, args) -> int:
    print(f"Brain root:     {config.brain_root}")
    roots = ", ".join(str(r) for r in config.projects_roots) or "(not configured)"
    print(f"Projects roots: {roots}")
    print(f"Backup target:  {config.backup_target or '(not configured)'}")

    if not config.db_path.exists():
        print("\nIndex: not built yet. Run 'brain index'.")
    else:
        counts = indexer.count_by_type(config)
        total = sum(counts.values())
        print(f"\nIndexed notes: {total}")
        for type_name, count in counts.items():
            print(f"  {type_name}: {count}")

    print(f"\nInbox pending triage: {indexer.count_inbox_pending(config)}")

    entries = load_visible_registry(config, config.acting_principal)
    by_status: dict[str, int] = {}
    for e in entries:
        by_status[e.status or "unknown"] = by_status.get(e.status or "unknown", 0) + 1
    print(f"\nRegistered projects: {len(entries)}")
    for status_, count in sorted(by_status.items()):
        print(f"  {status_}: {count}")
    return 0


def cmd_doctor(config: Config, args) -> int:
    problems = validate.run_all(config)
    unchecked = validate.unchecked_project_path_count(config) if not _admin_refused(problems) else 0
    unchecked_note = (f"Not checked on this host: {unchecked} project path(s) that live on the client; "
                      f"`brain integration doctor` checks them there.")
    if not problems:
        print("Brain doctor: no problems found.")
        if unchecked:
            print(unchecked_note)
        return 0
    print(f"Brain doctor: {len(problems)} problem(s) found:\n")
    by_check: dict[str, list] = {}
    for p in problems:
        by_check.setdefault(p.check, []).append(p)
    for check, items in by_check.items():
        print(f"== {check} ({len(items)}) ==")
        for item in items:
            print(f"  - {item.message}")
        print()
    if unchecked:
        print(unchecked_note)
    return 1


def _admin_refused(problems) -> bool:
    # run_all answers a non-admin with this one problem and nothing else;
    # such a caller must not learn the registry size either.
    return any(p.check == "admin_required" for p in problems)


def cmd_state(config: Config, args) -> int:
    result = state_mod.get_operational_state(
        config, include_restricted=args.include_restricted,
        timeline_window_days=args.timeline_days,
    )
    if args.json:
        print(json.dumps(dataclasses.asdict(result), indent=2, ensure_ascii=False))
        return 0

    print(f"Operational state — schema v{result.schema_version}, brain {result.brain_version}")
    print(f"Generated: {result.generated_at}")
    failed = [name for name, s in result.sources.items() if not s.ok]
    if failed:
        print(f"Sources with problems: {', '.join(failed)}")

    print(f"\nProjects: {sum(result.projects.by_status.values())}")
    for status_, count in sorted(result.projects.by_status.items()):
        print(f"  {status_}: {count}")
    never = sorted(pid for pid, d in result.projects.current_state_updated.items() if d == "")
    if never:
        print(f"  Current state never written via section-update: {len(never)}")

    print(f"\nOpen decisions: {len(result.decisions.open)}")
    for d in result.decisions.open:
        print(f"  {d['id']}  {d['title']}")

    print(f"\nMemory queue pending: {result.memory_queue.pending_count}")
    print(f"Projects with handoffs: {len(result.handoffs.project_ids)}")
    if result.backlog.entries:
        print("Backlog (read before reporting what's open):")
        for b in result.backlog.entries:
            status = b.get("status", "")
            if status == "UNKNOWN":
                note = f" — UNKNOWN: {b.get('error', 'could not be checked')}"
            elif b.get("basis") == "updated_date":
                note = (f" — STALE, older than the newest handoff ({result.backlog.newest_handoff});"
                        " never reconciled" if b["stale"] else " — never reconciled")
            elif status == "NEEDS_RECONCILIATION":
                parts = list(b["changes"])
                if b.get("changes_not_shown"):
                    parts.append(f"{b['changes_not_shown']} record(s) deleted or not visible to you")
                note = (f" — NEEDS_RECONCILIATION since {b['reconciled_through']}: "
                        + ", ".join(parts))
            else:
                note = (f" — VERIFIED, reconciled {b['reconciled_through']}"
                        + (f" (records visible to {b['covers_principal']})" if b.get("covers_principal") else ""))
            print(f"  {b['id']}  updated {b['updated'] or '?'}{note}")
    print(f"Doctor problems: {result.doctor.problem_count} ({result.doctor.blocking_count} blocking)")
    print(f"Timeline (last {result.timeline_recent.window_days}d): {len(result.timeline_recent.entries)} entries")
    for e in result.timeline_recent.entries:
        if e.status == "superseded":
            print(f"  superseded: {e.id} -> {e.superseded_by or '?'}")
    if result.systemd.manager == "unavailable":
        print("Timers: not checked (no systemd user manager on this host)")
    for t in result.systemd.timers:
        print(f"  {t.unit}: {t.enabled}/{t.active}")
    return 0


def cmd_git_init(config: Config, args) -> int:
    if gitops.is_initialized(config):
        print(f"Already initialized at {config.git_dir}.")
        return 0
    gitops.init_repo(config)
    print(f"Initialized git history at {config.git_dir}")
    print(f"(working tree: {config.brain_root}, a small .git pointer file was added there)")
    print("Nothing has been committed yet — run 'brain git snapshot' when ready.")
    return 0


def cmd_git_status(config: Config, args) -> int:
    if not gitops.is_initialized(config):
        print("Git not initialized. Run 'brain git init' first.", file=sys.stderr)
        return 1
    print(gitops.status(config))
    return 0


def cmd_git_log(config: Config, args) -> int:
    if not gitops.is_initialized(config):
        print("Git not initialized. Run 'brain git init' first.", file=sys.stderr)
        return 1
    out = gitops.log(config, limit=args.limit)
    print(out if out else "No commits yet.")
    return 0


def cmd_git_snapshot(config: Config, args) -> int:
    if not gitops.is_initialized(config):
        print("Git not initialized. Run 'brain git init' first.", file=sys.stderr)
        return 1

    result = gitops.snapshot(config, message=args.message)

    if not result.committed:
        if result.reason == "blocking_doctor_problems":
            print("Snapshot REFUSED — brain doctor found blocking problems:\n")
            for p in result.blocking:
                print(f"  [{p.check}] {p.message}")
            print("\nFix these first (see 'brain doctor'), then try again.")
            return 1
        if result.reason == "nothing_to_commit":
            print("Nothing to snapshot — working tree matches the last commit.")
            if result.warnings:
                print(f"\n({len(result.warnings)} non-blocking doctor warning(s) — see 'brain doctor'.)")
            return 0

    print(f"Snapshot committed: {result.commit_hash}")
    print(f"\n{result.message}\n")
    print(result.stat.strip())
    if result.warnings:
        print(f"\n{len(result.warnings)} non-blocking doctor warning(s) — see 'brain doctor' for detail.")
    return 0


def cmd_backup_init(config: Config, args) -> int:
    settings = backup.default_settings(config)
    if not backup.credential_ready(settings):
        print(f"No backup password file at {settings.password_file}.", file=sys.stderr)
        print("Create it first (600 permissions, contents = repository password only).", file=sys.stderr)
        return 1
    initialized, detail = backup.is_initialized(settings)
    if initialized:
        print(f"Backup repository already initialized at {settings.repository()}.")
        return 0
    print(f"About to initialize an encrypted restic repository at:\n  {settings.repository()}")
    result = backup.init_repo(settings)
    backup.log_result(config, "init", result)
    if result.returncode != 0:
        print("Init FAILED:", file=sys.stderr)
        print(result.stderr.strip(), file=sys.stderr)
        return 1
    print("Repository initialized.")
    print(result.stdout.strip())
    return 0


def cmd_backup_run(config: Config, args) -> int:
    settings = backup.default_settings(config)
    if not backup.credential_ready(settings):
        print(f"No backup password file at {settings.password_file}.", file=sys.stderr)
        return 1

    problems = validate.run_all(config)
    blocking = [p for p in problems if p.check in gitops.BLOCKING_CHECKS]
    if blocking:
        print("Backup REFUSED — brain doctor found blocking problems:\n", file=sys.stderr)
        for p in blocking:
            print(f"  [{p.check}] {p.message}", file=sys.stderr)
        print("\nFix these first (see 'brain doctor'), then try again.", file=sys.stderr)
        return 1

    initialized, detail = backup.is_initialized(settings)
    if not initialized:
        print(f"Repository not initialized at {settings.repository()}. Run 'brain backup init' first.", file=sys.stderr)
        return 1

    print(f"Backing up {', '.join(backup.backup_paths(config))}")
    print(f"  -> {settings.repository()}")
    result = backup.run_backup(config, settings)
    backup.log_result(config, "run", result)
    if result.returncode != 0:
        print("Backup FAILED:", file=sys.stderr)
        print(result.stderr.strip(), file=sys.stderr)
        return 1
    print(result.stdout.strip())

    print("\nVerifying repository integrity (metadata check)...")
    check_result = backup.check_repo(settings, read_data=False)
    backup.log_result(config, "check", check_result)
    if check_result.returncode != 0:
        print("Integrity check FAILED after backup:", file=sys.stderr)
        print(check_result.stderr.strip(), file=sys.stderr)
        return 1
    print("Repository integrity OK.")
    return 0


def cmd_backup_check(config: Config, args) -> int:
    settings = backup.default_settings(config)
    if not backup.credential_ready(settings):
        print(f"No backup password file at {settings.password_file}.", file=sys.stderr)
        return 1
    result = backup.check_repo(settings, read_data=args.read_data)
    backup.log_result(config, "check", result)
    print(result.stdout.strip())
    if result.returncode != 0:
        print(result.stderr.strip(), file=sys.stderr)
        return 1
    return 0


def cmd_backup_snapshots(config: Config, args) -> int:
    settings = backup.default_settings(config)
    if not backup.credential_ready(settings):
        print(f"No backup password file at {settings.password_file}.", file=sys.stderr)
        return 1
    try:
        snaps = backup.list_snapshots(settings)
    except backup.BackupError as exc:
        print(f"Could not list snapshots: {exc}", file=sys.stderr)
        return 1
    if not snaps:
        print("No snapshots yet.")
        return 0
    for s in snaps:
        print(f"{s.short_id}  {s.time[:19]}  tags={','.join(s.tags) or '-'}")
        for p in s.paths:
            print(f"    {p}")
    return 0


def cmd_backup_restore(config: Config, args) -> int:
    settings = backup.default_settings(config)
    if not backup.credential_ready(settings):
        print(f"No backup password file at {settings.password_file}.", file=sys.stderr)
        return 1
    target = Path(args.target)
    if target == config.brain_root or str(target).startswith(str(config.brain_root)):
        print("Refusing to restore over the live Brain — pass a separate --target directory "
              f"(e.g. /tmp/{paths.APP_DIRNAME}-restore-test/) and copy files back manually after inspecting them.",
              file=sys.stderr)
        return 1
    try:
        result = backup.restore_snapshot(settings, args.snapshot_id, target, include=args.include)
    except backup.BackupError as exc:
        print(f"Restore refused: {exc}", file=sys.stderr)
        return 1
    backup.log_result(config, "restore", result)
    print(result.stdout.strip())
    if result.returncode != 0:
        print(result.stderr.strip(), file=sys.stderr)
        return 1
    print(f"\nRestored into {target} — inspect it there before touching the live Brain.")
    return 0


def cmd_backup_retention(config: Config, args) -> int:
    settings = backup.default_settings(config)
    if not backup.credential_ready(settings):
        print(f"No backup password file at {settings.password_file}.", file=sys.stderr)
        return 1
    policy = backup.RETENTION_POLICY
    print(f"Applying retention: keep-daily={policy['daily']} keep-weekly={policy['weekly']} "
          f"keep-monthly={policy['monthly']}" + (" (dry run)" if args.dry_run else ""))
    result = backup.forget_and_prune(settings, dry_run=args.dry_run)
    backup.log_result(config, "retention", result)
    print(result.stdout.strip())
    if result.returncode != 0:
        print(result.stderr.strip(), file=sys.stderr)
        return 1
    return 0


def cmd_backup_last(config: Config, args) -> int:
    settings = backup.default_settings(config)
    if not backup.credential_ready(settings):
        print(f"No backup password file at {settings.password_file}.", file=sys.stderr)
        return 1
    try:
        snap = backup.latest_snapshot(settings)
    except backup.BackupError as exc:
        print(f"Could not reach the backup repository: {exc}", file=sys.stderr)
        return 1
    if not snap:
        print("No snapshots yet.")
        return 0
    print(f"Latest snapshot: {snap.short_id}")
    print(f"Time:            {snap.time[:19]}")
    print(f"Tags:            {','.join(snap.tags) or '-'}")
    print("Paths:")
    for p in snap.paths:
        print(f"  {p}")
    return 0


def cmd_backup_status(config: Config, args) -> int:
    settings = backup.default_settings(config)
    print(f"Repository:      {settings.repository()}")
    print(f"Credential file: {settings.password_file}  "
          f"({'present' if backup.credential_ready(settings) else 'MISSING'})")

    if backup.credential_ready(settings):
        try:
            reachable, detail = backup.is_initialized(settings)
        except Exception as exc:  # network/tooling issues shouldn't crash status
            reachable, detail = False, str(exc)
        print(f"Reachable:       {reachable} ({detail})")
        if reachable:
            try:
                snap = backup.latest_snapshot(settings)
            except backup.BackupError as exc:
                snap = None
                print(f"Latest snapshot: could not list ({exc})")
            if snap:
                print(f"Latest snapshot: {snap.short_id}  ({snap.time[:19]})")

    policy = backup.RETENTION_POLICY
    print(f"\nRetention policy: keep-daily={policy['daily']} keep-weekly={policy['weekly']} "
          f"keep-monthly={policy['monthly']}")

    print("\nScheduled timers (systemd --user):")
    for unit in systemdstatus.TIMER_UNITS:
        st = systemdstatus.timer_status(unit)
        print(f"  {st.unit}: enabled={st.enabled} active={st.active}")

    return 0


def cmd_backup_schedule(config: Config, args) -> int:
    policy = backup.RETENTION_POLICY
    print("Configured schedule (see 90_SYSTEM/systemd/):")
    print(f"  {systemdstatus.BACKUP_TIMER}:      daily backup, Persistent=true")
    print(f"  {systemdstatus.MAINTENANCE_TIMER}: weekly retention (forget/prune) + repository check, Persistent=true")
    print(f"\nRetention policy: keep-daily={policy['daily']} keep-weekly={policy['weekly']} "
          f"keep-monthly={policy['monthly']}")
    print("\nLive systemd --user state:")
    print(systemdstatus.list_timers_raw())
    return 0


def cmd_init(args) -> int:
    """First run. Takes no Config: the vault does not exist yet."""
    from . import init as init_mod

    if args.demo:
        result = init_mod.initialise_demo(args.path)
    else:
        result = init_mod.initialise(
            args.path, with_git=args.git, force=args.force)

    if result.already_initialised and not result.created:
        print(f"Already initialised: {result.vault}")
    else:
        print(f"{'Completed' if result.already_initialised else 'Initialised'} "
              f"vault: {result.vault}\n")
        for item in result.created:
            print(f"  created  {item}")
    for item in result.skipped:
        print(f"  kept     {item}")
    for item in result.locations:
        print(f"  uses     {item}")

    config = default_config(result.vault)
    problems = validate.run_all(config)
    print()
    if problems:
        print(f"brain doctor found {len(problems)} problem(s) in the new vault:")
        for p in problems:
            print(f"  {p}")
        return 1
    print("brain doctor: no problems found.")

    if args.demo:
        print(f"\nNext: `brain --vault {result.vault} index`, then "
              f"`brain --vault {result.vault} search observatory`.")
    else:
        print("\nNext: `brain remember --type fact --title \"...\"` to capture "
              "something, then `brain index`.")
    return 0


def cmd_agents_doc(config: Config, args) -> int:
    from . import agentsdoc

    rendered = agentsdoc.render(config)
    if not args.write:
        print(rendered, end="")
        return 0

    dest = agentsdoc.output_path(config)
    if dest.exists() and not args.force:
        print(f"{dest} already exists — pass --force to overwrite.", file=sys.stderr)
        return 1
    dest.write_text(rendered, encoding="utf-8")
    print(f"Wrote {dest}")
    return 0


def cmd_integrity(config: Config, args) -> int:
    report = integrity.run(config, check_backup=not args.skip_backup_check)

    print(f"Generated: {report.generated_at}")
    print(f"\nTotal notes: {report.total_notes}")
    for t, c in sorted(report.note_count_by_type.items()):
        print(f"  {t}: {c}")

    print(f"\nManifest: {len(report.manifest)} file(s) hashed (sha256)")
    print(f"Doctor problems: {len(report.problems)}  "
          f"(duplicate_ids={report.duplicate_ids}, broken_links={report.broken_links}, "
          f"registry_errors={report.registry_errors})")

    print(f"\nGit history: {'initialized' if report.git_initialized else 'NOT initialized'}")
    print(f"Last git snapshot: {report.last_git_snapshot or 'never'}")

    if report.backup_checked:
        if report.backup_repo_reachable is None:
            print(f"\nBackup repository: could not check ({report.backup_repo_detail})")
        elif report.backup_repo_reachable:
            print(f"\nBackup repository: reachable ({report.backup_repo_detail})")
            print(f"Last successful backup: {report.last_backup_date or 'no snapshots yet'}")
        else:
            print(f"\nBackup repository: NOT reachable/initialized ({report.backup_repo_detail})")
    else:
        print("\nBackup repository: skipped (--skip-backup-check)")

    if args.save:
        path = integrity.save_manifest(config, report)
        print(f"\nManifest saved to {path.relative_to(config.brain_root)}")

    return 1 if report.problems else 0


def _emit_entry(entry) -> None:
    print(json.dumps(dataclasses.asdict(entry), indent=2, ensure_ascii=False))


def cmd_memory_add(config: Config, args) -> int:
    writepolicy.require_restricted_confirmation(config, config.acting_principal, args.sensitivity,
                                                 args.confirm_restricted)
    rolepolicy.require_audience_allowed(config, config.acting_principal, args.audience)
    writepolicy.scan_write_text(args.fact, args.reason or "", config=config)
    try:
        entry = memoryqueue.add(
            config, candidate_fact=args.fact, entities=args.entities,
            source=args.source or "", source_date=args.source_date or "",
            proposed_destination=args.destination or "", proposed_type=args.type,
            sensitivity=args.sensitivity, confidence=args.confidence, reason=args.reason or "",
            audience=args.audience,
        )
    except memoryqueue.MemoryQueueError as exc:
        print(f"Refused: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps({"queued_id": entry.id, "status": entry.status}, indent=2))
        return 0
    print(f"Queued as {entry.id} (status: pending). Review with 'brain memory pending'.")
    return 0


def _without_restricted(entries: list, include_restricted: bool) -> tuple[list, int]:
    shown = [e for e in entries if include_restricted or e.sensitivity != "restricted"]
    return shown, len(entries) - len(shown)


def cmd_memory_pending(config: Config, args) -> int:
    entries, omitted = _without_restricted(memoryqueue.list_pending(config), args.include_restricted)
    if args.json:
        print(json.dumps({"entries": [dataclasses.asdict(e) for e in entries],
                          "restricted_omitted": omitted}, indent=2, ensure_ascii=False))
        return 0
    if not entries:
        print("No pending memory items.")
    for e in entries:
        print(f"{e.id}  [{e.sensitivity}/{e.confidence}]  {e.candidate_fact[:80]}")
    if omitted:
        print(f"({omitted} restricted item(s) not shown; pass --include-restricted)")
    return 0


def cmd_memory_review(config: Config, args) -> int:
    entries, omitted = _without_restricted(memoryqueue.list_all(config), args.include_restricted)
    if args.json:
        print(json.dumps({"entries": [dataclasses.asdict(e) for e in entries],
                          "restricted_omitted": omitted}, indent=2, ensure_ascii=False))
        return 0
    if not entries:
        print("Pending memory queue is empty.")
    for e in entries:
        print(f"id:                    {e.id}")
        print(f"status:                {e.status}")
        print(f"owner_principal:       {e.owner_principal}")
        print(f"audience:              {', '.join(e.audience) or '-'}")
        print(f"candidate_fact:        {e.candidate_fact}")
        print(f"entities:              {', '.join(e.entities) or '-'}")
        print(f"source:                {e.source or '-'}")
        print(f"source_date:           {e.source_date or '-'}")
        print(f"proposed_destination:  {e.proposed_destination or '-'}")
        print(f"proposed_type:         {e.proposed_type}")
        print(f"sensitivity:           {e.sensitivity}")
        print(f"confidence:            {e.confidence}")
        print(f"reason:                {e.reason or '-'}")
        if e.status != "pending":
            print(f"resolved_at:           {e.resolved_at}")
            print(f"written_to:            {e.written_to or '-'}")
        print()
    if omitted:
        print(f"({omitted} restricted item(s) not shown; pass --include-restricted)")
    return 0


def cmd_memory_accept(config: Config, args) -> int:
    writepolicy.scan_write_text(args.title or "", config=config)
    try:
        entry = memoryqueue.accept(config, args.id, title=args.title,
                                   confirm_restricted=args.confirm_restricted)
    except memoryqueue.MemoryQueueError as exc:
        print(f"Could not accept: {exc}", file=sys.stderr)
        return 1
    if args.json:
        _emit_entry(entry)
        return 0
    print(f"Accepted {entry.id} -> wrote {entry.written_to}")
    return 0


def cmd_memory_reject(config: Config, args) -> int:
    writepolicy.scan_write_text(args.note or "", config=config)
    try:
        entry = memoryqueue.reject(config, args.id, note=args.note or "")
    except memoryqueue.MemoryQueueError as exc:
        print(f"Could not reject: {exc}", file=sys.stderr)
        return 1
    if args.json:
        _emit_entry(entry)
        return 0
    print(f"Rejected {entry.id}.")
    return 0


def cmd_backlog_reconcile(config: Config, args) -> int:
    from . import backlog
    reviewed = None if args.reviewed is None else [r for r in args.reviewed.split(",") if r.strip()]
    try:
        if args.dry_run:
            preview = backlog.pending(config, args.id)
            if args.json:
                print(json.dumps(preview, indent=2, ensure_ascii=False))
            else:
                print(f"{args.id}: {preview['status']}" + (" (never reconciled)" if preview["first"] else ""))
                for change in preview["changes"]:
                    print(f"  {change}")
                if preview.get("changes_not_shown"):
                    print(f"  and {preview['changes_not_shown']} record(s) deleted or not visible to you")
                if preview.get("inputs_digest"):
                    print(f"inputs_digest {preview['inputs_digest']}")
            return 0
        result = backlog.reconcile(config, args.id, reviewed=reviewed,
                                   expected_digest=args.inputs_digest or None)
    except (FileNotFoundError, update_mod.UpdateError, backlog.BacklogError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    result["path"] = str(Path(result["path"]).relative_to(config.brain_root))
    if args.json:
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return 0
    counts = ", ".join(f"{k} {v}" for k, v in result["inputs"].items())
    print(f"Reconciled {result['path']} through {result['reconciled_through']} ({counts})")
    if result["first"]:
        print("First reconciliation: from now on the backlog is compared with these inputs.")
    elif result["changes"] or result.get("changes_not_shown"):
        print("Taken in since the previous reconciliation:")
        for change in result["changes"]:
            print(f"  {change}")
        if result.get("changes_not_shown"):
            print(f"  and {result['changes_not_shown']} record(s) since deleted or no longer visible to you")
    else:
        print("Nothing had changed since the previous reconciliation.")
    return 0


def cmd_handoff_write(config: Config, args) -> int:
    payload = json.load(sys.stdin)
    sections = handoff.HandoffSections(
        attempted=payload.get("attempted", ""),
        changed=payload.get("changed", ""),
        working_state=payload.get("working_state", ""),
        unresolved=payload.get("unresolved", ""),
        next_action=payload.get("next_action", ""),
        files_changed=payload.get("files_changed", []),
        decisions=payload.get("decisions", []),
    )
    rolepolicy.require_audience_allowed(config, config.acting_principal, payload.get("audience"))
    writepolicy.scan_write_text(sections.attempted, sections.changed, sections.working_state,
                                  sections.unresolved, sections.next_action,
                                  *sections.files_changed, *sections.decisions, config=config)
    try:
        path = handoff.write(config, args.project, sections, source=payload.get("source", "cli"),
                              audience=payload.get("audience"))
    except handoff.HandoffError as exc:
        print(f"Could not write handoff: {exc}", file=sys.stderr)
        return 1
    print(f"Handoff written: {path.relative_to(config.brain_root)}")
    return 0


def cmd_handoff_show(config: Config, args) -> int:
    latest = handoff.read_latest(config, args.project)
    if latest is None:
        print(f"No handoff exists yet for '{args.project}'.")
        return 0
    print(latest)
    return 0


def cmd_handoff_list(config: Config, args) -> int:
    ids = handoff.list_projects_with_handoffs(config)
    if not ids:
        print("No project has a handoff yet.")
        return 0
    for pid in ids:
        print(pid)
    return 0


def _warn_if_index_stale(config: Config) -> None:
    """`brain ask` relies on the FTS5 index — warn (don't block) if a
    Markdown file is newer than the index, since that's a real, easy-to-hit
    failure mode ("Brain index stale" per the Phase 5C spec)."""
    if not config.db_path.exists():
        print("Note: no search index found yet — run 'brain index' first for useful results.", file=sys.stderr)
        return
    db_mtime = config.db_path.stat().st_mtime
    newest_md = 0.0
    for path in frontmatter_iter_safe(config):
        try:
            newest_md = max(newest_md, path.stat().st_mtime)
        except OSError:
            continue
    if newest_md > db_mtime:
        print("Note: the Brain search index looks stale (a note changed after the last 'brain index'). "
              "Results may miss recent edits — consider running 'brain index'.", file=sys.stderr)


def _describe_parser(parser: argparse.ArgumentParser, prefix: str = "", own_help: str = "") -> list[dict]:
    """Walk an argparse tree and list every leaf subcommand with its own
    help text — derived from build_parser() itself, never a hand-kept
    second list, so this can never silently drift from what the CLI
    actually accepts. Read-vs-write is deliberately NOT predicted here:
    that split is enforced by the server-side dispatcher per connected
    identity (see the `brain` client wrapper's own comment on this), and
    guessing it a third time client-side is exactly the kind of copy this
    command exists to avoid. A command a caller isn't allowed to run still
    gets a clear refusal naming the reason — this just answers "what
    exists", not "what am I allowed to do."
    """
    entries: list[dict] = []
    sub_action = next(
        (a for a in parser._actions if isinstance(a, argparse._SubParsersAction)), None
    )
    if not sub_action:
        return entries
    # An optional subparsers group (required=False, e.g. `timeline`: bare
    # `brain timeline` lists, `brain timeline add` writes) means the parent
    # command itself, with no further subcommand, is ALSO a real, separately
    # invocable leaf — list it explicitly (using the help text the PARENT
    # gave this command when it added it, passed down as `own_help`), or a
    # client relying on this self-description would never learn it exists.
    if not sub_action.required and prefix:
        entries.append({"command": prefix.strip(), "help": own_help})
    help_text = sub_action._choices_actions
    help_by_name = {a.dest: a.help for a in help_text}
    for name, subparser in sub_action.choices.items():
        full_name = f"{prefix}{name}"
        child_help = help_by_name.get(name) or ""
        nested = _describe_parser(subparser, prefix=f"{full_name} ", own_help=child_help)
        if nested:
            entries.extend(nested)
        else:
            entries.append({"command": full_name, "help": child_help})
    return entries


def cmd_capabilities(config: Config, args) -> int:
    """Self-description for any client (Claude Code, Codex, a phone quick-
    capture flow, a future example-service-side agent) so it can discover what this
    Brain can do without prior knowledge of its deployment, version, or
    command surface — the point being usability without knowing
    infrastructure. Read-only, no network calls, no secrets."""
    from . import mcp_server

    payload = {
        "brain_version": __version__,
        "schema_version": 1,
        "interfaces": {
            "cli": {
                "available": True,
                "invocation": "brain <command> [args]",
                "commands": _describe_parser(build_parser()),
            },
            "mcp": {
                "available": True,
                "transport": "stdio",
                "run": "python3 -m brain.mcp_server",
                "protocol_version": mcp_server.PROTOCOL_VERSION,
                "tools": [
                    {"name": name, "description": (fn.__doc__ or name).strip().splitlines()[0], "input_schema": schema}
                    for name, (fn, schema) in mcp_server.TOOLS.items()
                ],
            },
        },
        "notes": [
            "Write permission is enforced by the connected identity, not predicted here — "
            "a refused command names the exact reason.",
            "This vault may be local or reached via a transparent client-side proxy; "
            "either way, this output describes the Brain actually being talked to.",
        ],
    }
    print(json.dumps(payload, indent=2, ensure_ascii=False))
    return 0


def frontmatter_iter_safe(config: Config):
    from . import frontmatter as frontmatter_mod
    return frontmatter_mod.iter_markdown_files(config.brain_root, config.content_dirs)


def cmd_ask(config: Config, args) -> int:
    _warn_if_index_stale(config)

    try:
        result = assistant.ask(
            args.question, model=args.model, limit=args.limit,
            include_restricted=args.restricted, brain_root=config.brain_root,
        )
    except assistant.ModelNotFoundError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    except assistant.OllamaError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    except BrainGatewayError as exc:
        print(f"Error talking to the Brain gateway: {exc}", file=sys.stderr)
        return 1

    if args.show_context:
        print("--- Retrieved context ---")
        for n in result.sources:
            currency = "current" if n.get("is_current") else "historical"
            print(f"  [{currency}] {n['id']}: {n['title']}")
        if result.context.get("projects"):
            print("  Projects:", ", ".join(p["id"] for p in result.context["projects"]))
        if result.context.get("timeline"):
            print("  Timeline:", ", ".join(t["id"] for t in result.context["timeline"]))
        print()

    print(result.answer)

    if not result.no_context:
        print()
        print(assistant.format_sources(result.sources))

    if result.restricted_used:
        print()
        print("(Restricted Brain context was included in this answer.)")

    if result.queued_memory:
        print()
        print(f"Queued pending-memory candidate: {result.queued_memory.get('queued_id')} "
              f"(review with 'brain memory review')")

    return 0


def cmd_chat(config: Config, args) -> int:
    assistant.run_chat(model=args.model, include_restricted=args.restricted, brain_root=config.brain_root)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="brain", description=f"{paths.APP_NAME} CLI")
    parser.add_argument(
        "--version", action="version", version=f"%(prog)s {__version__}",
        help="Print the version and exit.",
    )
    parser.add_argument(
        "--vault", metavar="PATH", default=None,
        help="Vault to operate on. Overrides BRAIN_ROOT, an enclosing vault, "
             "and the per-user default. Must come before the subcommand.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("index", help="Rebuild the SQLite FTS5 search index from Markdown")

    p_search = sub.add_parser(
        "search",
        help="Ranked FULL-TEXT search over note text, capped by --limit. Not a metadata "
             "filter and not a complete listing — 'status: proposed' here matches the WORDS, "
             "so it returns decided records too and misses proposed ones that never say it. "
             "Use `brain list --type decision --status proposed` for that.",
    )
    p_search.add_argument("query")
    p_search.add_argument("--limit", type=int, default=20)
    p_search.add_argument("--json", action="store_true", help="Emit JSON on stdout")

    p_list = sub.add_parser(
        "list",
        help="Complete listing by METADATA (type/status/project/tag), deterministically "
             "sorted, with a visible-match count and an explicit completeness flag. The "
             "right tool for 'every open decision' — never `search`.",
    )
    p_list.add_argument("--type", help="note type, e.g. decision | project | document")
    p_list.add_argument("--status", help="frontmatter status, validated against this vault's vocabulary")
    p_list.add_argument("--project", help="only notes whose `projects:` list contains this project id")
    p_list.add_argument("--tag", help="only notes whose `tags:` list contains this tag")
    p_list.add_argument("--limit", type=int, default=listing.DEFAULT_LIMIT,
                        help=f"max entries per page (default {listing.DEFAULT_LIMIT}, "
                             f"max {listing.MAX_LIMIT}); the result still reports the full count")
    p_list.add_argument("--offset", type=int, default=0, help="skip this many entries (pagination)")
    p_list.add_argument("--json", action="store_true", help="Emit JSON on stdout")

    p_context = sub.add_parser(
        "context",
        help="Ranked, provenance-carrying context for a question (use --json for agents)",
    )
    p_context.add_argument("query")
    p_context.add_argument("--limit", type=int, default=10)
    p_context.add_argument("--json", action="store_true", help="Emit JSON on stdout")
    p_context.add_argument("--type", help="only notes of this type, as in `brain list --type`; "
                                          "projects/timeline are kept only for type project/event")
    p_context.add_argument("--tag", help="only notes whose `tags:` list contains this tag, as in "
                                         "`brain list --tag`; leaves projects/timeline empty")
    p_context.add_argument("--restricted", action="store_true",
                           help="Include sensitivity: restricted notes (excluded by default)")

    p_get = sub.add_parser("get", help="Print a note by id")
    p_get.add_argument("id")

    p_remember = sub.add_parser("remember", help="Raw capture into 00_INBOX (deterministic; the /remember skill decides dedupe/placement)")
    # No `choices=`: the parser is built before a vault is resolved, so it
    # cannot know a vault's configured note types (OSS-2/C4). Validated against
    # config.vocabulary in capture.capture(), which reports the real list.
    p_remember.add_argument("--type", required=True,
                            metavar="TYPE", help=f"note type (default vocabulary: {', '.join(sorted(capture.ALLOWED_TYPES))})")
    p_remember.add_argument("--title", required=True)
    p_remember.add_argument("--text", default="")
    p_remember.add_argument("--tags", nargs="*", default=[])
    p_remember.add_argument("--people", nargs="*", default=[])
    p_remember.add_argument("--projects", nargs="*", default=[])
    p_remember.add_argument("--sensitivity", default="normal", choices=["normal", "private", "restricted"])
    p_remember.add_argument("--confirm-restricted", action="store_true", dest="confirm_restricted",
                            help="Required when --sensitivity restricted — a deliberate, explicit "
                                 "acknowledgement so a restricted write can never happen as an "
                                 "unnoticed side effect. Never set this on a caller's behalf.")
    p_remember.add_argument("--confidence", default="fact", choices=["fact", "assumption", "opinion"])
    p_remember.add_argument("--source", default="")
    p_remember.add_argument("--audience", nargs="*", default=None,
                             help="Explicit sharing, e.g. 'group:household' or 'principal:ania' "
                                  "(Stage 2) — omit for private (default: owner only)")
    p_remember.add_argument("--json", action="store_true", help="Emit JSON on stdout")

    p_edit = sub.add_parser(
        "edit", help="Replace exact text in one note's body (dry run first; --if-match required to write)")
    p_edit.add_argument("id")
    p_edit.add_argument("--old", required=True, help="Exact text to replace; must occur --expect-count times")
    p_edit.add_argument("--new", required=True, help="Replacement text (may be empty)")
    p_edit.add_argument("--if-match", default=None, dest="if_match",
                        help="sha256 of the note as last read — required unless --dry-run")
    p_edit.add_argument("--dry-run", action="store_true", dest="dry_run",
                        help="Show the diff and the current sha256; write nothing")
    p_edit.add_argument("--expect-count", type=int, default=1, dest="expect_count",
                        help="How many times --old must occur (default 1); every occurrence is replaced")
    p_edit.add_argument("--technical-correction", default=None, dest="technical_correction",
                        metavar="REASON_CODE",
                        help="Host-local only (refused over SSH and MCP). A correction that adds or "
                             "removes code formatting (backticks) and nothing else; required to touch "
                             "history (handoff, timeline event, Archive section). Keeps the note's "
                             "`updated` date")
    p_edit.add_argument("--confirm-restricted", action="store_true", dest="confirm_restricted",
                        help="Required to edit a record whose sensitivity is restricted. Never set "
                             "this on a caller's behalf.")
    p_edit.add_argument("--json", action="store_true", help="Emit JSON on stdout")

    p_update = sub.add_parser("update", help="Update fields and/or append text on an existing note by id")
    p_update.add_argument("id")
    # action="extend": every --set occurrence accumulates. The plain default
    # ("store") silently kept only the LAST --set, dropping the rest — a
    # multi-field MCP update_memory call lost all but one field.
    p_update.add_argument("--set", nargs="*", action="extend", default=[], metavar="KEY=VALUE",
                          help="Frontmatter field to set as a string, repeatable (id/created are never mutated)")
    p_update.add_argument("--set-json", nargs="*", action="extend", default=[], metavar="KEY=JSON",
                          dest="set_json",
                          help="Frontmatter field to set from a JSON value (e.g. a list), repeatable")
    p_update.add_argument("--title", default=None,
                          help="New title — rewrites the note's heading, which is where titles live. "
                               "For a project use `brain project update --name`")
    p_update.add_argument("--append-text", default=None, help="Text appended as a new dated '## Update' section")
    p_update.add_argument("--confirm-restricted", action="store_true", dest="confirm_restricted",
                          help="Required when --set sensitivity=restricted. Never set this on a "
                               "caller's behalf.")
    p_update.add_argument("--audience", nargs="*", default=None,
                          help="Change sharing (Stage 2), e.g. 'group:household' or 'principal:ania' "
                               "— pass with no values for private. Only the record's current owner "
                               "may change this. Use this, never --set audience=..., which would "
                               "write a literal string instead of a list.")
    p_update.add_argument("--json", action="store_true", help="Emit JSON on stdout")

    sub.add_parser("projects", help="List registered projects")

    p_project = sub.add_parser("project", help="Show / discover / sync / create / update / close projects")
    project_sub = p_project.add_subparsers(dest="project_command", required=True)

    p_project_show = project_sub.add_parser("show", help="Show one registered project")
    p_project_show.add_argument("id")
    p_project_show.add_argument("--json", action="store_true", help="Emit JSON on stdout")

    project_sub.add_parser("discover", help="Propose unregistered candidates under the configured projects root(s)")

    p_project_sync = project_sub.add_parser("sync", help="Gather live git/filesystem facts for a registered project")
    p_project_sync.add_argument("id")

    p_project_create = project_sub.add_parser(
        "create", help="Register a project and create its record (never copies project source into the vault)")
    p_project_create.add_argument("--id", required=True, help="Stable slug, e.g. project-widget")
    p_project_create.add_argument("--name", required=True)
    p_project_create.add_argument("--path", required=True, help="The project's real working directory (reference only)")
    p_project_create.add_argument("--status", default="active",
                                  help="Registry/frontmatter status (default vocabulary: "
                                       f"{', '.join(paths_mod.DEFAULT_STATUS_BY_TYPE['project'])})")
    p_project_create.add_argument("--category", default=None)
    p_project_create.add_argument("--aliases", nargs="*", default=[])
    p_project_create.add_argument("--audience", nargs="*", default=None,
                                   help="Explicit sharing, e.g. 'group:household' or 'principal:ania' "
                                        "(Stage 2) — omit for private (default: owner only)")
    p_project_create.add_argument("--json", action="store_true", help="Emit JSON on stdout")

    p_project_update = project_sub.add_parser(
        "update", help="Change status (moves + registry-syncs) and/or set fields / append text")
    p_project_update.add_argument("id")
    p_project_update.add_argument("--status", default=None,
                                  help="New status — moves the record between status folders and "
                                       "updates the registry entry in the same call")
    p_project_update.add_argument("--path", default=None,
                                  help="New absolute working-directory path — updates the record "
                                       "and the registry entry in the same call")
    p_project_update.add_argument("--name", default=None,
                                  help="New display name — updates the record's title and the "
                                       "registry entry in the same call. The id does not change")
    p_project_update.add_argument("--add-alias", nargs="+", action="extend", default=[], metavar="ALIAS",
                                  help="Alias to add to the record and the registry entry, repeatable")
    p_project_update.add_argument("--remove-alias", nargs="+", action="extend", default=[], metavar="ALIAS",
                                  help="Alias to remove from the record and the registry entry, repeatable")
    p_project_update.add_argument("--set", nargs="*", action="extend", default=[], metavar="KEY=VALUE",
                                  help="Other frontmatter field to set, repeatable (not 'status' or "
                                       "'path' — use --status / --path)")
    p_project_update.add_argument("--append-text", default=None,
                                  help="Text appended as a new dated '## Update' section")
    p_project_update.add_argument("--confirm-restricted", action="store_true", dest="confirm_restricted",
                                  help="Required when --set sensitivity=restricted. Never set this on "
                                       "a caller's behalf.")
    p_project_update.add_argument("--json", action="store_true", help="Emit JSON on stdout")

    p_project_close = project_sub.add_parser(
        "close", help="Archive a project (status -> archived, moved + registry-synced)")
    p_project_close.add_argument("id")
    p_project_close.add_argument("--summary", default=None,
                                 help="Closing summary appended to the record (not invented — pass your own text)")
    p_project_close.add_argument("--json", action="store_true", help="Emit JSON on stdout")

    p_project_section = project_sub.add_parser(
        "section-update",
        help="Replace or append one allowlisted body section (extracted from /project-sync's own edit)")
    p_project_section.add_argument("id")
    p_project_section.add_argument("--section", required=True,
                                   help=f"one of: {', '.join(projectops.PROJECT_SECTION_ALLOWLIST)}")
    p_project_section.add_argument("--mode", required=True, choices=["replace", "append"])
    p_project_section.add_argument("--content", required=True)
    p_project_section.add_argument("--if-match", default=None, dest="if_match",
                                   help="sha256 of the section's content as last read — optimistic-concurrency "
                                        "guard, refuses the write if the section changed since. Optional.")
    p_project_section.add_argument("--json", action="store_true", help="Emit JSON on stdout")

    p_decision = sub.add_parser("decision", help="Create a decision record — create / (supersede via --supersedes)")
    decision_sub = p_decision.add_subparsers(dest="decision_command", required=True)
    p_decision_create = decision_sub.add_parser(
        "create", help="Create 40_DECISIONS/decision-<date>-<slug>.md from the decision template")
    p_decision_create.add_argument("--title", required=True)
    p_decision_create.add_argument("--context", default="")
    p_decision_create.add_argument("--options", default="", help="'Options considered' section body")
    p_decision_create.add_argument("--decision", default="", help="'Decision' section body")
    p_decision_create.add_argument("--reasoning", default="")
    p_decision_create.add_argument("--consequences", default="")
    p_decision_create.add_argument("--status", default="proposed",
                                   help="default vocabulary: "
                                        f"{', '.join(paths_mod.DEFAULT_STATUS_BY_TYPE['decision'])}")
    p_decision_create.add_argument("--people", nargs="*", default=[])
    p_decision_create.add_argument("--projects", nargs="*", default=[])
    p_decision_create.add_argument("--tags", nargs="*", default=[])
    p_decision_create.add_argument("--sensitivity", default="normal", choices=["normal", "private", "restricted"])
    p_decision_create.add_argument("--confirm-restricted", action="store_true", dest="confirm_restricted",
                                   help="Required when --sensitivity restricted. Never set this on a "
                                        "caller's behalf.")
    p_decision_create.add_argument("--source", default="")
    p_decision_create.add_argument("--supersedes", default=None,
                                   help="id of an older decision this replaces — marks it "
                                        "'superseded' and links forward, never edits its content")
    p_decision_create.add_argument("--audience", nargs="*", default=None,
                                    help="Explicit sharing, e.g. 'group:household' or 'principal:ania' "
                                         "(Stage 2) — omit for private (default: owner only)")
    p_decision_create.add_argument("--json", action="store_true", help="Emit JSON on stdout")

    p_migrate_stage2 = sub.add_parser(
        "migrate-stage2-owner-principal",
        help="Backfill owner_principal/audience on every existing note (local only, "
             "never reachable over the SSH dispatcher or a remote client). Dry-run "
             "by default — pass --apply to actually write.")
    p_migrate_stage2.add_argument("--apply", action="store_true",
                                   help="Actually write the migrated frontmatter. Without this, "
                                        "reports what WOULD change and changes nothing.")
    p_migrate_stage2.add_argument("--json", action="store_true")

    p_principal = sub.add_parser(
        "principal", help="Administer principals (identity/authorization — local only, "
                           "never reachable over the SSH dispatcher or a remote client)")
    principal_sub = p_principal.add_subparsers(dest="principal_command", required=True)

    p_principal_create = principal_sub.add_parser("create", help="Register a new principal")
    p_principal_create.add_argument("--display-name", required=True, dest="display_name")
    p_principal_create.add_argument("--kind", default="human", choices=list(identity.VALID_KINDS))
    p_principal_create.add_argument("--role", default="", help="A deployment-defined role id "
                                     "(e.g. 'admin', 'adult') — the engine does not enumerate these")
    p_principal_create.add_argument("--status", default="active", choices=list(identity.VALID_STATUSES),
                                     help="'disabled' creates a non-login-capable principal, for the "
                                          "safe staging order: create disabled -> assign role -> ensure "
                                          "role policy exists -> set up groups -> activate -> only then "
                                          "set a gateway credential")
    p_principal_create.add_argument("--json", action="store_true")

    p_principal_list = principal_sub.add_parser("list", help="List every principal")
    p_principal_list.add_argument("--json", action="store_true")

    p_principal_status = principal_sub.add_parser("set-status", help="Enable/disable a principal")
    p_principal_status.add_argument("id")
    p_principal_status.add_argument("--status", required=True, choices=list(identity.VALID_STATUSES))

    p_principal_delete = principal_sub.add_parser(
        "delete", help="Permanently remove a principal record (refuses if still a group member)")
    p_principal_delete.add_argument("id")

    p_principal_role = principal_sub.add_parser("set-role", help="Change a principal's role")
    p_principal_role.add_argument("id")
    p_principal_role.add_argument("--role", required=True)

    p_principal_bg = principal_sub.add_parser(
        "break-glass-restore-admin",
        help="Recovery only: unconditionally force one principal to status=active with the "
             "given role. Local-only by construction (see module docstring); heavily audited.")
    p_principal_bg.add_argument("id")
    p_principal_bg.add_argument("--role", required=True)
    p_principal_bg.add_argument("--confirm-break-glass", action="store_true", dest="confirm_break_glass")

    p_group = sub.add_parser(
        "group", help="Administer groups (sharing audience only — local only, same as `principal`)")
    group_sub = p_group.add_subparsers(dest="group_command", required=True)

    p_group_create = group_sub.add_parser("create", help="Register a new group")
    p_group_create.add_argument("--display-name", required=True, dest="display_name")
    p_group_create.add_argument("--json", action="store_true")

    p_group_list = group_sub.add_parser("list", help="List every group")
    p_group_list.add_argument("--json", action="store_true")

    p_group_add = group_sub.add_parser("add-member", help="Add a principal to a group")
    p_group_add.add_argument("id")
    p_group_add.add_argument("--principal", required=True)

    p_group_remove = group_sub.add_parser("remove-member", help="Remove a principal from a group")
    p_group_remove.add_argument("id")
    p_group_remove.add_argument("--principal", required=True)

    p_rolepolicy = sub.add_parser(
        "role-policy", help="Administer role policies (what a role may do — local only, same "
                             "as `principal`/`group`). Orthogonal to groups: a group decides who "
                             "may see a shared record, a role policy decides what a principal "
                             "whose own role matches may do.")
    rolepolicy_sub = p_rolepolicy.add_subparsers(dest="role_policy_command", required=True)

    p_rp_set = rolepolicy_sub.add_parser(
        "set", help="Create or replace the policy for one role string")
    p_rp_set.add_argument("role", help="A deployment-defined role id (e.g. 'adult', "
                                        "'standard_child') — the engine does not enumerate these")
    p_rp_set.add_argument("--can-write-restricted", dest="can_write_restricted",
                           action="store_true", default=True,
                           help="This role may write sensitivity='restricted' content (default)")
    p_rp_set.add_argument("--no-write-restricted", dest="can_write_restricted",
                           action="store_false",
                           help="This role may NEVER write sensitivity='restricted' content")
    p_rp_set.add_argument("--audience-allowlist", nargs="*", default=None, dest="audience_allowlist",
                           help="Audience targets this role may share its own records with, e.g. "
                                "'group:household' 'principal:marcin' — omit for unrestricted, "
                                "pass with no values for 'may never share beyond private'")
    p_rp_set.add_argument("--json", action="store_true")

    p_rp_show = rolepolicy_sub.add_parser("show", help="Show the policy for one role string")
    p_rp_show.add_argument("role")
    p_rp_show.add_argument("--json", action="store_true")

    p_rp_list = rolepolicy_sub.add_parser("list", help="List every role that has an explicit policy")
    p_rp_list.add_argument("--json", action="store_true")

    p_rp_delete = rolepolicy_sub.add_parser(
        "delete", help="Remove a role's policy (that role reverts to the fully-permissive default)")
    p_rp_delete.add_argument("role")

    p_timeline = sub.add_parser("timeline", help="List timeline entries, newest first (or 'add' one)")
    p_timeline.add_argument("--limit", type=int, default=50)
    p_timeline.add_argument("--query", default=None,
                            help="Case-insensitive substring filter over title/id")
    p_timeline.add_argument("--json", action="store_true", help="Emit JSON on stdout")
    timeline_sub = p_timeline.add_subparsers(dest="timeline_command", required=False)
    p_timeline_add = timeline_sub.add_parser(
        "add", help="Create 50_TIMELINE/event-<date>-<slug>.md from the event template")
    p_timeline_add.add_argument("--title", required=True)
    p_timeline_add.add_argument("--date", required=True, metavar="YYYY-MM-DD",
                                help="The event's own date — sets 'valid_from', which sorts the timeline")
    p_timeline_add.add_argument("--what-happened", default="", dest="what_happened")
    p_timeline_add.add_argument("--why-it-matters", default="", dest="why_it_matters")
    p_timeline_add.add_argument("--people", nargs="*", default=[])
    p_timeline_add.add_argument("--projects", nargs="*", default=[])
    p_timeline_add.add_argument("--tags", nargs="*", default=[])
    p_timeline_add.add_argument("--sensitivity", default="normal", choices=["normal", "private", "restricted"])
    p_timeline_add.add_argument("--confirm-restricted", action="store_true", dest="confirm_restricted",
                                help="Required when --sensitivity restricted. Never set this on a "
                                     "caller's behalf.")
    p_timeline_add.add_argument("--source", default="")
    p_timeline_add.add_argument("--supersedes", default=None, metavar="EVENT_ID",
                                help="Id of an older event this one replaces (e.g. a problem "
                                     "logged earlier and fixed now); marks it superseded")
    p_timeline_add.add_argument("--audience", nargs="*", default=None,
                                 help="Explicit sharing, e.g. 'group:household' or 'principal:ania' "
                                      "(Stage 2) — omit for private (default: owner only)")
    p_timeline_add.add_argument("--json", action="store_true", help="Emit JSON on stdout")

    p_note = sub.add_parser(
        "note", help="Create a memory note at its canonical destination, or file an inbox note there")
    note_sub = p_note.add_subparsers(dest="note_command", required=True)
    p_note_create = note_sub.add_parser(
        "create", help="person/knowledge/document go to their fixed bucket; fact needs --area")
    p_note_create.add_argument("--type", required=True, dest="type",
                               help="person | knowledge | document | fact | idea")
    p_note_create.add_argument("--title", required=True)
    p_note_create.add_argument("--text", default="")
    p_note_create.add_argument("--area", default=None,
                               help="Required for --type fact: an existing 20_AREAS/ subdirectory name")
    p_note_create.add_argument("--doc-path", default=None, dest="doc_path",
                               help="--type document only: filesystem location of the actual document")
    p_note_create.add_argument("--tags", nargs="*", default=[])
    p_note_create.add_argument("--people", nargs="*", default=[])
    p_note_create.add_argument("--projects", nargs="*", default=[])
    p_note_create.add_argument("--sensitivity", default="normal", choices=["normal", "private", "restricted"])
    p_note_create.add_argument("--confirm-restricted", action="store_true", dest="confirm_restricted",
                               help="Required when --sensitivity restricted. Never set this on a "
                                    "caller's behalf.")
    p_note_create.add_argument("--confidence", default="fact", choices=["fact", "assumption", "opinion"])
    p_note_create.add_argument("--source", default="")
    p_note_create.add_argument("--source-date", default="", dest="source_date")
    p_note_create.add_argument("--audience", nargs="*", default=None,
                                help="Explicit sharing, e.g. 'group:household' or 'principal:ania' "
                                     "(Stage 2) — omit for private (default: owner only)")
    p_note_create.add_argument("--json", action="store_true", help="Emit JSON on stdout")
    p_note_file = note_sub.add_parser(
        "file", help="Move an inbox note to where its type belongs (event: timeline; "
                     "person/knowledge/document: fixed bucket; fact: needs --area). Owner only.")
    p_note_file.add_argument("id")
    p_note_file.add_argument("--area", default=None,
                             help="Required for a fact: an existing 20_AREAS/ subdirectory name")
    p_note_file.add_argument("--json", action="store_true", help="Emit JSON on stdout")

    sub.add_parser("status", help="Vault overview: counts, inbox, projects")
    sub.add_parser("doctor", help="Run health checks")
    sub.add_parser("capabilities", help="Machine-readable self-description: version, CLI commands, MCP tools — for any client to discover what this Brain can do")

    p_state = sub.add_parser(
        "state",
        help="Deterministic operational-state snapshot (projects, decisions, "
             "memory queue, handoffs, doctor, timeline, systemd, integrity ref)",
    )
    p_state.add_argument("--json", action="store_true")
    p_state.add_argument("--include-restricted", action="store_true")
    p_state.add_argument("--timeline-days", type=int, default=14, dest="timeline_days")

    p_git = sub.add_parser("git", help="Local git version history (init / status / snapshot / log)")
    git_sub = p_git.add_subparsers(dest="git_command", required=True)
    git_sub.add_parser("init", help="Initialize git history (separate git-dir outside Nextcloud)")
    git_sub.add_parser("status", help="git status")
    p_git_snapshot = git_sub.add_parser("snapshot", help="Doctor-gated commit of current changes")
    p_git_snapshot.add_argument("--message", "-m", default=None, help="Custom commit message (default: auto-generated)")
    p_git_log = git_sub.add_parser("log", help="Show recent snapshots")
    p_git_log.add_argument("--limit", type=int, default=20)

    p_backup = sub.add_parser("backup", help="Encrypted versioned backup (restic) — init / run / check / snapshots / restore")
    backup_sub = p_backup.add_subparsers(dest="backup_command", required=True)
    backup_sub.add_parser("init", help="Initialize the encrypted repository (does not back up data)")
    backup_sub.add_parser("run", help="Doctor-gated encrypted backup + post-backup integrity check")
    p_backup_check = backup_sub.add_parser("check", help="Verify repository integrity")
    p_backup_check.add_argument("--read-data", action="store_true", help="Deep check: verify actual pack contents, not just metadata (slow)")
    backup_sub.add_parser("snapshots", help="List backup snapshots")
    p_backup_restore = backup_sub.add_parser("restore", help="Restore a snapshot into a separate target directory")
    p_backup_restore.add_argument("snapshot_id")
    p_backup_restore.add_argument("--target", required=True, help="Destination directory (must NOT be the live Brain)")
    p_backup_restore.add_argument("--include", default=None, help="Restrict restore to files matching this path pattern")
    p_backup_retention = backup_sub.add_parser("retention", help="Apply keep-daily/weekly/monthly retention and prune (run weekly, not per-backup)")
    p_backup_retention.add_argument("--dry-run", action="store_true", help="Show what would be removed without actually removing it")
    backup_sub.add_parser("last", help="Show the most recent snapshot")
    backup_sub.add_parser("status", help="Backup dashboard: reachability, latest snapshot, retention policy, timer status")
    backup_sub.add_parser("schedule", help="Show the configured backup/maintenance schedule and live systemd timer state")

    p_init = sub.add_parser(
        "init", help="Create a new vault (first run), or complete a partial one")
    p_init.add_argument("path", help="Where the vault should live. Never inferred.")
    p_init.add_argument("--demo", action="store_true",
                        help="Create a synthetic example vault with sample content "
                             "instead of an empty one. Fictional; safe to delete.")
    # Deprecated since 0.2.0: AGENTS.md is no longer generated by default, so
    # this flag has nothing left to switch off. Still accepted, and deliberately
    # kept, so scripts written against 0.1.0 keep working unchanged.
    p_init.add_argument("--no-agents", action="store_true",
                        help="Deprecated and ignored: AGENTS.md is no longer "
                             "generated by default. Accepted for compatibility "
                             "with 0.1.0 scripts. Use `brain agents-doc --write` "
                             "to create one.")
    p_init.add_argument("--git", action="store_true",
                        help="Also initialise git version history (optional; the "
                             "vault works without it)")
    p_init.add_argument("--force", action="store_true",
                        help="Fill in anything missing from an existing vault. "
                             "Never overwrites existing files.")

    p_agents = sub.add_parser("agents-doc", help="Render this vault's AGENTS.md from the shipped template")
    p_agents.add_argument("--write", action="store_true", help=f"Write it to the vault root instead of printing")
    p_agents.add_argument("--force", action="store_true", help="With --write, overwrite an existing file")

    p_integrity = sub.add_parser("integrity", help="Point-in-time health/manifest report (not authoritative over Markdown)")
    p_integrity.add_argument("--skip-backup-check", action="store_true", help="Don't contact the backup repository (faster, offline-friendly)")
    p_integrity.add_argument("--save", action="store_true", help="Also save a JSON manifest under the state directory's integrity/")

    p_memory = sub.add_parser("memory", help="Pending-memory queue (Level 2 write-policy staging) — add / pending / review / accept / reject")
    memory_sub = p_memory.add_subparsers(dest="memory_command", required=True)
    p_memory_add = memory_sub.add_parser("add", help="Queue a candidate fact for later review (does not write it into the Brain yet)")
    p_memory_add.add_argument("--fact", required=True, help="The candidate fact, in plain language")
    p_memory_add.add_argument("--entities", nargs="*", default=[], help="person-*/project-* ids this fact relates to")
    p_memory_add.add_argument("--source", default="", help="Where this came from, e.g. 'user, 2026-07-27 conversation'")
    p_memory_add.add_argument("--source-date", default="", help="Date the source evidence is dated (defaults to today)")
    p_memory_add.add_argument("--destination", default="", help="Human-readable hint for where this should live if accepted")
    p_memory_add.add_argument("--type", default="fact", metavar="TYPE",
                              help=f"Brain note type to use if accepted (default vocabulary: {', '.join(sorted(capture.ALLOWED_TYPES))})")
    p_memory_add.add_argument("--sensitivity", default="normal", choices=["normal", "private", "restricted"])
    p_memory_add.add_argument("--confidence", default="assumption", choices=["fact", "assumption", "opinion"])
    p_memory_add.add_argument("--reason", default="", help="Why this might be worth remembering")
    p_memory_add.add_argument("--confirm-restricted", action="store_true", dest="confirm_restricted",
                              help="Required when --sensitivity restricted. Never set this on a caller's behalf.")
    p_memory_add.add_argument("--audience", nargs="*", default=None,
                              help="Who may also see the entry (and the note, if accepted), e.g. "
                                   "'group:household' — omit for private (default: owner only)")
    p_memory_add.add_argument("--json", action="store_true", help="Emit JSON on stdout")
    for name, help_text in (("pending", "List open (pending) items you may see"),
                            ("review", "Show full detail for every item you may see, including resolved ones")):
        p = memory_sub.add_parser(name, help=help_text)
        p.add_argument("--include-restricted", action="store_true", dest="include_restricted",
                       help="Also show restricted items (counted, not listed, by default)")
        p.add_argument("--json", action="store_true", help="Emit JSON on stdout")
    p_memory_accept = memory_sub.add_parser("accept", help="Write a pending item into the Brain")
    p_memory_accept.add_argument("id")
    p_memory_accept.add_argument("--title", default=None, help="Override the auto-derived note title")
    p_memory_accept.add_argument("--confirm-restricted", action="store_true", dest="confirm_restricted",
                                 help="Required to accept a restricted item. Never set this on a caller's behalf.")
    p_memory_accept.add_argument("--json", action="store_true", help="Emit JSON on stdout")
    p_memory_reject = memory_sub.add_parser("reject", help="Discard a pending item (kept in the queue for audit history)")
    p_memory_reject.add_argument("id")
    p_memory_reject.add_argument("--note", default="", help="Why it was rejected")
    p_memory_reject.add_argument("--json", action="store_true", help="Emit JSON on stdout")

    p_backlog = sub.add_parser("backlog", help="Backlog documents — reconcile")
    backlog_sub = p_backlog.add_subparsers(dest="backlog_command", required=True)
    p_backlog_rec = backlog_sub.add_parser(
        "reconcile",
        help="Record that a backlog document was checked against every handoff's open items, "
             "project Next actions / Problems and open decisions as they stand now. Run it after "
             "reviewing and updating the document, not instead of it")
    p_backlog_rec.add_argument("id", help="Backlog document id (tag backlog, status current)")
    p_backlog_rec.add_argument("--json", action="store_true", help="Emit JSON on stdout")
    p_backlog_rec.add_argument("--dry-run", action="store_true",
                               help="Only show the status and the records changed since the last reconciliation")
    p_backlog_rec.add_argument("--reviewed", default=None,
                               help="Comma-separated ids of the changed records you reviewed; "
                                    "refused unless it is exactly the current list (use \"\" for none)")
    p_backlog_rec.add_argument("--inputs-digest", default=None,
                               help="With --reviewed: the inputs_digest from the dry run; refused if anything changed since")

    p_handoff = sub.add_parser("handoff", help="Project session handoff — write / show / list")
    handoff_sub = p_handoff.add_subparsers(dest="handoff_command", required=True)
    p_handoff_write = handoff_sub.add_parser("write", help="Prepend a new session section (reads a JSON payload from stdin; optional \"source\" field names the writing client, default \"cli\")")
    p_handoff_write.add_argument("--project", required=True, help="Registered project id")
    p_handoff_show = handoff_sub.add_parser("show", help="Print the most recent session's handoff section")
    p_handoff_show.add_argument("project")
    handoff_sub.add_parser("list", help="List projects that have a handoff document")

    p_ask = sub.add_parser("ask", help="Ask a question grounded in Brain context, answered by a local Ollama model")
    p_ask.add_argument("question")
    p_ask.add_argument("--model", default=assistant.DEFAULT_MODEL, help=f"Ollama model to use (default: {assistant.DEFAULT_MODEL})")
    p_ask.add_argument("--restricted", action="store_true", help="Include sensitivity:restricted notes in retrieval (off by default)")
    p_ask.add_argument("--show-context", action="store_true", help="Print the retrieved context before the answer (diagnostics)")
    p_ask.add_argument("--limit", type=int, default=assistant.DEFAULT_CONTEXT_LIMIT, help="Max notes to retrieve (context budget)")

    p_chat = sub.add_parser("chat", help="Interactive Brain-grounded chat session (in-memory only, nothing persisted)")
    p_chat.add_argument("--model", default=assistant.DEFAULT_MODEL)
    p_chat.add_argument("--restricted", action="store_true", help="Start with restricted-context retrieval enabled")

    p_setup = sub.add_parser(
        "setup", help=f"Configure this client to reach a canonical Brain over SSH "
                       f"(generates ~/.config/{paths.APP_DIRNAME}/"
                       f"{{client.toml,ssh_config,ssh_known_hosts}})")
    p_setup.add_argument("--server", default=None, help="Canonical Brain server hostname/IP")
    p_setup.add_argument("--port", type=int, default=None, help="SSH port (default 22)")
    p_setup.add_argument("--user", default=None, help="SSH user on the server")
    p_setup.add_argument("--read-identity", default=None, help="Path to the read-only SSH private key")
    p_setup.add_argument("--write-identity", default=None,
                          help="Path to the write-capable SSH private key (defaults to --read-identity)")
    p_setup.add_argument("--known-hosts-file", default=None,
                          help="A known_hosts-format file with this server's already-verified host key(s)")
    p_setup.add_argument("--show-host-key", action="store_true",
                          help="Scan --server for its host key(s) and print them (with fingerprints) for "
                               "out-of-band verification; writes nothing")
    p_setup.add_argument("--profile", default=None, help="Optional label for this client config")
    p_setup.add_argument("--json", action="store_true", help="Emit JSON on stdout")

    p_integration = sub.add_parser("integration", help="Install/verify official agent integrations (Claude Code, Codex)")
    integration_sub = p_integration.add_subparsers(dest="integration_command", required=True)

    p_int_install = integration_sub.add_parser("install", help="Install an integration")
    p_int_install.add_argument("target", choices=["claude-code", "codex"])
    p_int_install.add_argument("--force", action="store_true",
                                help="Overwrite a conflicting non-Brain-managed file/symlink")
    p_int_install.add_argument("--json", action="store_true")

    p_int_uninstall = integration_sub.add_parser("uninstall", help="Remove an integration this installer added")
    p_int_uninstall.add_argument("target", choices=["claude-code", "codex"])
    p_int_uninstall.add_argument("--json", action="store_true")

    p_int_doctor = integration_sub.add_parser("doctor", help="Check Brain + agent-integration health")
    p_int_doctor.add_argument("target", nargs="?", choices=["claude-code", "codex", "remote"], default=None)
    p_int_doctor.add_argument("--base-url", default=None, help="Remote gateway base URL (for the 'remote' check)")
    p_int_doctor.add_argument("--json", action="store_true")

    p_gw = sub.add_parser("remote-gateway", help="Run/administer the remote MCP gateway (ChatGPT/Claude.ai web access)")
    gw_sub = p_gw.add_subparsers(dest="gateway_command", required=True)

    p_gw_init = gw_sub.add_parser("init", help="Write the gateway's own config (canonical_uri, host, port)")
    p_gw_init.add_argument("--canonical-uri", required=True,
                            help="This gateway's public MCP endpoint, e.g. https://brain-mcp.example.com/mcp")
    p_gw_init.add_argument("--host", default=None)
    p_gw_init.add_argument("--port", type=int, default=None)

    p_gw_serve = gw_sub.add_parser("serve", help="Run the gateway (requires the 'remote-gateway' extra; "
                                                   "run `init` first)")
    p_gw_serve.add_argument("--host", default=None, help="Override the configured host")
    p_gw_serve.add_argument("--port", type=int, default=None, help="Override the configured port")

    p_gw_owner = gw_sub.add_parser(
        "set-owner-password", help="Set/change a principal's gateway login password")
    p_gw_owner.add_argument("--principal", default=None,
                             help="Defaults to principal-marcin (every pre-Stage-1 gateway's one principal)")
    p_gw_owner.add_argument("--password", default=None, help="Omit to be prompted (recommended — avoids shell history)")

    p_gw_list = gw_sub.add_parser("list-clients", help="List registered OAuth clients")
    p_gw_list.add_argument("--json", action="store_true")

    p_gw_revoke_client = gw_sub.add_parser("revoke-client", help="Revoke all tokens for one client")
    p_gw_revoke_client.add_argument("client_id")
    p_gw_revoke_client.add_argument("--forget", action="store_true", help="Also delete the client registration")

    p_gw_revoke_principal = gw_sub.add_parser(
        "revoke-principal", help="Revoke every token for one principal, across every client they used")
    p_gw_revoke_principal.add_argument("principal")

    gw_sub.add_parser("revoke-all", help="Revoke every outstanding token — cuts off all remote web AI access")

    return parser


# Domain errors that carry a message written for a human. Raised anywhere in a
# command's call tree, they should reach the user as that message and a
# non-zero exit — never as a traceback (OSS-3).
#
# Found by running the CLI against a synthetic first-run vault: on this
# machine a backup destination and a git identity always exist, so three
# `brain backup` commands and `brain git snapshot` printed a stack trace on
# top of a perfectly good error message for anyone who had not configured them
# yet. `backup snapshots` and `brain integrity` already handled their own case,
# which is the pattern generalised here.
USER_FACING_ERRORS = (
    paths_mod.VaultNotFoundError,
    init_mod.InitError,
    paths_mod.TaxonomyError,
    paths_mod.VocabularyError,
    backup.BackupError,
    gitops.GitError,
    handoff.HandoffError,
    decision_mod.DecisionError,
    projectops.ProjectWriteError,
    projectops.SectionEditError,
    memoryops.MemoryWriteError,
    # Includes AmbiguousNoteIdError, which every write-by-id path (handoff,
    # project close/section-update, decision --supersedes) can now raise.
    update_mod.UpdateError,
    timeline.TimelineWriteError,
    writepolicy.WritePolicyError,
    rolepolicy.RolePolicyError,
    remote.RemoteConfigError,
)


def main(argv=None) -> int:
    raw_argv = sys.argv[1:] if argv is None else list(argv)

    # Transparent remote proxy (v0.11.0): if this client is configured for a
    # remote canonical Brain, re-exec over SSH before argparse even runs —
    # the remote side does its own parsing. `setup`/`integration`/`init`
    # (remote.LOCAL_ONLY_COMMANDS) and an explicit --vault/BRAIN_ROOT always
    # run locally. See remote.py for why this beats a separate wrapper script.
    if remote.should_proxy(raw_argv):
        try:
            return remote.proxy_to_remote(raw_argv)
        except remote.RemoteConfigError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1

    parser = build_parser()
    args = parser.parse_args(argv)

    # `init`, `setup`, and `integration` are the commands that must run
    # without a resolvable vault — `init` is what creates one; `setup` and
    # `integration` configure this client/its agent integrations and never
    # touch vault content at all.
    if args.command == "init":
        try:
            return cmd_init(args)
        except USER_FACING_ERRORS as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1
    if args.command == "setup":
        try:
            return integrations_cli.cmd_setup(args)
        except USER_FACING_ERRORS as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1
    if args.command == "integration":
        try:
            return integrations_cli.cmd_integration(args)
        except USER_FACING_ERRORS as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1
    if args.command == "remote-gateway":
        try:
            return _dispatch_remote_gateway(args)
        except USER_FACING_ERRORS as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1

    try:
        config = default_config(args.vault)
    except USER_FACING_ERRORS as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    try:
        return _dispatch(config, args, parser)
    except USER_FACING_ERRORS as exc:
        if isinstance(exc, (writepolicy.WritePolicyError, rolepolicy.RolePolicyError)):
            _audit_write_refusal(config, args, exc)
        print(f"Error: {exc}", file=sys.stderr)
        return 1


def _audit_write_refusal(config: Config, args, exc: Exception) -> None:
    """Every write path (MCP bridge, remote gateway, SSH, local CLI) ends in
    this process, so a policy refusal is recorded here once, as
    `write.refused`. Before this, only ACL denials were audited: a refused
    secret-shaped or unconfirmed restricted write left no trace, so a
    client that reported "blocked" could not be checked afterwards. The
    detail is the command and a short reason code — never the refused text."""
    reason = getattr(exc, "reason", type(exc).__name__)
    command = args.command
    for key, value in vars(args).items():
        if key.endswith("_command") and isinstance(value, str):
            command = f"{command} {value}"
            break
    target = getattr(args, "id", None)
    detail = f"command={command} reason={reason}"
    if isinstance(target, str) and target:
        detail += f" id={target}"
    audit.log_event(
        config, event="write.refused", principal_id=config.acting_principal,
        **audit.caller_provenance(config), detail=detail,
    )


def _dispatch_remote_gateway(args) -> int:
    cmd = args.gateway_command
    if cmd == "init":
        return remote_gateway_cli.cmd_init(args)
    if cmd == "serve":
        return remote_gateway_cli.cmd_serve(args)
    if cmd == "set-owner-password":
        return remote_gateway_cli.cmd_set_owner_password(args)
    if cmd == "list-clients":
        return remote_gateway_cli.cmd_list_clients(args)
    if cmd == "revoke-client":
        return remote_gateway_cli.cmd_revoke_client(args)
    if cmd == "revoke-principal":
        return remote_gateway_cli.cmd_revoke_principal(args)
    if cmd == "revoke-all":
        return remote_gateway_cli.cmd_revoke_all(args)
    print(f"Error: unknown remote-gateway command {cmd!r}", file=sys.stderr)
    return 2


def _dispatch(config: Config, args, parser) -> int:
    if args.command == "index":
        return cmd_index(config, args)
    if args.command == "search":
        return cmd_search(config, args)
    if args.command == "list":
        return cmd_list(config, args)
    if args.command == "context":
        return cmd_context(config, args)
    if args.command == "get":
        return cmd_get(config, args)
    if args.command == "remember":
        return cmd_remember(config, args)
    if args.command == "update":
        return cmd_update(config, args)
    if args.command == "edit":
        return cmd_edit(config, args)
    if args.command == "projects":
        return cmd_projects(config, args)
    if args.command == "project":
        if args.project_command == "show":
            return cmd_project_show(config, args.id, as_json=getattr(args, "json", False))
        if args.project_command == "discover":
            return cmd_project_discover(config, args)
        if args.project_command == "sync":
            return cmd_project_sync(config, args.id)
        if args.project_command == "create":
            return cmd_project_create(config, args)
        if args.project_command == "update":
            return cmd_project_update(config, args)
        if args.project_command == "close":
            return cmd_project_close(config, args)
        if args.project_command == "section-update":
            return cmd_project_section_update(config, args)
    if args.command == "decision":
        if args.decision_command == "create":
            return cmd_decision_create(config, args)
    if args.command == "migrate-stage2-owner-principal":
        return cmd_migrate_stage2_owner_principal(config, args)
    if args.command == "principal":
        if args.principal_command == "create":
            return cmd_principal_create(config, args)
        if args.principal_command == "list":
            return cmd_principal_list(config, args)
        if args.principal_command == "set-status":
            return cmd_principal_set_status(config, args)
        if args.principal_command == "set-role":
            return cmd_principal_set_role(config, args)
        if args.principal_command == "delete":
            return cmd_principal_delete(config, args)
        if args.principal_command == "break-glass-restore-admin":
            return cmd_principal_break_glass(config, args)
    if args.command == "group":
        if args.group_command == "create":
            return cmd_group_create(config, args)
        if args.group_command == "list":
            return cmd_group_list(config, args)
        if args.group_command == "add-member":
            return cmd_group_add_member(config, args)
        if args.group_command == "remove-member":
            return cmd_group_remove_member(config, args)
    if args.command == "role-policy":
        if args.role_policy_command == "set":
            return cmd_role_policy_set(config, args)
        if args.role_policy_command == "show":
            return cmd_role_policy_show(config, args)
        if args.role_policy_command == "list":
            return cmd_role_policy_list(config, args)
        if args.role_policy_command == "delete":
            return cmd_role_policy_delete(config, args)
    if args.command == "timeline":
        if getattr(args, "timeline_command", None) == "add":
            return cmd_timeline_add(config, args)
        return cmd_timeline(config, args)
    if args.command == "note":
        if args.note_command == "create":
            return cmd_note_create(config, args)
        if args.note_command == "file":
            return cmd_note_file(config, args)
    if args.command == "status":
        return cmd_status(config, args)
    if args.command == "state":
        return cmd_state(config, args)
    if args.command == "doctor":
        return cmd_doctor(config, args)
    if args.command == "capabilities":
        return cmd_capabilities(config, args)
    if args.command == "git":
        if args.git_command == "init":
            return cmd_git_init(config, args)
        if args.git_command == "status":
            return cmd_git_status(config, args)
        if args.git_command == "snapshot":
            return cmd_git_snapshot(config, args)
        if args.git_command == "log":
            return cmd_git_log(config, args)
    if args.command == "backup":
        if args.backup_command == "init":
            return cmd_backup_init(config, args)
        if args.backup_command == "run":
            return cmd_backup_run(config, args)
        if args.backup_command == "check":
            return cmd_backup_check(config, args)
        if args.backup_command == "snapshots":
            return cmd_backup_snapshots(config, args)
        if args.backup_command == "restore":
            return cmd_backup_restore(config, args)
        if args.backup_command == "retention":
            return cmd_backup_retention(config, args)
        if args.backup_command == "last":
            return cmd_backup_last(config, args)
        if args.backup_command == "status":
            return cmd_backup_status(config, args)
        if args.backup_command == "schedule":
            return cmd_backup_schedule(config, args)
    if args.command == "agents-doc":
        return cmd_agents_doc(config, args)
    if args.command == "integrity":
        return cmd_integrity(config, args)
    if args.command == "memory":
        if args.memory_command == "add":
            return cmd_memory_add(config, args)
        if args.memory_command == "pending":
            return cmd_memory_pending(config, args)
        if args.memory_command == "review":
            return cmd_memory_review(config, args)
        if args.memory_command == "accept":
            return cmd_memory_accept(config, args)
        if args.memory_command == "reject":
            return cmd_memory_reject(config, args)
    if args.command == "backlog":
        if args.backlog_command == "reconcile":
            return cmd_backlog_reconcile(config, args)
    if args.command == "handoff":
        if args.handoff_command == "write":
            return cmd_handoff_write(config, args)
        if args.handoff_command == "show":
            return cmd_handoff_show(config, args)
        if args.handoff_command == "list":
            return cmd_handoff_list(config, args)
    if args.command == "ask":
        return cmd_ask(config, args)
    if args.command == "chat":
        return cmd_chat(config, args)

    parser.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
