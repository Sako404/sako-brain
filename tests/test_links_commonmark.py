"""brain.links checked against an independent CommonMark implementation
(markdown-it-py, a test-only dependency): where Brain claims to follow
CommonMark the two must agree, and every place they deliberately differ is
listed here, so a change on either side shows up as a failing case rather
than a silent drift. All content is synthetic."""
from __future__ import annotations

import re
import unittest
import urllib.parse
from collections import Counter

from brain import links

try:
    from markdown_it import MarkdownIt
except ImportError:  # pragma: no cover - CI installs it
    MarkdownIt = None

_WIKI = re.compile(r"\[\[([^\]\n]*)\]\]")
_EXTERNAL = ("http://", "https://", "mailto:", "#")


def oracle(body: str) -> Counter:
    """Links as CommonMark sees them: link and image destinations, plus
    `[[...]]` found only in text that CommonMark renders as text (not code,
    not HTML)."""
    md = MarkdownIt("commonmark")
    found: Counter = Counter()
    for tok in md.parse(body):
        if tok.type != "inline":
            continue
        buf: list[str] = []

        def flush():
            text = "".join(buf)
            buf.clear()
            for m in _WIKI.finditer(text):
                inner = m.group(1)
                target = re.split(r"[|#]", inner, maxsplit=1)[0].strip()
                if not target and inner.lstrip().startswith("#"):
                    continue
                found[("wikilink", target)] += 1

        for child in tok.children or []:
            if child.type == "text":
                buf.append(child.content)
            elif child.type in ("link_open", "image"):
                attr = "href" if child.type == "link_open" else "src"
                target = urllib.parse.unquote(child.attrs.get(attr, "")).strip()
                if not target.startswith(_EXTERNAL) and "://" not in target:
                    found[("mdlink", target)] += 1
                if child.type == "link_open":
                    buf.append("[")
                else:
                    flush()
            elif child.type == "link_close":
                buf.append("]")
            else:
                flush()
        flush()
    return found


def mine(body: str) -> Counter:
    return Counter((link.kind, link.target) for link in links.iter_links(body))


AGREE = {
    "wikilink": "See [[note-a]].",
    "wikilink label and anchor": "See [[note-a|the note]] and [[note-b#part]].",
    "same-note anchor": "Jump to [[#part]].",
    "inline link": "See [x](./a.md).",
    "image": "![chart](./img/chart.png)",
    "angle target": "See [x](<./a b.md>).",
    "title": 'See [x](./a.md "The title").',
    "percent encoding": "See [x](./a%20b.md).",
    "nested label": "See [a [b] c](./a.md).",
    "balanced parens": "See [x](./a(1).md).",
    "anchor in target": "See [x](./a.md#part).",
    "external": "See [x](https://example.invalid/a) and <https://example.invalid>.",
    "code span": "Shown `[[note-a]]` and ``[x](./a.md)``.",
    "fence": "```\n[[note-a]]\n[x](./a.md)\n```\n",
    "tilde fence": "~~~\n[[note-a]]\n~~~\n",
    "unclosed wikilink": "Text [[ not closed.",
    "empty target": "Broken [identity]().",
    "list continuation": "- item\n\n    [x](./a.md)\n",
    "missing values": "[[None]] [x](./undefined.md)",
    # Only \n, \r\n and \r end a line; U+2028 and friends are text.
    "line separator is not a line end": "intro\u2028```\n[x](./a.md)\n",
    "form feed is not a line end": "intro\x0c```\n[x](./a.md)\n",
    "backtick in a backtick fence's info is not a fence": "```x`\n[x](./a.md)\n",
    "crlf fence": "```\r\n[x](./a.md)\r\n```\r\n[y](./b.md)\r\n",
}

# (body, what brain.links finds, why the difference is deliberate)
DIFFER = {
    "escaped wikilink": (
        "Shown \\[[note-a]] here.", Counter(),
        "Brain: a backslash before `[[` means 'not a link' (as in Obsidian); "
        "CommonMark has no wikilinks and keeps the text, which the oracle then reads."),
    "indented code block": (
        "Para.\n\n    [x](./a.md)\n", Counter({("mdlink", "./a.md"): 1}),
        "Indented code is not recognised: in notes four spaces are list "
        "continuation, and a missed broken link is the worse error."),
    "html comment": (
        "<!-- [[note-a]] -->", Counter({("wikilink", "note-a"): 1}),
        "Text in HTML comments is still read."),
    "reference link": (
        "[x][r]\n\n[r]: ./a.md\n", Counter(),
        "Reference-style links are not recognised (Brain and its agents write inline links)."),
    "label over two lines": (
        "[a\nb](./a.md)", Counter(),
        "A label spanning two lines is not recognised."),
    "raw html link": (
        '<a href="./a.md">x</a>', Counter(),
        "Raw HTML links are not recognised (and CommonMark does not treat them as links either)."),
}


@unittest.skipIf(MarkdownIt is None, "markdown-it-py not installed (test-only dependency)")
class TestAgainstCommonMark(unittest.TestCase):
    def test_agreement(self):
        for name, body in AGREE.items():
            with self.subTest(case=name):
                self.assertEqual(mine(body), oracle(body))

    def test_documented_differences(self):
        for name, (body, expected, _why) in DIFFER.items():
            with self.subTest(case=name):
                self.assertEqual(mine(body), expected)
                if name not in ("raw html link",):
                    self.assertNotEqual(mine(body), oracle(body),
                                        "no longer a difference: move the case to AGREE")


class TestCodeMask(unittest.TestCase):
    def test_marks_spans_and_fences(self):
        body = "a `b` c\n```\nx\n```\nd\n"
        mask = links.code_mask(body)
        self.assertEqual(len(mask), len(body))
        coded = "".join(ch for ch, m in zip(body, mask) if m)
        self.assertEqual(coded, "`b````\nx\n```\n")

    def test_unmatched_backtick_is_text(self):
        body = "a ` b"
        self.assertEqual(links.code_mask(body), [False] * len(body))


if __name__ == "__main__":
    unittest.main()
