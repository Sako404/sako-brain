"""Create (and supersede) decision records.

Extracted from what the `/decision` skill already does today via direct
`Write`/`Edit` on `40_DECISIONS/decision-<date>-<slug>.md`, following the
`80_TEMPLATES/decision.md` shape exactly — this is the same business logic,
not a new design, so a skill migrated onto it produces byte-identical
records to what a human following the skill by hand would write.
"""
from __future__ import annotations

import datetime as dt
from pathlib import Path

from . import audit
from . import frontmatter
from . import indexer
from . import visibility
from .capture import slugify
from .paths import Config
from .update import resolve_write_target

SUPERSEDED_MARKER = "## Superseded by"


class DecisionError(ValueError):
    """A decision create/supersede request that cannot be applied safely."""


def create_decision(config: Config, title: str, context: str = "", options: str = "",
                     decision: str = "", reasoning: str = "", consequences: str = "",
                     status: str = "proposed", people: list[str] | None = None,
                     projects: list[str] | None = None, tags: list[str] | None = None,
                     sensitivity: str = "normal", source: str = "", source_date: str = "",
                     confidence: str = "fact", supersedes: str | None = None,
                     date: str | None = None, audience: list[str] | None = None) -> Path:
    # Same lock as update_memory: marking the old decision superseded is a
    # read-modify-write of an existing record, and a concurrent append to it
    # would otherwise be overwritten.
    from .projectops import project_write_lock

    with project_write_lock(config):
        return _create_decision_locked(
            config, title, context, options, decision, reasoning, consequences, status,
            people, projects, tags, sensitivity, source, source_date, confidence,
            supersedes, date, audience,
        )


def _create_decision_locked(config: Config, title, context, options, decision, reasoning,
                            consequences, status, people, projects, tags, sensitivity,
                            source, source_date, confidence, supersedes, date,
                            audience) -> Path:
    """`create_decision`'s body, under the write lock. Never call directly."""
    allowed = config.vocabulary.statuses_for("decision")
    if allowed and status not in allowed:
        raise DecisionError(f"status must be one of {allowed}")

    old_path = None
    if supersedes:
        # Marking the superseded record is a WRITE to it, so it goes through
        # the strict resolver: an ambiguous id must not have one of its
        # copies silently stamped `superseded` while the other stays open.
        try:
            old_path = resolve_write_target(config, supersedes)
        except FileNotFoundError:
            raise DecisionError(f"supersedes target '{supersedes}' not found") from None
        principal_id = config.acting_principal
        old_note = frontmatter.parse_file(old_path)
        if old_note.type != "decision":
            raise DecisionError("supersedes target must be a decision record")
        if not visibility.is_owner(config, principal_id, old_note.meta):
            current_owner, _ = visibility.owner_and_audience(old_note.meta)
            audit.log_event(config, event="note.write.denied", principal_id=principal_id,
                             **audit.caller_provenance(config),
                             detail=f"id={supersedes} owner={current_owner}")
            raise DecisionError(
                f"only '{current_owner}' (the owner of '{supersedes}') may mark it superseded "
                f"— '{principal_id}' is not permitted"
            )

    today = date or dt.date.today().isoformat()
    slug = slugify(title)
    note_id = f"decision-{today}-{slug}"
    dest = config.dir_for("decisions") / f"{note_id}.md"
    if not frontmatter.is_memory_path(dest, config.brain_root):
        raise DecisionError("ordinary memory cannot target protected or outside-vault paths")
    if dest.exists():
        raise DecisionError(f"{dest} already exists")

    meta = {
        "id": note_id, "type": "decision", "status": status,
        "created": today, "updated": today,
        "people": people or [], "projects": projects or [], "tags": tags or [],
        "sensitivity": sensitivity, "source": source, "source_date": source_date,
        "confidence": confidence, "supersedes": supersedes or "", "aliases": [],
        "owner_principal": visibility.id_to_ref(config.acting_principal),
        "audience": audience or [],
    }
    body = (
        f"# Decision: {title}\n\n"
        f"## Context\n\n{context}\n\n"
        f"## Options considered\n\n{options}\n\n"
        f"## Decision\n\n{decision}\n\n"
        f"## Reasoning\n\n{reasoning}\n\n"
        f"## Consequences\n\n{consequences}\n\n"
        f"{SUPERSEDED_MARKER}\n\n"
        "<!-- link a newer decision-<id> here if this one is later superseded; "
        "never edit history in place -->\n"
    )
    note = frontmatter.Note(path=dest, meta=meta, body=body)
    from . import writepolicy
    writepolicy.refuse_unsafe_body("", body)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(frontmatter.render(note), encoding="utf-8")
    writepolicy.warn_unresolved_markdown(config, dest, "", body)

    if old_path is not None:
        _mark_superseded(old_path, note_id)
        indexer.index_note(config, old_path)

    indexer.index_note(config, dest)
    audit.log_event(config, event="note.write", principal_id=config.acting_principal,
                     **audit.caller_provenance(config),
                     detail=f"id={note_id}")
    return dest


def created_id(path: Path) -> str:
    """The id of the decision just written at `path`, read back from its own
    frontmatter — what a caller links to."""
    return str(frontmatter.parse_file(path).id)


def _mark_superseded(old_path: Path, new_id: str) -> None:
    """Set the old record's status and link forward — never touch the rest
    of its body: history stays intact. Shared by decisions and timeline
    events."""
    note = frontmatter.parse_file(old_path)
    note.meta["status"] = "superseded"
    note.meta["updated"] = dt.date.today().isoformat()

    link_line = f"\nSuperseded by [[{new_id}]].\n"
    idx = note.body.find(SUPERSEDED_MARKER)
    if idx == -1:
        note.body = note.body.rstrip("\n") + f"\n\n{SUPERSEDED_MARKER}\n{link_line}"
    else:
        after = idx + len(SUPERSEDED_MARKER)
        note.body = note.body[:after] + "\n" + link_line + note.body[after:].lstrip("\n")

    old_path.write_text(frontmatter.render(note), encoding="utf-8")
