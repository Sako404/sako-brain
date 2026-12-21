"""Backlog reconciliation: is a backlog document still in step with what it
routes from?

A backlog document (tag `backlog`, e.g. `_next-actions.md`) summarises open
work that lives elsewhere. Until 0.28.0 `brain state` called it stale
whenever any handoff was newer than the document's `updated` date, so every
session's handoff raised the flag, whether or not it changed anything open,
and any later write to the document cleared it, whether or not anyone had
looked (decision-2026-12-13-next-actions-stale-rule-..., option c).

Now a reconciliation is recorded explicitly, by `brain backlog reconcile`,
together with what was reconciled: a fingerprint of every input the backlog
summarises. `brain state` compares those fingerprints with the vault as it
is now:

- VERIFIED: nothing the backlog summarises has changed since the
  reconciliation.
- NEEDS_RECONCILIATION: something it summarises has changed; `changes`
  names which records (ids only).
- UNKNOWN: the comparison could not be made (unreadable record, damaged
  reconciliation data). Never reported as in step.

The inputs, and only these, because they are what a backlog item is made of:

- handoffs: the latest session's "Unresolved issues" and "Next logical
  action". What a session did or how it left the code does not count.
- project records: the "Next actions" and "Problems / limitations" sections.
- decisions still open (status `proposed`, which includes every [TASK] and
  open security item), and a decision leaving that state.

Content is reduced to a short hash; restricted records contribute only their
`updated` date, the same rule the old date comparison followed. An input
that is empty (no next action, no open problem) is left out, so a new
project or a handoff with nothing open never counts as a change.

Deterministic and read-only, except `reconcile`, which writes through
`update.update_memory` under the vault's write lock.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import re

from . import frontmatter
from .paths import Config

VERIFIED = "VERIFIED"
NEEDS_RECONCILIATION = "NEEDS_RECONCILIATION"
UNKNOWN = "UNKNOWN"

RECONCILED_THROUGH = "reconciled_through"
RECONCILED_INPUTS = "reconciled_inputs"
KINDS = ("handoffs", "projects", "decisions")

HANDOFF_SECTIONS = ("Unresolved issues", "Next logical action")
PROJECT_SECTIONS = ("Next actions", "Problems / limitations")
# What handoff.py writes for a field the session left empty.
PLACEHOLDERS = {"(none noted)", "(not noted)"}


class BacklogError(ValueError):
    pass


def _normalise(text: str) -> str:
    text = re.sub(r"\s+", " ", text or "").strip()
    return "" if text in PLACEHOLDERS else text


def _fingerprint(parts: list[str]) -> str | None:
    parts = [_normalise(p) for p in parts]
    if not any(parts):
        return None
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False).encode("utf-8")).hexdigest()[:16]


def _blocks(text: str, level: str) -> dict[str, str]:
    """Heading -> content for every `<level> heading` block in `text`; a
    block runs to the next heading of the same or a higher level."""
    out: dict[str, str] = {}
    current = None
    buf: list[str] = []
    stop = tuple("#" * n + " " for n in range(1, len(level) + 1))
    for line in text.splitlines():
        if line.startswith(level + " "):
            if current is not None:
                out.setdefault(current, "\n".join(buf))
            current, buf = line[len(level) + 1:].strip(), []
        elif current is not None and line.startswith(stop):
            out.setdefault(current, "\n".join(buf))
            current, buf = None, []
        elif current is not None:
            buf.append(line)
    if current is not None:
        out.setdefault(current, "\n".join(buf))
    return out


def latest_session(body: str) -> str:
    """The newest `## Session` block of a handoff (handoff.py prepends)."""
    start = body.find("## Session ")
    if start == -1:
        return ""
    rest = body[start:]
    nxt = rest.find("\n## Session ", 1)
    return rest if nxt == -1 else rest[:nxt]


def _handoff_parts(body: str) -> list[str]:
    blocks = _blocks(latest_session(body), "###")
    return [blocks.get(name, "") for name in HANDOFF_SECTIONS]


def _project_parts(body: str) -> list[str]:
    blocks = _blocks(body, "##")
    return [blocks.get(name, "") for name in PROJECT_SECTIONS]


def current_inputs(config: Config) -> dict:
    """Fingerprints of everything a backlog summarises, read from the index
    and the notes themselves. Raises on an unreadable index or note: a
    caller must report that as UNKNOWN, never as in step."""
    from .handoff import HANDOFF_TAG
    from .indexer import connect

    conn = connect(config)
    try:
        rows = conn.execute(
            "SELECT id, type, status, path, updated, sensitivity, tags FROM notes "
            "WHERE type IN ('project', 'decision') "
            "OR ',' || tags || ',' LIKE '%,' || ? || ',%' ORDER BY id", (HANDOFF_TAG,),
        ).fetchall()
    finally:
        conn.close()

    inputs: dict[str, dict[str, str]] = {kind: {} for kind in KINDS}
    for row in rows:
        tags = (row["tags"] or "").split(",")
        if HANDOFF_TAG in tags:
            kind, parts_of = "handoffs", _handoff_parts
        elif row["type"] == "project":
            kind, parts_of = "projects", _project_parts
        elif row["type"] == "decision" and row["status"] == "proposed":
            kind, parts_of = "decisions", lambda body: [body]
        else:
            continue
        if (row["sensitivity"] or "normal") == "restricted":
            inputs[kind][row["id"]] = f"restricted:{row['updated'] or ''}"
            continue
        note = frontmatter.parse_file(config.brain_root / row["path"])
        value = _fingerprint(parts_of(note.body))
        if value is not None:
            inputs[kind][row["id"]] = value
    return inputs


def compare(stored, current: dict) -> tuple[str, list[str]]:
    """(status, changes) for a document's stored `reconciled_inputs` against
    `current_inputs()`. `changes` holds `<kind>:<id>` entries only."""
    if not isinstance(stored, dict) or not all(isinstance(stored.get(k, {}), dict) for k in KINDS):
        return UNKNOWN, []
    changes = []
    for kind in KINDS:
        old, new = stored.get(kind) or {}, current.get(kind) or {}
        for key in sorted(set(old) | set(new)):
            if old.get(key) != new.get(key):
                changes.append(f"{kind[:-1]}:{key}")
    return (NEEDS_RECONCILIATION if changes else VERIFIED), changes


def assess(config: Config, meta: dict, updated, newest_handoff, current: dict | None,
           current_error: str | None) -> dict:
    """The status fields `brain state` adds to one backlog entry. A document
    never reconciled keeps the earlier rule (older than the newest handoff),
    marked `basis: updated_date`, so existing vaults behave as before until
    their first reconciliation."""
    through = str(meta.get(RECONCILED_THROUGH) or "")
    stored = meta.get(RECONCILED_INPUTS)
    if stored is None:
        stale = bool(newest_handoff and (updated is None or updated < newest_handoff))
        status = NEEDS_RECONCILIATION if stale else VERIFIED
        return {"status": status, "basis": "updated_date", "reconciled_through": through,
                "changes": []}
    if current is None:
        return {"status": UNKNOWN, "basis": "reconciliation", "reconciled_through": through,
                "changes": [], "error": current_error or "inputs could not be read"}
    status, changes = compare(stored, current)
    entry = {"status": status, "basis": "reconciliation", "reconciled_through": through,
             "changes": changes}
    if status == UNKNOWN:
        entry["error"] = "stored reconciliation data is damaged"
    return entry


def reconcile(config: Config, note_id: str, principal_id: str | None = None) -> dict:
    """Record that `note_id` (a current backlog document) has been checked
    against everything it summarises, as it stands now. The caller states
    that by running this after reviewing the document; the fingerprints make
    the claim exact: any later change to an input shows up again.

    Returns {"path", "reconciled_through", "inputs": counts, "changes":
    what this reconciliation took in, relative to the previous one}."""
    from .projectops import project_write_lock
    from .update import _update_memory_locked, resolve_write_target

    with project_write_lock(config):
        path = resolve_write_target(config, note_id, principal_id or config.acting_principal,
                                    denial_event="note.write.denied")
        note = frontmatter.parse_file(path)
        tags = note.meta.get("tags") or []
        if "backlog" not in tags or note.meta.get("type") != "document" \
                or note.meta.get("status") != "current":
            raise BacklogError(f"{note_id} is not a current backlog document "
                               "(type document, status current, tag backlog); nothing was modified")
        current = current_inputs(config)
        previous = note.meta.get(RECONCILED_INPUTS)
        _, taken_in = compare(previous, current) if previous is not None else (None, [])
        through = dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()
        _update_memory_locked(config, note_id,
                              {RECONCILED_THROUGH: through, RECONCILED_INPUTS: current},
                              None, principal_id)
    return {"path": str(path), "reconciled_through": through,
            "inputs": {kind: len(current[kind]) for kind in KINDS},
            "changes": taken_in, "first": previous is None}
