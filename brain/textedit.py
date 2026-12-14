"""Exact text replacement inside one note's body — the only way to change
existing body text in place. Shared by `brain edit` (CLI) and the
`replace_text` MCP tool; neither has logic of its own.

Every other write path appends. This one rewrites, so it is narrow on
purpose:

* The caller names the exact text to replace, and by default it must occur
  exactly once in the body. The frontmatter is never searched. Its bytes are
  carried over unchanged except for the `updated` date, which a substantive
  edit sets to today and a technical correction leaves alone (decision
  2026-12-13: a reader can trust `updated` to mean the content changed).
* `if_match` (sha256 of the whole file as last read) is mandatory for a
  real write and is checked under the vault write lock, so two editors can
  never both apply a change computed from the same old text. A dry run
  needs no hash and returns the current one together with the diff.
* Only the record's owner may edit it (the same resolver and owner check as
  update_memory), and an id claimed by two files is refused.
* History is protected. A handoff, a timeline event, or text inside a
  record's `## Archive` section is a record of what was written at the time
  and changes only as a *technical correction*. A technical correction is
  an administrative operation: it is accepted only from a shell on the
  vault's own machine (commandpolicy refuses the flag over SSH, the MCP
  tool does not offer it, and this module refuses it whenever a caller
  transport is set). It may add or remove backticks and nothing else, and
  the note as a whole must keep its links and its code formatting outside
  the edited text (see _technical_change_problem).
* Link targets are judged on what the edit adds (brain.links): it may not
  introduce an invalid link, and a pre-existing one elsewhere never blocks
  it. Well-formed links to notes the caller cannot see are allowed and
  returned as warnings.
* Managed project sections use project section-update, which archives the
  previous text and maintains its dates; this operation cannot replace them.
* A durable audit `.started` record precedes the atomic file replace (temp
  file, fsync, rename), followed by `.completed`. Both share an operation id
  and before/after hash prefixes. A caught failure records `.failed` with
  outcome=unchanged/applied/unknown. Process death can leave only `.started`:
  this is unresolved, NOT success or failure. Compare the current file with
  the recorded hashes; a match to neither needs operator review, never an
  automatic retry or rollback. A confirmation-log failure after replacement
  returns applied=true with a warning. Index failures are also reported.
* Reversal: the inverse edit with the after-hash as if_match — refused where
  it would restore an invalid link. A three-way merge can prepare a rollback
  proposal preserving unrelated changes, but is not an authorised write path.
  Restoring invalid text or history needs a separately approved recovery
  procedure; never bypass write policy by writing merged bytes directly.
"""
from __future__ import annotations

import datetime as dt
import difflib
import hashlib
import os
import re
import tempfile
import uuid
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from . import audit, frontmatter, indexer, visibility
from . import links as links_mod
from . import writepolicy
from .paths import Config
from .update import UpdateError, resolve_write_target

ARCHIVE_HEADING = links_mod.ARCHIVE_HEADING
REASON_CODE_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")
_UPDATED_LINE_RE = re.compile(r"(?m)^updated:[^\r\n]*")


class TextEditError(UpdateError):
    """An edit that cannot be applied as asked. Nothing was modified."""


@dataclass
class EditResult:
    note_id: str
    path: Path
    applied: bool
    before_sha256: str
    after_sha256: str
    occurrences: int
    protected: bool
    diff: str
    warnings: list[str] = field(default_factory=list)
    technical: bool = False
    index_updated: bool = False


