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

from . import frontmatter, visibility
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


def current_inputs(config: Config, principal_id: str) -> dict:
    """Fingerprints of everything a backlog summarises that `principal_id`
    may see, decided by visibility.can_view on each record's own live
    frontmatter (never the index), before anything about the record is
    read or kept. A record the principal cannot see contributes nothing,
    not even its id. Raises on an unreadable index or note: a caller must
    report that as UNKNOWN, never as in step."""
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
        note = frontmatter.parse_file(config.brain_root / row["path"])
        if not visibility.can_view_note(config, principal_id, note):
            continue
        if (row["sensitivity"] or "normal") == "restricted":
            inputs[kind][row["id"]] = f"restricted:{row['updated'] or ''}"
            continue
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


def _owner_if_private(meta: dict) -> str | None:
    """The owner of a backlog document that only its owner can read, else
    None. Reconciliation data names the records it covers, so it may live
    only in a document no one but the reconciling owner reads."""
    try:
        owner, audience = visibility.owner_and_audience(meta)
    except visibility.VisibilityError:
        return None
    return None if audience else owner


def _valid_through(value) -> bool:
    try:
        dt.datetime.fromisoformat(str(value))
    except ValueError:
        return False
    return bool(value)


def _valid_inputs(stored) -> bool:
    return isinstance(stored, dict) and all(
        isinstance(stored.get(k, {}), dict)
        and all(isinstance(i, str) and isinstance(v, str) for i, v in (stored.get(k) or {}).items())
        for k in KINDS)


def _unknown(through: str, error: str) -> dict:
    return {"status": UNKNOWN, "basis": "reconciliation", "reconciled_through": through,
            "changes": [], "error": error}


def assess(config: Config, meta: dict, updated, newest_handoff, current: dict | None,
           current_error: str | None, viewer: str | None = None,
           newest_unreadable_handoff=None) -> dict:
    """The status fields `brain state` adds to one backlog entry. A document
    with no reconciliation marker at all keeps the earlier rule (older than
    the newest handoff), marked `basis: updated_date`. Any marker present
    but incomplete or damaged (either field missing, null or malformed) is
    UNKNOWN, never the date rule and never VERIFIED. `current` must be
    current_inputs() for the document's owner. Changes are named only for
    records `viewer` (default: the acting principal) can see now; the rest
    are only counted."""
    through_raw = meta.get(RECONCILED_THROUGH)
    stored = meta.get(RECONCILED_INPUTS)
    if RECONCILED_THROUGH not in meta and RECONCILED_INPUTS not in meta:
        if newest_unreadable_handoff and (updated is None or updated < newest_unreadable_handoff):
            # A newer handoff exists but cannot be read: the date rule cannot
            # say whether it is the caller's. Not named (it may not be).
            return {"status": UNKNOWN, "basis": "updated_date", "reconciled_through": "",
                    "changes": [], "error": "a newer handoff could not be read"}
        stale = bool(newest_handoff and (updated is None or updated < newest_handoff))
        status = NEEDS_RECONCILIATION if stale else VERIFIED
        return {"status": status, "basis": "updated_date", "reconciled_through": "",
                "changes": []}
    through = str(through_raw or "")
    if not _valid_through(through_raw) or not _valid_inputs(stored):
        return _unknown(through, "stored reconciliation data is incomplete or damaged")
    if _owner_if_private(meta) is None:
        return _unknown(through, "reconciliation data in a shared backlog document is not used")
    if current is None:
        return _unknown(through, current_error or "inputs could not be read")
    status, changes = compare(stored, current)
    named, hidden = _visible_changes(config, viewer or config.acting_principal, changes)
    # What VERIFIED covers: everything the owner can see, nothing else. A
    # record that left the owner's view since is a change (counted), so it
    # can never hide behind VERIFIED.
    entry = {"status": status, "basis": "reconciliation", "reconciled_through": through,
             "changes": named, "covers_principal": _owner_if_private(meta)}
    if hidden:
        entry["changes_not_shown"] = hidden
    return entry


def _visible_changes(config: Config, principal_id: str, changes: list[str]) -> tuple[list[str], int]:
    """Split `<kind>:<id>` changes into those `principal_id` may see now
    (named) and a count of the rest (gone, or no longer visible)."""
    from .update import note_paths_snapshot

    named, hidden = [], 0
    if not changes:
        return named, hidden
    with note_paths_snapshot(config):      # one vault scan for the whole list, not one per change
        for change in changes:
            note_id = change.split(":", 1)[1]
            if visibility.visible_note_paths(config, principal_id, note_id):
                named.append(change)
            else:
                hidden += 1
    return named, hidden


def _checked_backlog_note(config: Config, note_id: str, principal_id: str):
    """(path, note) for a current backlog document the principal owns and
    no one else reads; refuses otherwise, before any input is read."""
    from .update import resolve_write_target

    path = resolve_write_target(config, note_id, principal_id, denial_event="note.write.denied")
    note = frontmatter.parse_file(path)
    tags = note.meta.get("tags") or []
    if "backlog" not in tags or note.meta.get("type") != "document" \
            or note.meta.get("status") != "current":
        raise BacklogError(f"{note_id} is not a current backlog document "
                           "(type document, status current, tag backlog); nothing was modified")
    # Only the owner reconciles, and only a document no one else reads may
    # hold the ids it covers.
    try:
        owner = visibility.is_owner(config, principal_id, note.meta)
    except visibility.VisibilityError:
        owner = False
    if not owner:
        raise BacklogError(f"only the owner of {note_id} can reconcile it; nothing was modified")
    if _owner_if_private(note.meta) is None:
        raise BacklogError(f"{note_id} is shared (audience set): reconciliation data would show "
                           "its readers records they may not see; nothing was modified")
    return path, note


