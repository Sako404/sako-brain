"""Project session handoff/resume (Phase 5A).

One evolving Markdown document per project at
`<projects>/<STATUS>/<project-id>-handoff.md`, most-recent-session-first
(like the "next steps log" pattern many working repositories already
use on their own). Each `write()` call
prepends a new dated session section rather than overwriting — full
history stays in one file, plus git tracks every version anyway.

Only meaningful project work should produce a handoff — that judgement is
the /handoff skill's job, not this module's; this module just renders and
locates the document correctly once a Claude session decides to write one.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

from . import audit
from . import frontmatter
from . import indexer
from . import visibility
from .paths import Config
from .registry import find_project, find_visible_project, load_registry

HANDOFF_TAG = "handoff"


class HandoffError(RuntimeError):
    pass


@dataclass
class HandoffSections:
    attempted: str = ""
    changed: str = ""
    working_state: str = ""
    unresolved: str = ""
    next_action: str = ""
    files_changed: list = field(default_factory=list)
    decisions: list = field(default_factory=list)


def _registry_entry(config: Config, project_id: str):
    entry = find_project(config, project_id)
    if not entry:
        raise HandoffError(f"no registered project with id or alias '{project_id}'")
    return entry


def handoff_path(config: Config, project_id: str) -> Path:
    entry = _registry_entry(config, project_id)
    folder = config.taxonomy.folder_for_status(entry.status)
    # Always the canonical id, even when project_id was an alias — the file
    # on disk is named after the one real id, never after whichever alias
    # happened to be typed.
    return config.projects_dir / folder / f"{entry.id}-handoff.md"


def _render_session(sections: HandoffSections, session_date: str) -> str:
    files = "\n".join(f"- {f}" for f in sections.files_changed) or "- (none noted)"
    decisions = "\n".join(f"- {d}" for d in sections.decisions) or "- (none noted)"
    return (
        f"## Session {session_date}\n\n"
        f"### What was attempted\n\n{sections.attempted or '(not noted)'}\n\n"
        f"### What changed\n\n{sections.changed or '(not noted)'}\n\n"
        f"### Current working state\n\n{sections.working_state or '(not noted)'}\n\n"
        f"### Unresolved issues\n\n{sections.unresolved or '(none noted)'}\n\n"
        f"### Next logical action\n\n{sections.next_action or '(not noted)'}\n\n"
        f"### Files materially changed\n\n{files}\n\n"
        f"### Relevant Brain decisions\n\n{decisions}\n"
    )


def _frontmatter(config: Config, project_id: str, entry, today: str, source: str,
                  audience: list[str] | None = None) -> str:
    return (
        "---\n"
        f"id: handoff-{project_id}\n"
        "type: document\n"
        "status: current\n"
        f"created: {today}\n"
        f"updated: {today}\n"
        "people: []\n"
        f"projects: [{project_id}]\n"
        f"tags: [{HANDOFF_TAG}]\n"
        "sensitivity: normal\n"
        f"source: {frontmatter.yaml_value(source)}\n"
        f"source_date: {today}\n"
        "confidence: fact\n"
        "aliases: []\n"
        f"owner_principal: {visibility.id_to_ref(config.acting_principal)}\n"
        f"audience: {audience or []}\n"
        "---\n"
    )


PROSE_FIELDS = ("attempted", "changed", "working_state", "unresolved", "next_action")


def write(config: Config, project_id: str, sections: HandoffSections,
          session_date: str | None = None, source: str = "cli",
          audience: list[str] | None = None) -> Path:
    from .projectops import project_write_lock

    with project_write_lock(config):
        return _write_locked(config, project_id, sections, session_date, source, audience)


def _write_locked(config: Config, project_id: str, sections: HandoffSections,
                   session_date: str | None, source: str,
                   audience: list[str] | None) -> Path:
    # A handoff whose every prose field is blank renders as five "(not noted)"
    # headings — it looks like a written handoff and carries nothing, which is
    # worse than no handoff at all because the next session trusts it. Refuse
    # rather than write one; the caller has the content and can pass it.
    if not any(str(getattr(sections, field, "") or "").strip() for field in PROSE_FIELDS):
        raise HandoffError(
            "refusing to write an empty handoff — at least one of "
            f"{', '.join(PROSE_FIELDS)} must have content"
        )

    # Resolve through the caller's view before deriving a canonical ID/path
    # or copying any registry metadata into a new document. Handoff ownership
    # remains independent: visibility of the project permits creation, not
    # modification of an existing handoff owned by somebody else.
    try:
        entry = find_visible_project(config, config.acting_principal, project_id)
    except (OSError, frontmatter.FrontmatterError):
        entry = None  # inaccessible metadata must not leak through diagnostics
    if entry is None:
        raise HandoffError(f"no registered project with id or alias '{project_id}'")
    today = session_date or date.today().isoformat()
    # Resolve once, then use the canonical id everywhere below — project_id
    # itself may have been an alias.
    path = handoff_path(config, entry.id)
    if not frontmatter.is_memory_path(path, config.brain_root):
        raise HandoffError("handoff location is outside the vault or is an unusable link")

    # The duplicate gate. `update.resolve_write_target` protects every write
    # addressed BY ID; this one is addressed by project + status folder, so
    # it slipped past that guard entirely — an independent review reproduced
    # a third session being appended to one of two existing copies, splitting
    # the history further.
    #
    # The condition is "does any file already claim this id somewhere other
    # than where I am about to write", NOT "are there several files". A
    # second review found the difference: with the project's ONLY handoff
    # stranded in the wrong status folder there was exactly one claimant, so
    # a count-based gate let this write create a fresh file at the canonical
    # path — manufacturing the duplicate it exists to prevent. Checking the
    # id those files claim, rather than the path this call computed, is also
    # the only way to see a copy stranded in another status folder at all.
    #
    # Local import: update.py has no reason to import this module back, so
    # this cannot become a cycle.
    from .update import (AmbiguousNoteIdError, MISSING_ID_MESSAGE,
                         audit_ambiguous_id, find_note_paths)

    handoff_id = f"handoff-{entry.id}"
    stray = [p for p in find_note_paths(config, handoff_id) if p != path]
    if stray:
        # Same split as everywhere else: the caller is told nothing about the
        # files (one of them can belong to another principal), the operator's
        # 0600 audit log gets the detail.
        audit_ambiguous_id(config, handoff_id, stray + [path] if path.exists() else stray,
                            config.acting_principal)
        if not visibility.visible_note_paths(config, config.acting_principal, handoff_id):
            raise HandoffError(MISSING_ID_MESSAGE.format(note_id=handoff_id))
        raise AmbiguousNoteIdError(
            f"the handoff for '{entry.id}' already exists somewhere other than the "
            "location its current project status resolves to, so writing here would "
            "create a second copy under one id and split its history. Nothing was "
            "written. `brain project update-status` moves a handoff with its record, "
            "and `brain doctor` (handoff_in_wrong_status_folder, duplicate_ids) reports "
            "what needs reconciling; the details are in the server's own audit log."
        )

    new_section = _render_session(sections, today)

    if path.exists():
        text = path.read_text(encoding="utf-8")
        if "\n---\n" in text[3:]:
            # Split off frontmatter, keep it (refresh `updated` date only),
            # prepend the new session under the title.
            head, _, body = text.partition("\n---\n")
            fm = head + "\n---\n"

            principal_id = config.acting_principal
            existing_meta = frontmatter.parse_text(fm + "\n(body omitted)\n", path).meta
            if not visibility.can_view(config, principal_id, existing_meta):
                raise HandoffError(MISSING_ID_MESSAGE.format(note_id=handoff_id))
            if not visibility.is_owner(config, principal_id, existing_meta):
                current_owner, _ = visibility.owner_and_audience(existing_meta)
                audit.log_event(config, event="note.write.denied", principal_id=principal_id,
                                 **audit.caller_provenance(config),
                                 detail=f"id=handoff-{entry.id} owner={current_owner}")
                raise HandoffError(
                    f"only '{current_owner}' (this handoff's current owner) may add a new "
                    f"session to it — '{principal_id}' is not permitted"
                )

            fm = _touch_updated(fm, today)
            title_line, _, rest = body.lstrip("\n").partition("\n")
            new_text = fm + "\n" + title_line + "\n\n" + new_section + "\n" + rest.lstrip("\n")
        else:
            new_text = _frontmatter(config, entry.id, entry, today, source, audience) + f"\n# Handoff — {entry.name}\n\n" + new_section + "\n" + text
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        new_text = _frontmatter(config, entry.id, entry, today, source, audience) + f"\n# Handoff — {entry.name}\n\n" + new_section

    from . import writepolicy, links
    old_text = path.read_text(encoding="utf-8") if path.exists() else ""
    if old_text and "\n---\n" in old_text[3:]:
        previous_body = frontmatter.parse_text(old_text, path).body
        previous_sessions = previous_body.lstrip("\n").partition("\n")[2].lstrip("\n")
        if previous_sessions:
            new_body = frontmatter.parse_text(new_text, path).body
            size = len(previous_sessions)
            if (not new_body.endswith(previous_sessions) or
                    links.code_mask(previous_body)[-size:] != links.code_mask(new_body)[-size:]):
                raise writepolicy.WritePolicyError(
                    "a new handoff session must not change or hide previous sessions", reason="history_changed")
    writepolicy.refuse_unsafe_body(old_text, new_text)
    path.write_text(new_text, encoding="utf-8")
    writepolicy.warn_unresolved_markdown(config, path, old_text, new_text)
    indexer.index_note(config, path)
    audit.log_event(config, event="note.write", principal_id=config.acting_principal,
                     **audit.caller_provenance(config),
                     detail=f"id=handoff-{entry.id}")
    return path


def _touch_updated(frontmatter_block: str, today: str) -> str:
    lines = frontmatter_block.splitlines()
    out = []
    for line in lines:
        if line.startswith("updated:"):
            out.append(f"updated: {today}")
        else:
            out.append(line)
    return "\n".join(out) + "\n"


def _handoff_visible(config: Config, principal_id: str, path: Path) -> bool:
    """Stage 2: a handoff's visibility comes from its OWN frontmatter,
    read live — not inherited from its parent project. Pre-migration (or
    any handoff missing the field) falls back to the same default as
    every other record, via visibility.can_view's own missing-owner
    handling."""
    if not frontmatter.is_memory_path(path, config.brain_root) or not path.exists():
        return False
    try:
        note = frontmatter.parse_file(path)
    except frontmatter.FrontmatterError:
        return False
    return visibility.can_view_note(config, principal_id, note)


def read_latest(config: Config, project_id: str, principal_id: str | None = None) -> str | None:
    """Just the most recent session's section text, for /resume."""
    if principal_id is None:
        principal_id = config.acting_principal
    path = handoff_path(config, project_id)
    if not _handoff_visible(config, principal_id, path):
        return None
    text = path.read_text(encoding="utf-8")
    _, _, body = text.partition("\n---\n")
    if not body:
        return None
    _, _, after_title = body.lstrip("\n").partition("\n")
    marker = "\n## Session "
    first = after_title.find("## Session ")
    if first == -1:
        return None
    rest = after_title[first:]
    next_marker = rest.find(marker, len(marker))
    return rest if next_marker == -1 else rest[:next_marker]


def has_handoff(config: Config, project_id: str, principal_id: str | None = None) -> bool:
    if principal_id is None:
        principal_id = config.acting_principal
    return _handoff_visible(config, principal_id, handoff_path(config, project_id))


def list_projects_with_handoffs(config: Config, principal_id: str | None = None) -> list[str]:
    if principal_id is None:
        principal_id = config.acting_principal
    return [e.id for e in load_registry(config)
            if _handoff_visible(config, principal_id, handoff_path(config, e.id))]