def result_payload(config: Config, result: "EditResult", *, dry_run: bool) -> dict:
    """The one result shape of `brain edit --json` and the replace_text tool."""
    return {
        "id": result.note_id,
        "path": str(result.path.relative_to(config.brain_root)),
        "applied": result.applied, "dry_run": dry_run,
        "before_sha256": result.before_sha256, "after_sha256": result.after_sha256,
        "occurrences": result.occurrences, "protected": result.protected,
        "technical_correction": result.technical,
        "index_updated": result.index_updated,
        "warnings": result.warnings, "diff": result.diff,
    }


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _split_raw(raw: str, path: Path) -> tuple[str, str]:
    """(frontmatter_prefix, body) of the raw file text, where
    frontmatter_prefix is every byte up to the body exactly as stored.
    Mirrors frontmatter.parse_text's own boundary."""
    note = frontmatter.parse_text(raw, path)  # validates the frontmatter
    if not raw.endswith(note.body):
        raise TextEditError(f"'{path.name}': cannot locate the body unambiguously. Nothing was modified.")
    return raw[: len(raw) - len(note.body)], note.body


def _occurrences(body: str, text: str) -> list[int]:
    out, i = [], body.find(text)
    while i != -1:
        out.append(i)
        i = body.find(text, i + len(text))
    return out


def _technical_change_problem(body: str, new_body: str, starts: list[int],
                              old_text: str, new_text: str) -> str | None:
    """Why this edit is not a purely technical correction, or None. A
    technical correction adds or removes code formatting and nothing else:

    1. old and new text are equal once backticks are removed (no word, no
       escape, no link target changes);
    2. the note as a whole gains no link and changes no link target — the
       links after are a sub-multiset of the links before;
    3. every character outside the replaced text keeps its code / not-code
       status, so a new backtick cannot pair with one elsewhere on the line
       and change how the rest of the note renders."""
    if old_text.replace("`", "") != new_text.replace("`", ""):
        return "it may add or remove backticks only; the text itself must stay the same"
    before = Counter((link.kind, link.target) for link in links_mod.iter_links(body))
    after = Counter((link.kind, link.target) for link in links_mod.iter_links(new_body))
    if after - before:
        return "it would add or retarget a link"
    mask_before = links_mod.code_mask(body)
    mask_after = links_mod.code_mask(new_body)
    delta = len(new_text) - len(old_text)
    edges = [0] + [st + len(old_text) for st in starts]
    ends = starts + [len(body)]
    for k, (a, b) in enumerate(zip(edges, ends)):
        shift = k * delta
        if mask_before[a:b] != mask_after[a + shift:b + shift]:
            return "it would change the code formatting of text outside the edit"
    return None


def _bump_updated(prefix: str) -> str:
    """The frontmatter bytes with `updated` set to today, or unchanged when
    the note has no `updated` line (the prefix is never re-serialised)."""
    today = dt.date.today().isoformat()
    if len(_UPDATED_LINE_RE.findall(prefix)) != 1:
        return prefix
    return _UPDATED_LINE_RE.sub(f"updated: '{today}'", prefix, count=1)


