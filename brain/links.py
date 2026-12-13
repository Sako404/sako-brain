"""What counts as a link in a note body — one definition shared by
`brain doctor` (validate.check_broken_links) and the write path
(writepolicy), so the two can never disagree about what a link is.

Specification (deliberately small, CommonMark-flavoured):

* A wikilink is `[[target]]`, `[[target|label]]` or `[[target#anchor]]`.
  It must be closed by `]]`; an unclosed `[[` is plain text. `[[#anchor]]`
  points inside the same note and has no note target.
* A Markdown link is `[label](target)`. Absolute URLs (`http:`, `https:`,
  `mailto:`) and in-page anchors (`#...`) have no file target.
* Text inside a code span (backtick runs of equal length, as in
  CommonMark) or a fenced code block (``` or ~~~) is never a link. This is
  how a note *shows* link syntax without making a link: `` `[[example]]` ``.
* A backslash-escaped bracket (`\\[[example]]`, `\\[label](target)`) is
  never a link either.
* Indented code blocks are NOT recognised. In notes, four-space indentation
  is overwhelmingly list continuation, and treating it as code would hide
  real links inside nested lists — a missed broken link is the worse error.

A target is *invalid* (as opposed to merely unresolved) when it is empty or
is the textual rendering of a missing value from a program that generated
the note: `None` (Python), `undefined` / `null` / `NaN` (JavaScript). No
note can legitimately be named that way, so such a link is always the
residue of a generator bug. Invalid targets are refused on write;
unresolved-but-valid targets are allowed on write (a note may link to one
that does not exist yet) and reported by doctor.
"""
from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass
from pathlib import PurePosixPath

WIKILINK = "wikilink"
MDLINK = "mdlink"

# Missing-value renderings that a generator leaves behind; compared
# case-sensitively, because those are the exact strings each language prints.
MISSING_VALUE_TOKENS = frozenset({"None", "undefined", "null", "NaN"})

_FENCE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
_WIKILINK_RE = re.compile(r"\[\[([^\]\n]*)\]\]")
_MDLINK_RE = re.compile(r"\[([^\]\n]*)\]\(([^)\n]*)\)")
_EXTERNAL_PREFIXES = ("http://", "https://", "mailto:", "#")


@dataclass(frozen=True)
class Link:
    kind: str      # WIKILINK or MDLINK
    target: str    # note id (wikilink) or relative path (mdlink), stripped
    line: int      # 1-based line number in the body
    raw: str       # the exact source text of the link


def _mask_code_spans(line: str) -> str:
    """Replace every code span (and its backticks) with spaces, keeping
    offsets. A backtick run with no matching closing run of the same length
    is literal text, as in CommonMark."""
    out = list(line)
    i, n = 0, len(line)
    while i < n:
        if line[i] == "\\":
            i += 2
            continue
        if line[i] != "`":
            i += 1
            continue
        j = i
        while j < n and line[j] == "`":
            j += 1
        run = j - i
        k = j
        close = -1
        while k < n:
            if line[k] == "`":
                m = k
                while m < n and line[m] == "`":
                    m += 1
                if m - k == run:
                    close = k
                    break
                k = m
            else:
                k += 1
        if close == -1:
            i = j
            continue
        for p in range(i, close + run):
            out[p] = " "
        i = close + run
    return "".join(out)


def _escaped(text: str, pos: int) -> bool:
    """True when the character at `pos` is preceded by an odd number of
    backslashes."""
    count = 0
    p = pos - 1
    while p >= 0 and text[p] == "\\":
        count += 1
        p -= 1
    return count % 2 == 1


def iter_links(body: str):
    """Every link in `body`, in order, per the module specification."""
    fence: str | None = None
    for lineno, line in enumerate(body.splitlines(), start=1):
        m = _FENCE_RE.match(line)
        if fence is not None:
            if m and m.group(1)[0] == fence[0] and len(m.group(1)) >= len(fence) \
                    and not line.strip().lstrip(fence[0]):
                fence = None
            continue
        if m:
            fence = m.group(1)
            continue
        masked = _mask_code_spans(line)
        wiki_spans = []
        for wm in _WIKILINK_RE.finditer(masked):
            if _escaped(masked, wm.start()):
                continue
            wiki_spans.append((wm.start(), wm.end()))
            inner = line[wm.start(1):wm.end(1)]
            target = re.split(r"[|#]", inner, maxsplit=1)[0].strip()
            if not target and inner.lstrip().startswith("#"):
                continue  # same-note anchor
            yield Link(WIKILINK, target, lineno, line[wm.start():wm.end()])
        for mm in _MDLINK_RE.finditer(masked):
            if _escaped(masked, mm.start()):
                continue
            if any(s <= mm.start() < e for s, e in wiki_spans):
                continue
            target = line[mm.start(2):mm.end(2)].strip()
            if target.startswith(_EXTERNAL_PREFIXES):
                continue
            yield Link(MDLINK, target, lineno, line[mm.start():mm.end()])


def invalid_reason(link: Link) -> str | None:
    """Why `link` can never be valid, or None if its target is well-formed
    (whether or not it resolves)."""
    if not link.target:
        return "empty target"
    name = link.target
    if link.kind == MDLINK:
        name = PurePosixPath(link.target.split("#", 1)[0]).name
        if name.endswith(".md"):
            name = name[:-3]
    if name in MISSING_VALUE_TOKENS:
        return f"target is a missing-value placeholder ({name!r})"
    return None


def invalid_links(body: str) -> list[tuple[Link, str]]:
    return [(link, reason) for link in iter_links(body)
            if (reason := invalid_reason(link)) is not None]


def introduced_invalid_links(before: str, after: str) -> list[tuple[Link, str]]:
    """Invalid links present in `after` beyond those already in `before`
    (compared as a multiset of raw link text), so an edit is judged only on
    what it adds: a pre-existing bad link elsewhere in the note never blocks
    an otherwise valid change."""
    existing = Counter(link.raw for link, _ in invalid_links(before))
    added = []
    for link, reason in invalid_links(after):
        if existing[link.raw] > 0:
            existing[link.raw] -= 1
        else:
            added.append((link, reason))
    return added


def introduced_links(before: str, after: str) -> list[Link]:
    """All links present in `after` beyond those already in `before`."""
    existing = Counter(link.raw for link in iter_links(before))
    added = []
    for link in iter_links(after):
        if existing[link.raw] > 0:
            existing[link.raw] -= 1
        else:
            added.append(link)
    return added