def _read_inputs(config: Config, principal_id: str) -> dict:
    try:
        return current_inputs(config, principal_id)
    except Exception as exc:  # noqa: BLE001 — the detail may name a record the caller cannot see
        raise BacklogError(f"the inputs could not be read ({type(exc).__name__}); "
                           "nothing was modified. `brain doctor` (admin) shows which record.") from None


def inputs_digest(current: dict) -> str:
    """Short digest of everything a reconciliation would record. A dry run
    returns it; the agent path passes it back, so a record that changed
    again after it was read (even one already on the list) is refused."""
    return hashlib.sha256(json.dumps(current, sort_keys=True).encode()).hexdigest()[:16]


def pending(config: Config, note_id: str, principal_id: str | None = None) -> dict:
    """What reconciling `note_id` would take in, without writing anything:
    {"status", "changes", "first", "inputs_digest"} plus "changes_not_shown"
    when some changed records are no longer visible. Same checks as
    reconcile."""
    principal_id = principal_id or config.acting_principal
    _, note = _checked_backlog_note(config, note_id, principal_id)
    if RECONCILED_INPUTS not in note.meta and RECONCILED_THROUGH not in note.meta:
        return {"status": NEEDS_RECONCILIATION, "changes": [], "first": True}
    current = _read_inputs(config, principal_id)
    entry = assess(config, note.meta, None, None, current, None, viewer=principal_id)
    result = {"status": entry["status"], "changes": entry["changes"], "first": False,
              "inputs_digest": inputs_digest(current)}
    for key in ("changes_not_shown", "error"):
        if key in entry:
            result[key] = entry[key]
    return result


def reconcile(config: Config, note_id: str, principal_id: str | None = None,
              reviewed: list[str] | None = None, expected_digest: str | None = None) -> dict:
    """Record that `note_id` (a current backlog document) has been checked
    against everything it summarises, as it stands now. The caller states
    that by running this after reviewing the document; the fingerprints make
    the claim exact: any later change to an input shows up again.

    With `reviewed` (the MCP tool always passes it), the caller names the
    changed records it read and passes the dry run's `inputs_digest`; if
    the list is not exactly the current visible changes, the digest differs
    (anything changed since the dry run), a changed record is no longer
    visible, or there is no intact earlier reconciliation, nothing is
    written.

    Returns {"path", "reconciled_through", "inputs": counts, "changes":
    what this reconciliation took in, relative to the previous one}."""
    from .projectops import project_write_lock
    from .update import _update_memory_locked

    principal_id = principal_id or config.acting_principal
    with project_write_lock(config):
        path, note = _checked_backlog_note(config, note_id, principal_id)
        current = _read_inputs(config, principal_id)
        previous = note.meta.get(RECONCILED_INPUTS)
        _, taken_in = compare(previous, current) if previous is not None else (None, [])
        if reviewed is not None:
            # The agent path (MCP): only a real comparison with an earlier,
            # intact reconciliation can end in VERIFIED. A first one, or one
            # over damaged data, is the owner's own `brain backlog reconcile`
            # after reading the whole document.
            if previous is None or not _valid_inputs(previous) \
                    or not _valid_through(note.meta.get(RECONCILED_THROUGH)):
                raise BacklogError("there is no intact earlier reconciliation to compare with "
                                   "(first one, or damaged data): the owner runs `brain backlog "
                                   "reconcile` after reviewing the whole document; nothing was modified")
            if expected_digest != inputs_digest(current):
                raise BacklogError("the inputs changed since the dry run (or inputs_digest is missing): "
                                   "run the dry run again and review its changes; nothing was modified")
            named, hidden = _visible_changes(config, principal_id, taken_in)
            if hidden:
                raise BacklogError(f"{hidden} changed record(s) are deleted or no longer visible, so "
                                   "they cannot be reviewed here: the owner runs `brain backlog "
                                   "reconcile` after checking the document; nothing was modified")
            if sorted(set(reviewed)) != sorted(named):
                missing = sorted(set(named) - set(reviewed))
                extra = sorted(set(reviewed) - set(named))
                raise BacklogError(
                    "reviewed does not match the records changed since the last reconciliation"
                    f" (not reviewed: {missing or 'none'}; not changed: {extra or 'none'});"
                    " nothing was modified")
        through = dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()
        _update_memory_locked(config, note_id,
                              {RECONCILED_THROUGH: through, RECONCILED_INPUTS: current},
                              None, principal_id)
    named, hidden = _visible_changes(config, principal_id, taken_in)
    result = {"path": str(path), "reconciled_through": through,
              "inputs": {kind: len(current[kind]) for kind in KINDS},
              "changes": named, "first": previous is None}
    if hidden:
        result["changes_not_shown"] = hidden
    return result
