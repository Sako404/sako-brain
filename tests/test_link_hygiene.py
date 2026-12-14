"""Link hygiene: `brain doctor` and the write path share one definition of
a link (brain.links), doctor still finds every real broken link, and the
write path refuses generator residue (`[[None]]`, `./undefined.md`, empty
targets) in new text without letting an old bad link block a valid edit."""
from __future__ import annotations

import contextlib
import io
import os
import unittest
from unittest.mock import patch

from brain import cli, projectops, validate, writepolicy
from tests.helpers import TempVault


def run_cli(argv, vault):
    out, err = io.StringIO(), io.StringIO()
    env = dict(os.environ)
    env["BRAIN_ROOT"] = str(vault.root)
    env["BRAIN_STATE_DIR"] = str(vault.state_dir)
    env.pop("BRAIN_CALLER_PRINCIPAL", None)
    with patch.dict(os.environ, env, clear=False):
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli.main(argv)
    return rc, out.getvalue(), err.getvalue()


def broken(config):
    notes, _ = validate.load_all_notes(config)
    return [p.message for p in validate.check_broken_links(notes)]


class TestDoctor(unittest.TestCase):
    def setUp(self):
        self.vault = TempVault()
        self.config = self.vault.config()
        self.vault.write_note("60_KNOWLEDGE", "target.md", id="knowledge-target", type="knowledge")

    def tearDown(self):
        self.vault.cleanup()

    def note(self, body, name="n.md", rel="60_KNOWLEDGE"):
        return self.vault.write_note(rel, name, id=f"knowledge-{name[:-3]}", type="knowledge", body=body)

    def test_resolving_links_are_clean(self):
        self.note("[[knowledge-target]] and [t](./target.md)")
        self.assertEqual(broken(self.config), [])

    def test_syntax_shown_as_code_or_escaped_is_not_reported(self):
        self.note("Shows `[[example]]`, ``[[x]]``, \\[[escaped]] and\n```\n[[in-a-fence]]\n```\n")
        self.assertEqual(broken(self.config), [])

    def test_bare_unresolved_wikilink_is_still_reported(self):
        self.note("Mentions [[example]] in prose.")
        self.assertEqual(len(broken(self.config)), 1)

    def test_empty_markdown_target_is_reported(self):
        # Regression: the previous pattern required one character inside
        # the parentheses, so `[label]()` was never seen.
        self.note("[label]()")
        problems = broken(self.config)
        self.assertEqual(len(problems), 1)
        self.assertIn("empty target", problems[0])

    def test_placeholder_targets_are_reported_with_their_reason(self):
        self.note("[[None]] and [x](./undefined.md)")
        problems = broken(self.config)
        self.assertEqual(len(problems), 2)
        self.assertTrue(all("missing-value placeholder" in p for p in problems))

    def test_relative_link_from_another_folder_is_reported(self):
        self.note("[t](./target.md)", rel="20_AREAS")
        self.assertEqual(len(broken(self.config)), 1)

    def test_seeded_faults_are_all_found(self):
        """Every kind of real fault, planted among correct links and code
        examples, is reported exactly once each."""
        faults = [
            "[[knowledge-missing]]", "[[None]]", "[[ ]]", "[a](./missing.md)",
            "[b](./undefined.md)", "[c]()", "[d](../nowhere/x.md)", "[[undefined|Label]]",
        ]
        decoys = ["[[knowledge-target]]", "`[[None]]`", "\\[[x]]", "[t](./target.md)",
                  "[w](https://example.invalid)"]
        self.note("\n".join(f"- {x}" for x in faults + decoys))
        self.assertEqual(len(broken(self.config)), len(faults))


class TestWritePolicy(unittest.TestCase):
    def setUp(self):
        self.vault = TempVault()
        self.config = self.vault.config()
        self.vault.write_note("60_KNOWLEDGE", "n.md", id="knowledge-n", type="knowledge",
                              body="Old text with [[None]] already in it.")

    def tearDown(self):
        self.vault.cleanup()

    def test_new_text_with_placeholder_link_is_refused(self):
        for bad in ("[[None]]", "[x](./undefined.md)", "[x]()", "[[ ]]"):
            with self.subTest(bad=bad):
                with self.assertRaises(writepolicy.WritePolicyError) as ctx:
                    writepolicy.scan_write_text(f"see {bad}")
                self.assertEqual(ctx.exception.reason, "invalid_link_target")

    def test_unresolved_but_valid_and_code_examples_are_allowed(self):
        writepolicy.scan_write_text("links to [[a-future-note]] and shows `[[None]]`")

    def test_cli_append_refuses_and_audits(self):
        rc, _, err = run_cli(["update", "knowledge-n", "--append-text", "x [[undefined]]"], self.vault)
        self.assertEqual(rc, 1)
        self.assertIn("invalid", err)
        logs = "".join(p.read_text() for p in self.config.logs_dir.glob("brain-audit-*.log"))
        self.assertIn("write.refused", logs)
        self.assertIn("invalid_link_target", logs)
        self.assertNotIn("[[undefined]]", logs)  # never the refused text

    def test_refusal_never_echoes_the_callers_text(self):
        with self.assertRaises(writepolicy.WritePolicyError) as ctx:
            writepolicy.scan_write_text("[confidential label](null)")
        self.assertNotIn("confidential", str(ctx.exception))

    def test_existing_bad_link_does_not_block_a_valid_append(self):
        rc, _, _ = run_cli(["update", "knowledge-n", "--append-text", "A valid addition."], self.vault)
        self.assertEqual(rc, 0)

    def test_cli_remember_refuses(self):
        rc, _, err = run_cli(["remember", "--type", "fact", "--title", "T", "--text", "see [[None]]"], self.vault)
        self.assertEqual(rc, 1)
        self.assertIn("is invalid", err)


class TestSectionUpdate(unittest.TestCase):
    def setUp(self):
        self.vault = TempVault()
        self.config = self.vault.config()
        self.vault.write_note(
            "30_PROJECTS/ACTIVE", "project-x.md", id="project-x", type="project", status="active",
            body="## Current state\n\nState with [[None]] from long ago.\n\n## Next actions\n\n- one\n")

    def tearDown(self):
        self.vault.cleanup()

    def test_resending_an_existing_bad_link_is_allowed(self):
        projectops.update_section(self.config, "project-x", "Current state", "replace",
                                  "State with [[None]] from long ago. Plus news.")

    def test_adding_a_bad_link_is_refused(self):
        with self.assertRaises(writepolicy.WritePolicyError):
            projectops.update_section(self.config, "project-x", "Next actions", "append",
                                      "- see [[undefined]]")

    def test_cli_section_update_refuses_added_bad_link(self):
        rc, _, err = run_cli(["project", "section-update", "project-x", "--section", "Next actions",
                            "--mode", "append", "--content", "- [x](./None.md)"], self.vault)
        self.assertEqual(rc, 1)
        self.assertIn("invalid link", err)


if __name__ == "__main__":
    unittest.main()
