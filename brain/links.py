"""What counts as a link in a note body — one definition shared by
`brain doctor` (validate.check_broken_links) and the write path
(writepolicy), so the two can never disagree about what a link is.

Specification (deliberately small, CommonMark-flavoured):

* A wikilink is `[[target]]`, `[[target|label]]` or `[[target#anchor]]`.
  It must be closed by `]]`; an unclosed `[[` is plain text. `[[#anchor]]`
  points inside the same note and has no note target.
* A Markdown link is `[label](target)` or an image `![alt](target)` (a
  missing image is as broken as a missing note). The label may hold one
  level of nested brackets; the target may hold one level of balanced
  parentheses, may be written `<like this>`, may carry a title
  (`(target "title")`) and is percent-decoded (`a%20b.md` is `a b.md`).
  Absolute URLs (`http:`, `https:`, `mailto:`, any `scheme://`) and in-page
  anchors (`#...`) have no file target.
* Text inside a code span (backtick runs of equal length, as in
  CommonMark) or a fenced code block (``` or ~~~) is never a link. This is
  how a note *shows* link syntax without making a link: `` `[[example]]` ``.
* A backslash-escaped bracket (`\\[[example]]`, `\\[label](target)`) is
  never a link either.
* Indented code blocks are NOT recognised. In notes, four-space indentation
  is overwhelmingly list continuation, and treating it as code would hide
  real links inside nested lists — a missed broken link is the worse error.

Known, deliberate limits (checked against markdown-it-py, a CommonMark
implementation, by tests/test_links_commonmark.py; on the production vault
the two agree on every note): reference-style links (`[x][ref]` with a
`[ref]: target` line), labels spanning two lines, labels nested deeper than
one level, and links written as raw HTML (`<a href>`) are not recognised;
text inside an HTML comment is still read. None of these is produced by
Brain or by the agents writing to it.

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
import urllib.parse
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
_MDLINK_RE = re.compile(
    r"\[((?:[^\[\]\n]|\[[^\[\]\n]*\])*)\]\(((?:[^()\n]|\([^()\n]*\))*)\)")
_EXTERNAL_PREFIXES = ("http://", "https://", "mailto:", "#")
_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://")


@dataclass(frozen=True)
class Link:
    kind: str      # WIKILINK or MDLINK
    target: str    # note id (wikilink) or relative path (mdlink), stripped
    line: int      # 1-based line number in the body
    raw: str       # the exact source text of the link


def _code_span_ranges(line: str) -> list[tuple[int, int]]:
    """(start, end) of every code span in `line`, backticks included. A
    backtick run with no matching closing run of the same length is literal
    text, as in CommonMark."""
    spans = []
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
        spans.append((i, close + run))
        i = close + run
    return spans


def _mask_code_spans(line: str) -> str:
    """Replace every code span (and its backticks) with spaces, keeping
    offsets."""
    out = list(line)
    for start, end in _code_span_ranges(line):
        for p in range(start, end):
            out[p] = " "
    return "".join(out)


_LINE_RE = re.compile(r"[^\r\n]*(?:\r\n|\r|\n)|[^\r\n]+\Z")


def split_lines(text: str, keepends: bool = False) -> list[str]:
    """Lines as CommonMark sees them: ended only by \\n, \\r\\n or \\r.
    str.splitlines() also breaks on \\x0b, \\x0c, \\x1c-\\x1e, \\x85,
    \\u2028 and \\u2029, which a renderer treats as ordinary characters —
    a fence that only Python sees could hide a link."""
    lines = _LINE_RE.findall(text)
    return lines if keepends else [ln.rstrip("\r\n") for ln in lines]


ARCHIVE_HEADING = "## Archive"


def archive_spans(body: str) -> list[tuple[int, int]]:
    """(start, end) of every `## Archive` section — from its heading to the
    next level-2 heading or the end of the body. Text after a section (e.g.
    a later `## Update`) is not history, and a heading inside a fenced code
    block is not a heading."""
    spans: list[tuple[int, int]] = []
    open_at: int | None = None
    pos = 0
    for line, in_fence in _fence_state(split_lines(body, keepends=True)):
        bare = line.rstrip("\r\n")
        if not in_fence and bare.startswith("## "):
            if open_at is not None:
                spans.append((open_at, pos))
                open_at = None
            if bare.rstrip() == ARCHIVE_HEADING:
                open_at = pos
        pos += len(line)
    if open_at is not None:
        spans.append((open_at, len(body)))
    return spans


def _fence_state(lines):
    """Yield (line, is_code) for each line: True for an opening fence, its
    content and its closing fence. A backtick fence whose info string holds
    a backtick is not a fence (CommonMark)."""
    fence: str | None = None
    for line in lines:
        bare = line.rstrip("\r\n")
        m = _FENCE_RE.match(bare)
        if fence is not None:
            if m and m.group(1)[0] == fence[0] and len(m.group(1)) >= len(fence) \
                    and not bare.strip().lstrip(fence[0]):
                fence = None
            yield line, True
            continue
        if m and not (m.group(1)[0] == "`" and "`" in bare[m.end():]):
            fence = m.group(1)
            yield line, True
            continue
        yield line, False


def code_mask(body: str) -> list[bool]:
    """For every character of `body`, whether it is code (a fenced block or
    a code span, delimiters included) — what decides that link syntax
    there is only shown, not linked."""
    mask: list[bool] = []
    for line, in_fence in _fence_state(split_lines(body, keepends=True)):
        if in_fence:
            mask.extend([True] * len(line))
            continue
        row = [False] * len(line)
        for start, end in _code_span_ranges(line.rstrip("\r\n")):
            for p in range(start, end):
                row[p] = True
        mask.extend(row)
    return mask


def _md_target(raw: str) -> str:
    """The file target of a Markdown link destination: `<...>` unwrapped,
    a trailing title dropped, percent-encoding decoded."""
    text = raw.strip()
    if text.startswith("<"):
        end = text.find(">")
        text = text[1:end] if end > 0 else text
    else:
        text = text.split(None, 1)[0] if text else ""
    return urllib.parse.unquote(text).strip()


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
    for lineno, (line, in_fence) in enumerate(_fence_state(split_lines(body)), start=1):
        if in_fence:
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
            target = _md_target(line[mm.start(2):mm.end(2)])
            if target.startswith(_EXTERNAL_PREFIXES) or _SCHEME_RE.match(target):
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
