"""Shared write-safety policy — the one place secret-pattern scanning and
restricted-sensitivity confirmation are decided, used by every write path
that can put free text into the Brain: the in-process MCP server
(mcp_server.py) and the CLI (cli.py), which the subprocess/CLI-transport
MCP bridge (mcp_bridge.py) shells out to for every one of its own write
tools. Before this module existed, mcp_server.py had its own private
copy of both checks and the CLI had neither — meaning a write routed
through mcp_bridge.py (Claude Code's and Codex's actual production path)
got no secret-scan and no restricted-confirmation gate at all, even
though the in-process server enforced both. Found in the v0.10.0
capability audit; closed here by giving both callers one real
implementation instead of one having it and the other not.

Secret-pattern scanning applies unconditionally to any write carrying
free text, everywhere — never a business decision, never opt-out; matches
`brain doctor`'s own `secret_pattern` check exactly (same SECRET_PATTERNS
list from validate.py) so a write can never land something doctor would
immediately flag anyway.
"""
from __future__ import annotations

import contextvars
import sys

from . import links as links_mod
from . import rolepolicy
from . import validate as validate_mod
from .paths import Config


class WritePolicyError(RuntimeError):
    """A write refused by shared policy — secret-shaped text, or a
    restricted-sensitivity write missing its required confirmation. Always
    surfaced to the caller as a clear, specific refusal, never swallowed.

    `reason` is a short, content-free code for the audit log (cli.py logs
    every refusal as `write.refused`) — never the refused text itself."""

    def __init__(self, message: str, reason: str = "write_policy"):
        super().__init__(message)
        self.reason = reason


def scan_for_secrets(*texts: str) -> None:
    """Same patterns `brain doctor` flags as `secret_pattern` — refuse the
    write outright rather than let it land and rely on a later doctor run
    to notice. Raises WritePolicyError on the first match."""
    for text in texts:
        if not text:
            continue
        for line in text.splitlines():
            for label, pattern in validate_mod.SECRET_PATTERNS:
                if pattern.search(line):
                    raise WritePolicyError(
                        f"refusing to write: possible {label} found in the provided text. "
                        "Remove/rotate the credential — secrets must never be stored in the Brain.",
                        reason=f"secret_pattern:{label}",
                    )


def scan_for_invalid_links(*texts: str) -> None:
    """Refuse new text that carries a link which can never be valid: an empty
    target, or a generator's missing-value placeholder (`[[None]]`,
    `./undefined.md`). Uses the same definition of a link as `brain doctor`
    (brain.links), so text in code spans is not judged. A well-formed link
    to a note that does not exist yet is allowed. Use this for text that is
    entirely new; an edit of existing text uses refuse_introduced_invalid_links."""
    for text in texts:
        if not text:
            continue
        found = links_mod.invalid_links(text)
        if found:
            link, reason = found[0]
            raise WritePolicyError(
                f"refusing to write: a link on line {link.line} is invalid ({reason}). A generated link "
                "probably lost its target; put the intended note id in, or write the link "
                "syntax inside backticks if it is only an example.",
                reason="invalid_link_target",
            )


def refuse_introduced_invalid_links(before: str, after: str) -> None:
    """The edit form of scan_for_invalid_links: judged only on what the edit
    adds, so a pre-existing bad link elsewhere in the note never blocks an
    otherwise valid change (including the change that repairs it)."""
    found = links_mod.introduced_invalid_links(before, after)
    if found:
        link, reason = found[0]
        raise WritePolicyError(
            f"refusing to write: the change adds an invalid link on body line {link.line} ({reason}).",
            reason="invalid_link_target",
        )


def refuse_history_change(before: str, after: str) -> None:
    """Every `## Archive` section of the body before a write is still an
    Archive section after it, with its text intact (it may only grow at
    its end). Checked on the whole body, so an edit next to the section —
    one that breaks its heading, or opens a code fence above it — cannot
    switch its protection off for a later edit."""
    old = [before[a:b].rstrip() for a, b in links_mod.archive_spans(before)]
    new = [after[a:b].rstrip() for a, b in links_mod.archive_spans(after)]
    j = 0
    for section in old:
        while j < len(new) and not new[j].startswith(section):
            j += 1
        if j == len(new):
            raise WritePolicyError(
                "refusing to write: the change would alter or hide text in a record's Archive "
                "section, which is history.", reason="history_changed")
        j += 1


def refuse_unsafe_body(before: str, after: str) -> None:
    """The checks every write makes on the note body as it will be stored,
    not on each field alone: fields are joined into one document, and a
    code fence opened in one field closes in another. `before` is the body
    as it was ("" for a new note)."""
    refuse_introduced_invalid_links(before, after)
    refuse_history_change(before, after)