def _atomic_write(path: Path, text: str) -> None:
    mode = path.stat().st_mode & 0o7777
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise
    try:
        dir_fd = os.open(path.parent, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(dir_fd)
    except OSError:
        pass
    finally:
        os.close(dir_fd)


def replace_text(config: Config, note_id: str, old_text: str, new_text: str, *,
                 if_match: str | None = None, dry_run: bool = False, expected_count: int = 1,
                 technical_correction: str | None = None,
                 confirm_restricted: bool = False,
                 principal_id: str | None = None) -> EditResult:
    """Replace `old_text` with `new_text` in the body of note `note_id`.
    See the module docstring for every rule. Raises TextEditError,
    FileNotFoundError, UpdateError or writepolicy.WritePolicyError; on any
    of them nothing was modified."""
    from .projectops import project_write_lock

    if not old_text:
        raise TextEditError("old text must not be empty. Nothing was modified.")
    if old_text == new_text:
        raise TextEditError("old and new text are identical. Nothing was modified.")
    if expected_count < 1:
        raise TextEditError("expected count must be 1 or more. Nothing was modified.")
    if technical_correction is not None and not REASON_CODE_RE.match(technical_correction):
        raise TextEditError(
            "a technical correction needs a short reason code: lowercase letters, digits and "
            "hyphens, at most 40 characters (e.g. 'escape-link-example'). Nothing was modified.")
    if technical_correction is not None and config.caller_transport:
        raise writepolicy.WritePolicyError(
            "a technical correction is a host-local administrative operation: run `brain edit "
            "--technical-correction` in a shell on the vault's own machine. Nothing was modified.",
            reason="technical_correction_not_local")
    if not dry_run and not if_match:
        raise TextEditError(
            "if_match is required: pass the sha256 of the note as last read (a dry run "
            "returns it). Nothing was modified.")
    if principal_id is None:
        principal_id = config.acting_principal
    with project_write_lock(config):
        path = resolve_write_target(config, note_id, principal_id)
        try:
            raw = path.read_bytes().decode("utf-8")  # bytes as stored: no newline translation
        except UnicodeDecodeError:
            raise TextEditError("the note is not valid UTF-8 text. Nothing was modified.") from None
        before_hash = sha256_text(raw)
        note = frontmatter.parse_text(raw, path)
        if not visibility.is_owner(config, principal_id, note.meta):
            current_owner, _ = visibility.owner_and_audience(note.meta)
            audit.log_event(config, event="note.write.denied", principal_id=principal_id,
                            **audit.caller_provenance(config),
                            detail=f"id={note_id} owner={current_owner}")
            raise UpdateError(
                f"only '{current_owner}' (this record's current owner) may modify it "
                f"— '{principal_id}' is not permitted")
        # A restricted record is changed only with the same explicit
        # confirmation (and, remotely, the brain.restricted scope) as any
        # other restricted write.
        writepolicy.require_restricted_confirmation(
            config, principal_id, str(note.meta.get("sensitivity") or "normal"), confirm_restricted)
        if if_match and if_match != before_hash:
            raise TextEditError(
                f"the note changed since it was last read (expected {if_match}, current "
                f"{before_hash}) — re-read it and retry. Nothing was modified.")

        prefix, body = _split_raw(raw, path)
        count = len(_occurrences(body, old_text))
        if count != expected_count:
            raise TextEditError(
                f"old text occurs {count} time(s) in the body, expected {expected_count} — "
                "include more surrounding text to make it unique. Nothing was modified.")

        starts = _occurrences(body, old_text)
        in_archive = any(st < end and st + len(old_text) > start
                         for start, end in links_mod.archive_spans(body) for st in starts)
        protected = writepolicy.is_history_record(note) or in_archive

        # 6: a project's title is its registry name; changing it here would
        # leave the two disagreeing (update_memory refuses the same thing).
        project_record = writepolicy.is_project_record(config, note)
        if project_record:
            title_m = re.search(r"(?m)^# .*$", body)
            if title_m and any(st < title_m.end() and st + len(old_text) > title_m.start()
                               for st in starts):
                raise TextEditError(
                    "a project's title is its name, kept in sync with the registry; change it "
                    "with `brain project update --name`. Nothing was modified.")
        technical = technical_correction is not None
        if protected and not technical:
            raise TextEditError(
                "this text is history (a handoff, a timeline event, or a record's Archive "
                "section) and is not edited in place. Nothing was modified.")
        new_body = body.replace(old_text, new_text)
        # The two checks above look at where the edit is in the body before
        # it; these look at the result, so an edit that ends exactly at a
        # protected boundary cannot change what is protected.
        if project_record:
            title_after = re.search(r"(?m)^# .*$", new_body)
            if (title_m.group(0) if title_m else None) != (title_after.group(0) if title_after else None):
                raise TextEditError(
                    "a project's title is its name, kept in sync with the registry; change it "
                    "with `brain project update --name`. Nothing was modified.")
        if not technical:
            try:
                writepolicy.refuse_history_change(body, new_body)
            except writepolicy.WritePolicyError:
                raise TextEditError(
                    "this edit would change or hide a record's Archive section, which is history "
                    "and is not edited in place. Nothing was modified.") from None
        if technical:
            problem = _technical_change_problem(body, new_body, starts, old_text, new_text)
            if problem:
                raise TextEditError(f"not a technical correction: {problem}. Nothing was modified.")
        writepolicy.refuse_introduced_secrets(body, new_body)
        writepolicy.refuse_introduced_invalid_links(body, new_body)
        if project_record:
            try:
                writepolicy.refuse_managed_sections_change(body, new_body)
            except writepolicy.WritePolicyError as exc:
                raise TextEditError(str(exc) + ". Nothing was modified.") from None
        warnings = writepolicy.unresolved_link_warnings(config, principal_id, path, body, new_body)
        after_raw = (prefix if technical else _bump_updated(prefix)) + new_body
        after_hash = sha256_text(after_raw)
        diff = "".join(difflib.unified_diff(
            body.splitlines(keepends=True), new_body.splitlines(keepends=True),
            fromfile=f"{note_id} (before)", tofile=f"{note_id} (after)"))
        result = EditResult(note_id=note_id, path=path, applied=False,
                            before_sha256=before_hash, after_sha256=after_hash,
                            occurrences=count, protected=protected, diff=diff,
                            warnings=warnings, technical=technical)
        if dry_run:
            return result

        # Fixed-length fields first: the audit line cuts detail at 200
        # characters, and an id can be long.
        detail = f"before={before_hash[:16]} after={after_hash[:16]} count={count} op={uuid.uuid4().hex}"
        event = "note.text_replace"
        if technical:
            event = "note.technical_correction"
            detail += f" reason={technical_correction}"
        detail += f" id={note_id}"
        try:
            # Before the file changes: an edit that cannot be audited is not made.
            audit.log_event(config, event=event + ".started", principal_id=principal_id,
                            **audit.caller_provenance(config), detail=detail, strict=True)
        except OSError as exc:
            raise TextEditError(
                f"the audit log could not be written ({exc.__class__.__name__}). "
                "Nothing was modified.") from None
        try:
            _atomic_write(path, after_raw)
        except BaseException:
            # An exception can occur after rename too. Never equate failure with
            # an unchanged file; a pending started event after process death is
            # classified by comparing the file to its before/after hashes.
            try:
                actual = hashlib.sha256(path.read_bytes()).hexdigest()
                outcome = "applied" if actual == after_hash else "unchanged" if actual == before_hash else "unknown"
            except OSError:
                outcome = "unknown"
            audit.log_event(config, event=event + ".failed", principal_id=principal_id,
                            **audit.caller_provenance(config), detail=f"outcome={outcome} {detail}")
            raise
        result.applied = True
        try:
            audit.log_event(config, event=event + ".completed", principal_id=principal_id,
                            **audit.caller_provenance(config), detail=detail, strict=True)
        except OSError:
            # The file is already committed. Do not claim refusal or retry the edit.
            audit.log_event(config, event=event + ".failed", principal_id=principal_id,
                            **audit.caller_provenance(config),
                            detail=f"outcome=applied phase=confirmation {detail}")
            result.warnings.append("the note was changed, but audit completion could not be "
                                   "confirmed; inspect the started event and file hashes before retrying")
        try:
            indexer.index_note(config, path)
            result.index_updated = True
        except Exception:  # noqa: BLE001 — the note is written; only the cache is behind
            result.warnings.append(
                "the note is correct, but the search index could not be updated — run `brain index`")
        return result


def _resolves(config: Config, link: links_mod.Link, path: Path,
              ids: set[str], visible_paths: set[Path]) -> bool:
    """Whether a link points at a note the caller can see. A Markdown target
    is resolved purely as a path: nothing outside the vault, and nothing in
    it that is not a visible note, is ever looked up on disk — the answer
    must not tell a caller whether some file exists."""
    return writepolicy.link_resolves(config, link, path, ids, visible_paths)
