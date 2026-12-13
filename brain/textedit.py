"""Exact text replacement inside one note's body — the only way to change
existing body text in place. Shared by `brain edit` (CLI) and the
`replace_text` MCP tool; neither has logic of its own.

Every other write path appends. This one rewrites, so it is narrow on
purpose:

* The caller names the exact text to replace, and by default it must occur
  exactly once in the body. The frontmatter is never searched and never
  rewritten: its bytes are carried over unchanged, so id, owner, audience,
  sensitivity and dates stay exactly as they were.
* `if_match` (sha256 of the whole file as last read) is mandatory for a
  real write and is checked under the vault write lock, so two editors can
  never both apply a change computed from the same old text. A dry run
  needs no hash and returns the current one together with the diff.
* Only the record's owner may edit it (the same resolver and owner check as
  update_memory), and an id claimed by two files is refused.
* History is protected. A handoff, a timeline event, or text inside a
  record's `## Archive` section is a record of what was written at the time.
  Such text changes only as a *technical correction*: the caller must say so
  and give a short reason code, and the change must not alter what the text
  says — only escaping, code formatting and Markdown link targets may
  differ (see _meaning_preserved).
* Link targets are judged on what the edit adds (brain.links): it may not
  introduce an invalid link, and a pre-existing one elsewhere never blocks
  it. Well-formed links to notes that do not exist are allowed and returned
  as warnings.
* The file is replaced atomically (temp file in the same directory, fsync,
  rename), and every applied edit is audited with both hashes, so it can be
  reversed by the inverse edit; the vault's own git history covers the rest.
"""
from __future__ import annotations

import difflib
import hashlib
import os
import re
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from . import audit, frontmatter, indexer, visibility
from . import links as links_mod
from . import writepolicy
from .paths import Config
from .update import UpdateError, resolve_write_target

ARCHIVE_HEADING = "## Archive"
REASON_CODE_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")
_MD_LINK_TARGET_RE = re.compile(r"\]\([^)\n]*\)")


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


def _archive_span(body: str) -> tuple[int, int] | None:
    """(start, end) of the `## Archive` section — from its heading to the next
    level-2 heading or the end of the body — or None. Text after the section
    (e.g. a later `## Update`) is not history."""
    m = re.search(rf"(?m)^{re.escape(ARCHIVE_HEADING)}[ \t]*$", body)
    if not m:
        return None
    nxt = re.search(r"(?m)^## ", body[m.end():])
    return m.start(), (m.end() + nxt.start()) if nxt else len(body)


def _occurrences(body: str, text: str) -> list[int]:
    out, i = [], body.find(text)
    while i != -1:
        out.append(i)
        i = body.find(text, i + len(text))
    return out


def _is_history_record(note: frontmatter.Note) -> bool:
    note_id = str(note.id or "")
    tags = note.list_field("tags")
    return note.type == "event" or note_id.startswith("handoff-") or "handoff" in tags


def _normalise(text: str) -> str:
    """Text with the presentation-only parts removed: backticks, backslash
    escapes and Markdown link targets."""
    text = _MD_LINK_TARGET_RE.sub("]()", text)
    return text.replace("`", "").replace("\\", "")


def _meaning_preserved(old: str, new: str) -> bool:
    """A technical correction may change how text is marked up, never what
    it says: equal once backticks, escapes and Markdown link targets are set
    aside."""
    return _normalise(old) == _normalise(new)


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

        span = _archive_span(body)
        starts = _occurrences(body, old_text)
        in_archive = span is not None and any(
            st < span[1] and st + len(old_text) > span[0] for st in starts)
        protected = _is_history_record(note) or in_archive

        # 6: a project's title is its registry name; changing it here would
        # leave the two disagreeing (update_memory refuses the same thing).
        if note.type == "project":
            title_m = re.search(r"(?m)^# .*$", body)
            if title_m and any(st < title_m.end() and st + len(old_text) > title_m.start()
                               for st in starts):
                raise TextEditError(
                    "a project's title is its name, kept in sync with the registry; change it "
                    "with `brain project update --name`. Nothing was modified.")
        if protected:
            if technical_correction is None:
                raise TextEditError(
                    "this text is history (a handoff, a timeline event, or a record's Archive "
                    "section) and is not edited in place. A technical correction that leaves its "
                    "meaning unchanged needs an explicit reason code. Nothing was modified.")
            if not _meaning_preserved(old_text, new_text):
                raise TextEditError(
                    "a technical correction may change only escaping, code formatting and "
                    "Markdown link targets, not the words. Nothing was modified.")

        new_body = body.replace(old_text, new_text)
        writepolicy.refuse_introduced_secrets(body, new_body)
        writepolicy.refuse_introduced_invalid_links(body, new_body)
        ids, visible_paths = _visible_notes(config, principal_id)
        warnings = [f"link on body line {link.line} points at no note you can see"
                    for link in links_mod.introduced_links(body, new_body)
                    if not _resolves(config, link, path.resolve(), ids, visible_paths)]
        after_raw = prefix + new_body
        after_hash = sha256_text(after_raw)
        diff = "".join(difflib.unified_diff(
            body.splitlines(keepends=True), new_body.splitlines(keepends=True),
            fromfile=f"{note_id} (before)", tofile=f"{note_id} (after)"))
        result = EditResult(note_id=note_id, path=path, applied=False,
                            before_sha256=before_hash, after_sha256=after_hash,
                            occurrences=count, protected=protected, diff=diff,
                            warnings=warnings)
        if dry_run:
            return result

        _atomic_write(path, after_raw)
        indexer.index_note(config, path)
        detail = (f"id={note_id} before={before_hash[:16]} after={after_hash[:16]} "
                  f"count={count}")
        event = "note.text_replace"
        if protected:
            event = "note.technical_correction"
            detail += f" reason={technical_correction}"
        audit.log_event(config, event=event, principal_id=principal_id,
                        **audit.caller_provenance(config), detail=detail)
        result.applied = True
        return result


def _visible_notes(config: Config, principal_id: str) -> tuple[set[str], set[Path]]:
    """Ids and resolved paths of the notes `principal_id` may see. Warnings
    are computed against these only, so a dry run can never reveal whether a
    hidden note exists (the same rule read_visible_note_text keeps)."""
    ids, paths = set(), set()
    for p in frontmatter.iter_markdown_files(config.brain_root, config.content_dirs):
        try:
            note = frontmatter.parse_file(p)
        except frontmatter.FrontmatterError:
            continue
        if note.id and visibility.can_view_note(config, principal_id, note):
            ids.add(note.id)
            paths.add(p.resolve())
    return ids, paths


def _resolves(config: Config, link: links_mod.Link, path: Path,
              ids: set[str], visible_paths: set[Path]) -> bool:
    """Whether a link points at a note the caller can see. A Markdown target
    is resolved purely as a path: nothing outside the vault, and nothing in
    it that is not a visible note, is ever looked up on disk — the answer
    must not tell a caller whether some file exists."""
    if link.kind == links_mod.WIKILINK:
        return link.target in ids
    target = (path.parent / link.target.split("#", 1)[0])
    try:
        resolved = Path(os.path.normpath(target))
    except (OSError, ValueError):
        return False
    root = Path(os.path.normpath(config.brain_root.resolve()))
    if root not in resolved.parents:
        return False
    return resolved in visible_paths