def is_history_record(note) -> bool:
    """Handoffs and timeline events. Decided by the id, which no write
    changes, and not only by frontmatter its owner can edit."""
    note_id = str(note.id or "")
    return (note_id.startswith(("handoff-", "event-")) or note.type == "event"
            or "handoff" in note.list_field("tags"))


def _secret_hits(text: str) -> list[str]:
    return [label for line in text.splitlines()
            for label, pattern in validate_mod.SECRET_PATTERNS
            for _ in pattern.finditer(line)]


def refuse_introduced_secrets(before: str, after: str) -> None:
    """The edit form of scan_for_secrets: judged on the whole text after the
    edit, so joining two harmless halves into a token is caught; a match
    already present before (which doctor reports) does not block the edit."""
    from collections import Counter
    remaining = Counter(_secret_hits(before))
    for label in _secret_hits(after):
        if remaining[label] > 0:
            remaining[label] -= 1
            continue
        raise WritePolicyError(
            f"refusing to write: the change would leave a possible {label} in the note. "
            "Remove/rotate the credential — secrets must never be stored in the Brain.",
            reason=f"secret_pattern:{label}",
        )


WARNING_PREFIX = "brain: warning: "

# Warnings raised during the current call. The in-process MCP server resets
# it per tool call and returns what it holds; the CLI prints each warning to
# stderr as it is raised, which mcp_bridge.py turns back into a `warnings`
# list — one mechanism, so every surface reports the same warnings.
_WARNINGS: contextvars.ContextVar[list[str] | None] = contextvars.ContextVar(
    "brain_write_warnings", default=None)


def collect_warnings() -> contextvars.Token:
    """Start collecting warnings for one call; pass the token to
    collected_warnings() when the call ends."""
    return _WARNINGS.set([])


def collected_warnings(token: contextvars.Token) -> list[str]:
    found = list(_WARNINGS.get() or [])
    _WARNINGS.reset(token)
    return found


def warn(message: str) -> None:
    """Report a non-blocking problem with a write to its caller."""
    bucket = _WARNINGS.get()
    if bucket is not None:
        bucket.append(message)
    print(WARNING_PREFIX + message, file=sys.stderr)


def visible_note_index(config: Config, principal_id: str):
    """(ids, resolved paths) of the notes `principal_id` may see. Link
    warnings are computed against these only, so a write can never reveal
    whether a hidden note exists (the rule read_visible_note_text keeps)."""
    from . import frontmatter, visibility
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


def warn_unresolved_wikilinks(config: Config, principal_id: str, *texts: str) -> list[str]:
    """Warn about well-formed wikilinks in new text that point at no note
    the caller can see. Not a refusal: a note may link to one that does not
    exist yet (decision 2026-12-13). Markdown links are path-relative, so
    they are judged only where the note's own location is known (brain
    edit); a wikilink names an id and means the same thing everywhere."""
    found = [link for text in texts if text for link in links_mod.iter_links(text)
             if link.kind == links_mod.WIKILINK]
    if not found:
        return []
    ids, _ = visible_note_index(config, principal_id)
    messages = []
    for link in found:
        if link.target not in ids:
            message = (f"wikilink [[{link.target}]] points at no note you can see; "
                       "if it is only an example, put it in backticks")
            warn(message)
            messages.append(message)
    return messages


def scan_write_text(*texts: str, config: Config | None = None) -> None:
    """Every check for free text that is new to the Brain: secrets first,
    then invalid link targets (both refuse), then — when `config` is given —
    warnings for wikilinks to notes the caller cannot see."""
    scan_for_secrets(*texts)
    scan_for_invalid_links(*texts)
    if config is not None:
        warn_unresolved_wikilinks(config, config.acting_principal, *texts)


def require_restricted_confirmation(config: Config, principal_id: str, sensitivity: str,
                                     confirm_restricted: bool) -> None:
    """sensitivity='restricted' requires an explicit, separate confirmation
    — a deliberate friction point so a restricted write can never happen as
    an unnoticed side effect of an automated call (an MCP tool call, or a
    write routed through the CLI on an automated caller's behalf, e.g. via
    mcp_bridge.py). Raises WritePolicyError if the confirmation is missing.

    Pre-onboarding hardening: also checks the acting principal's role
    policy (rolepolicy.py) — a role that disallows restricted writes
    outright is refused here too, independent of confirm_restricted. Both
    checks live in this one function for the same reason this module
    exists at all: one real implementation every write path goes through,
    never a second copy one caller has and another doesn't."""
    if sensitivity == "restricted" and not confirm_restricted:
        raise WritePolicyError(
            "sensitivity='restricted' requires confirm_restricted=true (MCP) or "
            "--confirm-restricted (CLI) — this is a deliberate friction point so a "
            "restricted write can never happen as an unnoticed side effect.",
            reason="restricted_unconfirmed",
        )
    rolepolicy.require_restricted_write_allowed(config, principal_id, sensitivity)
