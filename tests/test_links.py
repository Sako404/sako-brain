"""brain.links — the one definition of a link shared by `brain doctor` and
the write path. Each case is a row of the specification in the module
docstring; all content is synthetic."""
from __future__ import annotations

import unittest

from brain import links


def targets(body):
    return [(link.kind, link.target) for link in links.iter_links(body)]


class TestWhatIsALink(unittest.TestCase):
    def test_plain_wikilink(self):
        self.assertEqual(targets("See [[note-a]]."), [("wikilink", "note-a")])

    def test_wikilink_label_and_anchor_are_not_part_of_the_target(self):
        self.assertEqual(targets("[[note-a|Label]] and [[note-b#Heading]]"),
                         [("wikilink", "note-a"), ("wikilink", "note-b")])

    def test_same_note_anchor_has_no_target(self):
        self.assertEqual(targets("[[#Heading]]"), [])

    def test_unclosed_wikilink_is_text(self):
        self.assertEqual(targets("an [[unclosed bracket"), [])

    def test_markdown_link(self):
        self.assertEqual(targets("[label](./other.md)"), [("mdlink", "./other.md")])

    def test_external_and_anchor_markdown_links_have_no_file_target(self):
        self.assertEqual(targets("[a](https://example.invalid) [b](mailto:x@example.invalid) [c](#top)"), [])

    def test_code_span_is_not_a_link(self):
        self.assertEqual(targets("Syntax: `[[example]]` and `[x](./y.md)`."), [])

    def test_double_backtick_code_span_is_not_a_link(self):
        self.assertEqual(targets("``a ` [[example]]``"), [])

    def test_unmatched_backtick_does_not_hide_a_link(self):
        self.assertEqual(targets("a ` stray tick [[note-a]]"), [("wikilink", "note-a")])

    def test_fenced_block_is_not_a_link(self):
        body = "```\n[[example]]\n[x](./y.md)\n```\n[[note-a]]\n~~~~\n[[also-code]]\n~~~~\n"
        self.assertEqual(targets(body), [("wikilink", "note-a")])

    def test_escaped_brackets_are_not_a_link(self):
        self.assertEqual(targets(r"\[[example]] and \[x](./y.md)"), [])

    def test_escaped_backslash_before_link_still_links(self):
        self.assertEqual(targets(r"\\[[note-a]]"), [("wikilink", "note-a")])

    def test_indented_text_is_still_checked(self):
        # Deliberate: four-space indentation in notes is list continuation.
        self.assertEqual(targets("- item\n\n    [[note-a]]\n"), [("wikilink", "note-a")])

    def test_line_numbers(self):
        found = list(links.iter_links("one\n[[a]]\n\n[b](./b.md)"))
        self.assertEqual([link.line for link in found], [2, 4])

    def test_no_special_case_for_any_word(self):
        # The word itself decides nothing; only syntax does.
        self.assertEqual(targets("[[wikilinks]]"), [("wikilink", "wikilinks")])
        self.assertEqual(targets("`[[wikilinks]]`"), [])


class TestInvalidTargets(unittest.TestCase):
    def reasons(self, body):
        return [(link.raw, reason) for link, reason in links.invalid_links(body)]

    def test_missing_value_placeholders(self):
        for token in ("None", "undefined", "null", "NaN"):
            with self.subTest(token=token):
                self.assertEqual(len(self.reasons(f"[[{token}]]")), 1)
                self.assertEqual(len(self.reasons(f"[x](./{token}.md)")), 1)

    def test_empty_targets(self):
        self.assertEqual(len(self.reasons("[[ ]]")), 1)
        self.assertEqual(len(self.reasons("[label]()")), 1)

    def test_well_formed_unresolved_target_is_not_invalid(self):
        self.assertEqual(self.reasons("[[note-that-does-not-exist-yet]]"), [])

    def test_placeholder_is_case_sensitive_and_whole_name(self):
        self.assertEqual(self.reasons("[[none-of-these]] [[Undefined-behaviour]] [x](./nullable.md)"), [])

    def test_placeholder_inside_code_is_fine(self):
        self.assertEqual(self.reasons("`[[None]]` and `./undefined.md`"), [])


class TestIntroduced(unittest.TestCase):
    def test_existing_invalid_link_is_not_counted_again(self):
        before = "a [[None]] b"
        self.assertEqual(links.introduced_invalid_links(before, before + " more"), [])

    def test_a_second_copy_counts(self):
        self.assertEqual(len(links.introduced_invalid_links("[[None]]", "[[None]] [[None]]")), 1)

    def test_repair_introduces_nothing(self):
        self.assertEqual(links.introduced_invalid_links("[x](./undefined.md)", "[x](./real.md)"), [])

    def test_introduced_links(self):
        added = links.introduced_links("[[a]]", "[[a]] [[b]]")
        self.assertEqual([link.target for link in added], ["b"])


if __name__ == "__main__":
    unittest.main()
